"""Forced SSH command for rootless CPU and GPU containers. No caller-provided Podman flags."""
import base64
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from uuid import UUID

GPU_HELPER = "/opt/root-hub/gpu_start.py"
GPU_LABEL = "org.roothub.task.gpu"
CARDS = ("0000:01:00.0", "0000:02:00.0")


ROOTS = {"bulk": Path("/srv/root-hub/bulk/volumes"), "reliable": Path("/srv/root-hub/reliable")}
PREFIX = "root-hub-task-"
LABEL = "org.roothub.task.attempt"


def check(ok):
    if not ok:
        raise ValueError("Invalid container request")


def available():
    if not Path(GPU_HELPER).is_file():
        return []
    if subprocess.run(["/usr/bin/systemctl", "is-active", "--quiet", "root-hub-gpu-sensors.service"],
                      timeout=3).returncode:
        return []
    cards = []
    for card in CARDS:
        try:
            device = Path("/sys/bus/pci/devices") / card
            hw, = (device / "hwmon").glob("hwmon*")
            temperatures = [int((hw / f"temp{i}_input").read_text()) for i in (1, 2, 3)]
            if (0 < int((hw / "power1_cap").read_text()) <= 120000000 and
                    all(0 < t < limit for t, limit in zip(temperatures, (65000, 75000, 65000)))):
                cards.append(card)
        except (OSError, ValueError):
            continue
    return cards


def start(req, name):
    info = run("container", "inspect", name)
    if info["returncode"]:
        return info
    container, = json.loads(info["stdout"])
    labels = container["Config"]["Labels"]
    check(labels.get(LABEL) == req["id"])
    if GPU_LABEL not in labels:
        return run("container", "start", name)
    spec = json.loads(labels[GPU_LABEL])
    spec["id"] = req["id"]
    result = subprocess.run(["/usr/bin/sudo", "-n", GPU_HELPER], input=json.dumps(spec),
                            capture_output=True, text=True, timeout=8)
    for _ in range(30):
        status = run("container", "inspect", "--format", "{{.State.Status}}", name)
        if not status["returncode"] and status["stdout"].strip() in ("running", "exited", "stopped"):
            return status
        if result.returncode:
            break
        time.sleep(.15)
    return dict(returncode=1, stdout="", stderr="GPU: проверь охлаждение и журнал rh-gpu-" + req["id"])


def run(*args):
    result = subprocess.run(["/usr/bin/podman", *args], stdin=subprocess.DEVNULL,
                            capture_output=True, text=True, errors="replace", timeout=15)
    return dict(returncode=result.returncode, stdout=result.stdout, stderr=result.stderr)


def create(req, name):
    image = req["image"]
    check(re.fullmatch(r"sha256:[0-9a-f]{64}", image))
    for key, limit in (("cpu", 14), ("ram", 69632), ("seconds", 604800)):
        check(type(req[key]) is int and 0 < req[key] <= limit)
    argv = req["argv"]
    check(isinstance(argv, list) and all(isinstance(x, str) and "\0" not in x for x in argv))
    args = ["create", "--name", name, "--label", LABEL + "=" + req["id"],
            "--pull=never", "--network=none", "--cap-drop=ALL", "--security-opt=no-new-privileges",
            "--read-only", "--image-volume=ignore", "--tmpfs=/tmp:rw,nosuid,nodev,size=64m",
            "--userns=keep-id", "--user", f"{os.getuid()}:{os.getgid()}",
            "--timeout", str(req["seconds"]), "--log-driver=k8s-file", "--log-opt=max-size=256k"]
    cards = req.get("cards", [])
    if cards:
        check(isinstance(cards, list) and len(set(cards)) == len(cards) <= 2)
        if not set(cards).issubset(available()):
            return dict(returncode=1, stdout="", stderr="GPU недоступна.")
        spec = {key: req[key] for key in ("cards", "cpu", "ram", "seconds")}
        args.extend(["--cgroups=disabled", "--group-add=keep-groups", "--device=/dev/kfd",
                     "--label", GPU_LABEL + "=" + json.dumps(spec)])
        for card in cards:
            node, = (Path("/sys/bus/pci/devices") / card / "drm").glob("renderD*")
            args.append("--device=/dev/dri/" + node.name)
    else:
        args.extend(["--cpus", str(req["cpu"]), "--memory", str(req["ram"])+"m", "--pids-limit=128"])
    for storage, uid, readonly in req["mounts"]:
        check(str(UUID(uid)) == uid and type(readonly) is bool)
        root = ROOTS[storage]
        path = root / uid
        if (storage == "bulk" and not os.path.ismount(root.parent)) or path.resolve() != path or not path.is_dir():
            return dict(returncode=1, stdout="", stderr="Том Compute недоступен.")
        args.extend(["--mount", f"type=bind,source={path},target=/volumes/{uid}" + (",readonly" if readonly else "")])
    script = req.get("script")
    if script:
        ext = script["ext"]
        check(ext in ("py", "zip", "sh"))
        raw = base64.b64decode(script["data"], validate=True)
        check(0 < len(raw) <= 4 * 1024**2)
        path = script_file(req["id"])
        path.parent.mkdir(mode=0o700, exist_ok=True)
        check(path.parent.resolve() == path.parent)
        if path.exists():
            check(not path.is_symlink() and path.read_bytes() == raw)
        else:
            with path.open("xb") as target:
                target.write(raw)
        args.extend(["--mount", f"type=bind,source={path},target=/rh-script.{ext},readonly"])
    return run(*args, image.removeprefix("sha256:"), *argv)


def script_file(uid):
    check(str(UUID(uid)) == uid)
    return Path.home() / ".rh-task-scripts" / uid


def execute(req):
    action = req["action"]
    if action == "metrics":
        with open("/proc/meminfo") as f:
            mem = {line.split(":")[0]: int(line.split()[1])//1024 for line in f if line.startswith(("MemAvailable:", "MemTotal:"))}
        return dict(cpus=min(14, len(os.sched_getaffinity(0))), ram_total_mib=min(69632, mem["MemTotal"]),
                    ram_free_mib=max(0, mem["MemAvailable"]-2048), load=os.getloadavg(), mock=False, disks=[], gpus=[], gpu_devices=available())
    if action == "image":
        check(re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._:/-]{0,254}", req["image"]))
        return run("image", "inspect", "--format", "{{.Id}}", req["image"])
    if action == "info":
        return run("version", "--format", "{{.Client.Version}}")
    check(str(UUID(req["id"])) == req["id"])
    name = PREFIX + req["id"]
    if action == "discard_script":
        script_file(req["id"]).unlink(missing_ok=True)
        return {}
    if action == "create":
        return create(req, name)
    if action == "start":
        return start(req, name)
    commands = {"inspect": ["inspect"], "logs": ["logs", "--tail=200"],
                "TERM": ["kill", "--signal=TERM"], "KILL": ["kill", "--signal=KILL"], "rm": ["rm"]}
    result = run("container", *commands[action], name)
    if action == "rm" and not result["returncode"]:
        script_file(req["id"]).unlink(missing_ok=True)
    return result


if __name__ == "__main__":
    os.environ["XDG_RUNTIME_DIR"] = f"/run/user/{os.getuid()}"
    try:
        request = json.loads(sys.stdin.buffer.readline(6 * 1024**2))
        print(json.dumps(execute(request)))
    except (ValueError, TypeError, KeyError, AttributeError, OSError, subprocess.TimeoutExpired):
        sys.exit("Compute: invalid request or Podman unavailable")
