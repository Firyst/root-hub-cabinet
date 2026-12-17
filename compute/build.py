"""Restricted, offline recipes. Never pass a user Dockerfile to an image builder."""
import fcntl
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import time
from uuid import UUID

BASES = {
    "ubuntu:26.04": "docker.io/library/ubuntu:26.04",
    "python:3.12-slim-bookworm": "docker.io/library/python:3.12-slim-bookworm",
    "localhost/rh-torch:rocm62": "localhost/rh-torch:rocm62",
}
PYTHON = "python:3.12-slim-bookworm"
PODMAN = "/usr/bin/podman"
BULK = Path("/srv/root-hub/bulk")


def require(ok, message="Некорректный запрос сборки."):
    if not ok:
        raise ValueError(message)


def recipe(base, kind, source):
    require(base in BASES and kind in ("requirements", "dockerfile"))
    require(0 < len(source.encode()) <= 65536 and "\0" not in source)
    packages, commands, cmd = [], [], []
    started = False
    alias = None
    for line in source.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if kind == "requirements":
            packages.append(line.split("#", 1)[0].strip())
            continue
        parts = line.split(None, 1)
        require(len(parts) == 2 and not line.endswith("\\"), "Одна инструкция на строку.")
        key, value = parts[0].upper(), parts[1]
        if key == "FROM":
            if started:
                require(alias and value == alias, "Разрешена только выбранная база и продолжение её этапа.")
                continue
            fields = value.split()
            require(fields[0] in (base, BASES[base]) and (len(fields) == 1 or
                    len(fields) == 3 and fields[1].upper() == "AS" and re.fullmatch(r"[\w.-]+", fields[2])),
                    f"Начни с FROM {base}.")
            alias = fields[-1] if len(fields) == 3 else None
            started = True
        elif key == "RUN" and started:
            require(not value.startswith(("-", "[")), "RUN допускает только команды оболочки без опций сборки.")
            pip = re.fullmatch(r"(?:python3? -m )?pip3? install (.+)", value)
            if pip:
                require(not commands, "Укажи pip install перед остальными RUN.")
                packages.extend(pip[1].split())
            else:
                commands.append(value)
        elif key == "CMD" and started:
            try:
                cmd = json.loads(value)
            except (ValueError, RecursionError):
                raise ValueError('Пример CMD ["python", "-V"]')
            require(isinstance(cmd, list) and cmd and all(isinstance(x, str) and "\0" not in x for x in cmd),
                    "CMD должен содержать JSON-массив строк.")
        else:
            raise ValueError("Доступны только FROM, RUN и CMD. Файлы подключаются при запуске.")
    require(sum(len(shlex.quote(c).encode()) for c in commands) < 100000 and len(json.dumps(cmd)) < 100000,
            "Слишком большая команда.")
    require(len(commands) <= 128, "Слишком много RUN.")
    require(started or packages, "Пустой рецепт.")
    require(not packages or base != "ubuntu:26.04", "Для pip выбери Python или PyTorch.")
    require(len(packages) <= 128 and all(re.fullmatch(
        r"[A-Za-z0-9][a-zA-Z0-9._-]{0,127}(?:(?:==|>=|<=|~=|>|<)[a-zA-Z0-9.+_-]{1,64})?", p)
        for p in packages), "Укажи до 128 пакетов PyPI, например numpy==2.2.6. URL и флаги недоступны.")
    return packages, commands, cmd


# This code runs only in the pristine Python image. No user code or source builds.
DOWNLOAD = """
import sys, urllib.parse
from pip._internal.network.session import PipSession
from pip._internal.cli.main import main
original = PipSession.send
def send(self, request, **kwargs):
    u = urllib.parse.urlsplit(request.url)
    if u.scheme != 'https' or u.netloc not in ('pypi.org', 'files.pythonhosted.org'):
        raise ValueError('Only PyPI is allowed')
    return original(self, request, **kwargs)
PipSession.send = send
sys.exit(main(['--isolated','--disable-pip-version-check','download','--no-cache-dir',
               '--only-binary=:all:','--dest=/wheels','--index-url=https://pypi.org/simple',*sys.argv[1:]]))
"""


def pod(*args, timeout=30):
    p = subprocess.run([PODMAN, *args], stdin=subprocess.DEVNULL, capture_output=True,
                       text=True, errors="replace", timeout=timeout)
    if p.returncode:
        raise ValueError(p.stderr[-1500:] or "Ошибка Podman")
    return p.stdout.strip()


def image(ref):
    digest = pod("image", "inspect", "--format", "{{.Id}}", ref).removeprefix("sha256:")
    require(re.fullmatch("[a-f0-9]{64}", digest))
    return digest


def step(name, args, log):
    flags = ["--pull=never", "--http-proxy=false", "--cap-drop=ALL", "--security-opt=no-new-privileges",
             "--image-volume=ignore", "--memory=3g", "--cpus=2", "--pids-limit=128", "--timeout=600",
             "--log-driver=k8s-file", "--log-opt=max-size=256k", "--ulimit=nofile=1024:1024"]
    pod("run", "-d", "--name", name, *flags, *args, timeout=120)
    last = ""
    deadline = time.monotonic() + 610
    while True:
        state = pod("inspect", "--format", "{{.State.Status}} {{.State.ExitCode}}", name)
        data = subprocess.run([PODMAN, "logs", "--tail=100", name], stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, timeout=10).stdout[-12000:].decode(errors="replace")
        if data != last:
            log(data.replace("\0", ""))
            last = data
        if state.startswith(("exited ", "stopped ")):
            require(state.endswith(" 0"), "Ошибка выполнения команды сборки.")
            return
        require(time.monotonic() < deadline and shutil.disk_usage(BULK).free > 8*2**30,
                "Истекло время сборки или осталось менее 8 ГиБ.")
        time.sleep(1)


