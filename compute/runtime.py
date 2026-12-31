"""Forced SSH command for rootless CPU and GPU containers. No caller-provided Podman flags."""
import base64
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import time
from uuid import UUID

GPU_HELPER = "/opt/root-hub/gpu_start.py"
GPU_POWER_HELPER = "/opt/root-hub/gpu_power.py"
GPU_POWER_STATE = Path("/etc/root-hub/gpu-power-watts")
GPU_POWER_MIN_W = 50
GPU_POWER_MAX_W = 200
GPU_POWER_STEP_W = 10
GPU_POWER_DEFAULT_W = 150
GPU_LABEL = "org.roothub.task.gpu"
ROOTS = {"bulk": Path("/srv/root-hub/bulk/volumes"), "reliable": Path("/srv/root-hub/reliable")}
PREFIX = "root-hub-task-"
LABEL = "org.roothub.task.attempt"
RAM_MIB = 53248  # what the tasks together may take of the machine's memory; the rest stays to its system
MAX_SECONDS = 864_000  # the longest task of the cabinet: MAX_MINUTES in cabinet/task_models.py, ten days


def cpus():
    """Every logical CPU the worker may run on: tasks may take the whole machine."""
    return len(os.sched_getaffinity(0))


def radeon_cards(driver=Path("/sys/bus/pci/drivers/amdgpu")):
    # Standalone service, installed separately and run with python -I.
    try:
        cards = sorted(dev.name for dev in driver.glob("????:??:??.?")
                       if (dev / "vendor").read_text().strip() == "0x1002"
                       and (dev / "device").read_text().strip() in ("0x66af", "0x66a1"))
    except OSError:
        return ()
    return tuple(cards) if len(cards) == 2 else ()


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
    for card in radeon_cards():
        try:
            device = Path("/sys/bus/pci/devices") / card
            hw, = (device / "hwmon").glob("hwmon*")
            temperatures = [int((hw / f"temp{i}_input").read_text()) for i in (1, 2, 3)]
            if (0 < int((hw / "power1_cap").read_text()) <= GPU_POWER_MAX_W * 1_000_000 and
                    all(0 < t < limit for t, limit in zip(temperatures, (85000, 95000, 85000)))):
                cards.append(card)
        except (OSError, ValueError):
            continue
    return cards


