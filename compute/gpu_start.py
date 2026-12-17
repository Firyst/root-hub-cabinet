#!/usr/bin/python3 -I
"""Restricted launcher for two Radeon VII cards. Root only constructs a systemd unit."""
import fcntl
import json
import os
from pathlib import Path
import pwd
import re
import subprocess
import sys
import time
from uuid import UUID
SCRIPT = "/opt/root-hub/gpu_start.py"


def radeon_cards(driver=Path("/sys/bus/pci/drivers/amdgpu")):
    # Standalone service, installed separately and run with python -I.
    try:
        cards = sorted(dev.name for dev in driver.glob("????:??:??.?")
                       if (dev / "vendor").read_text().strip() == "0x1002"
                       and (dev / "device").read_text().strip() == "0x66af")
    except OSError:
        return ()
    return tuple(cards) if len(cards) == 2 else ()


def require(ok):
    if not ok:
        raise ValueError("Invalid GPU request")


def render(card):
    require(card in radeon_cards())
    device = Path("/sys/bus/pci/devices") / card
    node, = (device / "drm").glob("renderD*")
    require(re.fullmatch("renderD[0-9]+", node.name))
    return "/dev/dri/" + node.name


def cool(cards):
    for card in cards:
        hw, = (Path("/sys/bus/pci/devices") / card / "hwmon").glob("hwmon*")
        require(0 < int((hw / "power1_cap").read_text()) <= 120000000)
        for i, (label, limit) in enumerate([("edge", 65000), ("junction", 75000), ("mem", 65000)], 1):
            require((hw / f"temp{i}_label").read_text().strip() == label)
            require(0 < int((hw / f"temp{i}_input").read_text()) < limit)


def launch(req):
    uid = req["id"]
    require(str(UUID(uid)) == uid)
    cards = req["cards"]
    require(isinstance(cards, list) and 1 <= len(cards) <= 2 and len(set(cards)) == len(cards))
    devices = [render(card) for card in cards]
    for key, limit in (("cpu", 14), ("ram", 69632), ("seconds", 86400)):
        require(type(req[key]) is int and 1 <= req[key] <= limit)
    cool(cards)
    runtime = "/run/user/" + str(pwd.getpwnam("rh-worker").pw_uid)
    cmd = ["/usr/bin/systemd-run", "--quiet", "--collect", "--service-type=exec",
           "--unit=rh-gpu-" + uid, "--uid=rh-worker", "-E", "XDG_RUNTIME_DIR=" + runtime,
           "-p", "DevicePolicy=closed", "-p", "DeviceAllow=/dev/kfd rw",
           # pasta opens the TAP device on the host. Do not mount it inside jobs.
           "-p", "DeviceAllow=/dev/net/tun rw",
           "-p", f"CPUQuota={req['cpu']*100}%", "-p", f"MemoryMax={req['ram']}M",
           "-p", "TasksMax=160", "-p", f"RuntimeMaxSec={req['seconds']+205}",
           "-p", "TimeoutStopSec=2", "-p", "KillMode=control-group"]
    for device in devices:
        cmd.extend(["-p", "DeviceAllow=" + device + " rw"])
    subprocess.run([*cmd, "/usr/bin/python3", "-I", SCRIPT, uid, *cards], check=True)


def watch(uid, cards):
    locks = []
    for card in sorted(cards):
        lock = open(Path(os.environ["XDG_RUNTIME_DIR"]) / ("rh-" + card + ".lock"), "a")
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        locks.append(lock)
    # Verify the kernel actually enforces the device policy before starting.
    detected = radeon_cards()
    require(set(cards).issubset(detected) and bool(cards))
    for card in detected:
        try:
            fd = os.open(render(card), os.O_RDWR)
        except PermissionError:
            require(card not in cards)
        else:
            os.close(fd)
            require(card in cards)
    cool(cards)
    # Otherwise rootless Podman can migrate into a user scope outside DevicePolicy.
    os.environ["DBUS_SESSION_BUS_ADDRESS"] = "unix:path=/dev/null"
    proc = subprocess.Popen(["/usr/bin/podman", "--cgroup-manager=cgroupfs", "start", "--attach", "root-hub-task-" + uid],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    while proc.poll() is None:
        cool(cards)
        time.sleep(0.5)


if __name__ == "__main__":
    if os.getuid() == 0:
        require(len(sys.argv) == 1)
        launch(json.loads(sys.stdin.buffer.readline(1024)))
    else:
        watch(sys.argv[1], sys.argv[2:])