def snapshot(req, log):
    attempt = req["source"]
    require(str(UUID(attempt)) == attempt)
    require(os.path.ismount(BULK) and shutil.disk_usage(BULK).free > 8*2**30, "Проверь диск Compute.")
    name = "root-hub-task-" + attempt
    container, = json.loads(pod("container", "inspect", name))
    labels = container["Config"]["Labels"]
    require(labels.get("org.roothub.task.attempt") == attempt and labels.get("org.roothub.sandbox") == "1"
            and container["State"]["Status"] == "running", "Нужна работающая песочница.")
    identity = container["Id"]
    require(re.fullmatch("[a-f0-9]{64}", identity))
    target = "localhost/rh-env-" + req["id"] + ":latest"
    log("Сохранение системного слоя без подключённых томов…")
    # No --include-volumes. Replace SSH configuration and per-attempt labels.
    changes = ["ENTRYPOINT []", 'CMD ["/bin/bash"]', "USER 1000:1000", "WORKDIR /",
               "ENV RH_SANDBOX_HOME=", "LABEL org.roothub.task.attempt=", "LABEL org.roothub.task.gpu=",
               "LABEL org.roothub.sandbox=", "LABEL org.roothub.snapshot=" + req["id"]]
    flags = [arg for change in changes for arg in ("--change", change)]
    # GPU jobs are supervised by systemd with Podman cgroups disabled.
    pause = "--pause=false" if labels.get("org.roothub.task.gpu") else "--pause=true"
    pod("commit", "--quiet", pause, *flags, identity, target, timeout=300)
    return "sha256:" + image(target)


def build(req, log):
    if req["kind"] == "snapshot":
        return snapshot(req, log)
    base = req["base"]
    packages, commands, cmd = recipe(base, req["kind"], req["source"])
    require(os.path.ismount(BULK) and shutil.disk_usage(BULK).free > 8*2**30, "Проверь диск Compute.")
    parent = image(BASES[base])
    name = "rh-build-" + req["id"]
    wheels = name + "-wheels"
    args = ["--network=none", "--no-hosts"]
    # Recover only this recipe's staging objects after an interrupted SSH session.
    cleanup(name, wheels)
    try:
        if packages:
            log("Загрузка готовых пакетов с PyPI…")
            pod("volume", "create", wheels)
            step(wheels, ["--network=pasta:-4,--no-map-gw", "--dns=1.1.1.1", "--dns=9.9.9.9", "--dns-search=.", "--read-only", "-v", wheels+":/wheels:rw",
                          image(BASES[PYTHON]), "python", "-I", "-c", DOWNLOAD, *packages], log)
            args.extend(["-v", wheels+":/wheels:ro"])
            commands.insert(0, "python -I -m pip --isolated install --no-cache-dir --no-index --only-binary=:all: "
                            "--find-links=/wheels " + shlex.join(packages))
        log("Сборка без сети…")
        script = " && ".join("(/bin/sh -ec " + shlex.quote(c) + ")" for c in commands) or "true"
        step(name, [*args, parent, "/bin/sh", "-ec", script], log)
        target = "localhost/rh-env-" + req["id"] + ":latest"
        pod("commit", "--change", "LABEL org.roothub.build=" + req["id"],
            "--change", "CMD " + json.dumps(cmd or ["/bin/sh"]), name, target, timeout=240)
        # Only dangling versions of this UUID, never administrator images or other environments.
        pod("image", "prune", "--force", "--filter", "label=org.roothub.build=" + req["id"], timeout=120)
        return "sha256:" + image(target)
    finally:
        cleanup(name, wheels)


def cleanup(name, wheels):
    for container in (name, wheels):
        subprocess.run([PODMAN, "rm", "-f", "--ignore", container], capture_output=True, timeout=20)
    subprocess.run([PODMAN, "volume", "rm", wheels], capture_output=True, timeout=20)


def emit(**data):
    print(json.dumps(data), flush=True)


if __name__ == "__main__":
    os.environ["XDG_RUNTIME_DIR"] = f"/run/user/{os.getuid()}"
    try:
        req = json.loads(sys.stdin.buffer.readline(524288))
        require(os.geteuid() != 0, "Сборщик должен запускаться без root.")
        require(str(UUID(req["id"])) == req["id"])
        with open(Path(os.environ["XDG_RUNTIME_DIR"])/"rh-build.lock", "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if req.get("delete"):
                cleanup("rh-build-" + req["id"], "rh-build-" + req["id"] + "-wheels")
                tag = "localhost/rh-env-" + req["id"] + ":latest"
                pod("rmi", "--ignore", tag)
                emit(deleted=True)
            else:
                emit(image=build(req, lambda text: emit(log=text)))
    except (ValueError, OSError, subprocess.TimeoutExpired, KeyError, TypeError) as exc:
        emit(error=str(exc)[:1800])