def stop_file(uid):
    check(str(UUID(uid)) == uid)
    return Path(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")) / ("rh-stop-" + uid)


def stop_reason(uid):
    try:
        with stop_file(uid).open(encoding="utf-8") as source:
            return source.read(160)
    except (OSError, UnicodeError):
        return ""


def failure_file(uid):
    return stop_file(uid).with_name("rh-failure-" + uid)


def pids_file(uid):
    return stop_file(uid).with_name("rh-pids-" + uid)


def failure_reason(uid):
    try:
        with failure_file(uid).open(encoding="utf-8") as source:
            return source.read(160)
    except (OSError, UnicodeError):
        return ""


def wait_for_gpu_result(uid):
    # The container can exit before systemd runs ExecStopPost.
    for _ in range(10):
        if stop_reason(uid) or failure_reason(uid):
            return
        try:
            status = subprocess.run(
                ["/usr/bin/systemctl", "show", "--property=ActiveState", "--value", "rh-gpu-" + uid + ".service"],
                capture_output=True, text=True, timeout=1,
            )
        except (OSError, subprocess.TimeoutExpired):
            return
        if status.returncode or status.stdout.strip() in ("inactive", "failed", ""):
            return
        time.sleep(.2)


def start(req, name):
    info = run("container", "inspect", name)
    if info["returncode"]:
        return info
    container, = json.loads(info["stdout"])
    labels = container["Config"]["Labels"]
    check(labels.get(LABEL) == req["id"])
    if not labels.get(GPU_LABEL):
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
    reason = stop_reason(req["id"]) or failure_reason(req["id"])
    if not reason and result.returncode and result.stderr.strip():
        reason = result.stderr.strip().splitlines()[-1].removeprefix("ProtectionError: ")
    return dict(returncode=1, stdout="", stderr=reason or "GPU: не удалось запустить контейнер. Журнал rh-gpu-" + req["id"])


def run(*args):
    result = subprocess.run(["/usr/bin/podman", *args], stdin=subprocess.DEVNULL,
                            capture_output=True, text=True, errors="replace", timeout=15)
    return dict(returncode=result.returncode, stdout=result.stdout, stderr=result.stderr)


PORTS = (*range(41011, 41020), *range(21000, 21100))


def free_ports():
    free = []
    for port in PORTS:
        try:
            for ip in ("127.0.0.1", "192.168.100.101"):
                with socket.socket() as sock:
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                    sock.bind((ip, port))
            free.append(port)
        except OSError:
            continue
    return free


def egress_ready():
    # Compare the actual kernel rules to the root-owned boot snapshot.
    try:
        expected = Path("/run/root-hub-egress.rules").read_bytes()
        actual = subprocess.run(["/usr/bin/sudo", "-n", "/usr/sbin/nft", "-n", "list", "table", "inet", "rh_compute"],
                                capture_output=True, timeout=3)
        return bool(expected and not actual.returncode and actual.stdout == expected)
    except (OSError, subprocess.TimeoutExpired):
        return False


def network(ports):
    if ports is None:
        ports = []
    check(isinstance(ports, list) and len(ports) <= 5)
    args = ["--network=pasta:-4,--no-map-gw", "--dns=1.1.1.1", "--dns=9.9.9.9",
            "--dns-search=.", "--no-hosts", "--http-proxy=false"]
    if any(type(t) is int and 0 < t < 1024 for _, t in ports):
        args.append("--sysctl=net.ipv4.ip_unprivileged_port_start=0")
    used = set()
    for port, target in ports:
        check(type(port) is int and port in PORTS and port not in used)
        check(type(target) is int and 1 <= target <= 65535)
        used.add(port)
        args.extend(["--publish", f"127.0.0.1:{port}:{target}/tcp"])
    return args


SANDBOX_BIN = "/opt/root-hub/rh-sandbox"
SANDBOX_IMAGES = ("docker.io/library/ubuntu:26.04", "docker.io/library/python:3.12-slim-bookworm",
                  "localhost/rh-torch:rocm62")


def sandbox_images(snapshot=None):
    refs = SANDBOX_IMAGES
    if snapshot is not None:
        check(str(UUID(snapshot)) == snapshot)
        refs = ("localhost/rh-env-" + snapshot + ":latest",)
        label = run("image", "inspect", "--format", '{{index .Labels "org.roothub.snapshot"}}', refs[0])
        if label["returncode"] or label["stdout"].strip() != snapshot:
            return
    for ref in refs:
        result = run("image", "inspect", "--format", "{{.Id}}", ref)
        if not result["returncode"]:
            yield "sha256:" + result["stdout"].strip().removeprefix("sha256:")


def sandbox_args(req):
    login, key = req["sandbox"]
    check(re.fullmatch(r"[a-z_][a-z0-9_-]{0,31}", login))
    check(len(key) <= 4096 and re.fullmatch(r"(ssh-ed25519|ssh-rsa|ecdsa-sha2-nistp(256|384|521)) [A-Za-z0-9+/]+=*", key))
    (port, target), = req["ports"]
    check(port in range(41011, 41020) and target == 2222 and not req["argv"] and not req.get("script"))
    check(req["image"] in sandbox_images(req.get("snapshot")))
    # Root in the rootless user namespace maps to rh-worker. Never use :U on a volume.
    return ["--user=0:0", "--label=org.roothub.sandbox=1",
            "--cap-add=SETUID,SETGID,CHOWN,DAC_OVERRIDE,FOWNER",
            "--entrypoint=/rh-sandbox", "--mount", f"type=bind,source={SANDBOX_BIN},target=/rh-sandbox,readonly"]


def create(req, name):
    check(os.geteuid() != 0)
    image = req["image"]
    check(re.fullmatch(r"sha256:[0-9a-f]{64}", image))
    for key, limit in (("cpu", cpus()), ("ram", RAM_MIB), ("seconds", MAX_SECONDS)):
        check(type(req[key]) is int and 0 < req[key] <= limit)
    argv = req["argv"]
    check(isinstance(argv, list) and all(isinstance(x, str) and "\0" not in x for x in argv))
    args = ["create", "--name", name, "--label", LABEL + "=" + req["id"],
            "--pull=never", *network(req.get("ports")), "--userns=host",
            "--cap-drop=ALL", "--security-opt=no-new-privileges",
            "--image-volume=ignore", "--tmpfs=/tmp:rw,nosuid,nodev,size=64m",
            "--timeout", str(req["seconds"] + 195), "--log-driver=k8s-file", "--log-opt=max-size=256k"]
    if "job_id" in req:
        check(str(UUID(req["job_id"])) == req["job_id"])
        number = req["attempt"]
        check(type(number) is int and 1 <= number <= 2147483647)
        args.extend(["--env", "RH_JOB_ID=" + req["job_id"], "--env", f"RH_ATTEMPT={number}",
                     "--env", f"RH_RESUMED={int(number > 1)}"])
    if req.get("sandbox"):
        try:
            args.extend(sandbox_args(req))
        except ValueError:
            return dict(returncode=1, stdout="", stderr="Проверь базовый образ и параметры SSH песочницы.")
        argv = req["sandbox"]
    else:
        # The default rootless mapping maps container UID 0 to rh-worker. Reuse
        # the image layers as-is, avoiding a recursive UID shift of large images.
        args.extend(["--read-only", "--user=0:0"])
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
        args.extend(["--mount", f"type=bind,source={path},target=/volumes/{uid},nosuid,nodev" + (",readonly" if readonly else "")])
    home = req.get("home")
    if home is not None:
        check(req.get("sandbox") and any(uid == home and not ro for _, uid, ro in req["mounts"]))
        args.extend(["--env", f"RH_SANDBOX_HOME=/volumes/{home}"])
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


def gpu_power_status(pci=Path("/sys/bus/pci/devices"), state_file=GPU_POWER_STATE):
    configured = GPU_POWER_DEFAULT_W
    try:
        raw = int(state_file.read_text(encoding="utf-8").strip())
        if GPU_POWER_MIN_W <= raw <= GPU_POWER_MAX_W and raw % GPU_POWER_STEP_W == 0:
            configured = raw
    except (OSError, ValueError):
        pass
    cards = []
    for card in radeon_cards():
        watts = None
        try:
            hw, = (pci / card / "hwmon").glob("hwmon*")
            watts = round(int((hw / "power1_cap").read_text()) / 1_000_000)
        except (OSError, ValueError):
            pass
        cards.append({"pci": card, "watts": watts})
    return {
        "configured": configured,
        "cards": cards,
        "min": GPU_POWER_MIN_W,
        "max": GPU_POWER_MAX_W,
        "step": GPU_POWER_STEP_W,
    }


def set_gpu_power(watts):
    check(type(watts) is int and GPU_POWER_MIN_W <= watts <= GPU_POWER_MAX_W and watts % GPU_POWER_STEP_W == 0)
    result = subprocess.run(
        ["/usr/bin/sudo", "-n", GPU_POWER_HELPER],
        input=json.dumps({"watts": watts}) + "\n",
        capture_output=True, text=True, timeout=18,
    )
    status = gpu_power_status()
    return dict(returncode=result.returncode, stdout=result.stdout, stderr=result.stderr, **status)


def _conmon_dead(state):
    conmon = state.get("ConmonPid")
    pid = state.get("Pid")
    return (isinstance(conmon, int) and conmon > 0 and not Path(f"/proc/{conmon}").exists()
            and (not isinstance(pid, int) or pid <= 0 or not Path(f"/proc/{pid}").exists()))


def execute(req):
    action = req["action"]
    if action == "gpu_power":
        return gpu_power_status()
    if action == "set_gpu_power":
        return set_gpu_power(req["watts"])
    if action == "ports":
        check(subprocess.run(["/usr/bin/systemctl", "is-active", "--quiet", "root-hub-relay.service"],
                             timeout=3).returncode == 0)
        result = {"free": free_ports()}
        if req.get("sandbox") and os.access(SANDBOX_BIN, os.X_OK):
            result["sandbox_images"] = list(sandbox_images(req.get("snapshot")))
        return result
    if action == "metrics":
        with open("/proc/meminfo") as f:
            mem = {line.split(":")[0]: int(line.split()[1])//1024 for line in f if line.startswith(("MemAvailable:", "MemTotal:"))}
        return dict(boot_id=Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
                    cpus=cpus(), ram_total_mib=min(RAM_MIB, mem["MemTotal"]),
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
    if action in ("create", "start") and not egress_ready():
        return dict(returncode=1, stdout="", stderr="Не подтверждены правила изоляции сети Compute.")
    if action == "create":
        return create(req, name)
    if action == "start":
        return start(req, name)
    commands = {"inspect": ["inspect"], "logs": ["logs", "--tail=200"],
                "TERM": ["kill", "--signal=TERM"], "KILL": ["kill", "--signal=KILL"], "rm": ["rm"]}
    result = run("container", *commands[action], name)
    if action == "inspect" and not result["returncode"]:
        containers = json.loads(result["stdout"])
        container = containers[0]
        state = container.get("State") or {}
        if state.get("Status") == "running" and _conmon_dead(state):
            run("container", "stop", "-t", "1", name)
            refreshed = run("container", "inspect", name)
            if not refreshed["returncode"]:
                result = refreshed
                containers = json.loads(result["stdout"])
                container = containers[0]
        labels = container.get("Config", {}).get("Labels") or {}
        if labels.get(GPU_LABEL) and container.get("State", {}).get("Status") in ("exited", "stopped", "dead"):
            wait_for_gpu_result(req["id"])
        reason = stop_reason(req["id"])
        if reason:
            container["RootHubProtection"] = reason
        failure = failure_reason(req["id"])
        if failure:
            container["RootHubFailure"] = failure
        if pids_file(req["id"]).is_file():
            container["RootHubPidsLimit"] = True
        result["stdout"] = json.dumps(containers)
    if action == "rm" and not result["returncode"]:
        stop_file(req["id"]).unlink(missing_ok=True)
        failure_file(req["id"]).unlink(missing_ok=True)
        pids_file(req["id"]).unlink(missing_ok=True)
        script_file(req["id"]).unlink(missing_ok=True)
    return result


if __name__ == "__main__":
    os.environ["XDG_RUNTIME_DIR"] = f"/run/user/{os.getuid()}"
    try:
        request = json.loads(sys.stdin.buffer.readline(6 * 1024**2))
        print(json.dumps(execute(request)))
    except (ValueError, TypeError, KeyError, AttributeError, OSError, subprocess.TimeoutExpired):
        sys.exit("Compute: invalid request or Podman unavailable")
