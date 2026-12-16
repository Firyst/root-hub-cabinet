"""Forced SSH command for rootless CPU containers. No caller-provided Podman flags."""
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from uuid import UUID

ROOTS = {"bulk": Path("/srv/root-hub/bulk/volumes"), "reliable": Path("/srv/root-hub/reliable")}
PREFIX = "root-hub-task-"
LABEL = "org.roothub.task.attempt"


def check(ok):
    if not ok:
        raise ValueError("Invalid container request")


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
            "--userns=keep-id", "--user", f"{os.getuid()}:{os.getgid()}", "--pids-limit=128",
            "--cpus", str(req["cpu"]), "--memory", str(req["ram"])+"m",
            "--timeout", str(req["seconds"]), "--log-driver=k8s-file", "--log-opt=max-size=256k"]
    for storage, uid, readonly in req["mounts"]:
        check(str(UUID(uid)) == uid and type(readonly) is bool)
        root = ROOTS[storage]
        path = root / uid
        if (storage == "bulk" and not os.path.ismount(root.parent)) or path.resolve() != path or not path.is_dir():
            return dict(returncode=1, stdout="", stderr="Том Compute недоступен.")
        args.extend(["--mount", f"type=bind,source={path},target=/volumes/{uid}" + (",readonly" if readonly else "")])
    return run(*args, image.removeprefix("sha256:"), *argv)


def execute(req):
    action = req["action"]
    if action == "metrics":
        with open("/proc/meminfo") as f:
            mem = {line.split(":")[0]: int(line.split()[1])//1024 for line in f if line.startswith(("MemAvailable:", "MemTotal:"))}
        return dict(cpus=min(14, len(os.sched_getaffinity(0))), ram_total_mib=min(69632, mem["MemTotal"]),
                    ram_free_mib=max(0, mem["MemAvailable"]-2048), load=os.getloadavg(), mock=False, disks=[], gpus=[])
    if action == "image":
        check(re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._:/-]{0,254}", req["image"]))
        return run("image", "inspect", "--format", "{{.Id}}", req["image"])
    if action == "info":
        return run("version", "--format", "{{.Client.Version}}")
    check(str(UUID(req["id"])) == req["id"])
    name = PREFIX + req["id"]
    if action == "create":
        return create(req, name)
    commands = {"inspect": ["inspect"], "start": ["start"], "logs": ["logs", "--tail=200"],
                "TERM": ["kill", "--signal=TERM"], "KILL": ["kill", "--signal=KILL"], "rm": ["rm"]}
    return run("container", *commands[action], name)


if __name__ == "__main__":
    os.environ["XDG_RUNTIME_DIR"] = f"/run/user/{os.getuid()}"
    try:
        request = json.loads(sys.stdin.buffer.readline(65536))
        print(json.dumps(execute(request)))
    except (ValueError, TypeError, KeyError, AttributeError, OSError, subprocess.TimeoutExpired):
        sys.exit("Compute: invalid request or Podman unavailable")
