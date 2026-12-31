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
RAM_MIB = 53248  # the budget runtime.py keeps for containers
MAX_SECONDS = 864_000  # the longest task of the cabinet: MAX_MINUTES in cabinet/task_models.py, ten days


def radeon_cards(driver=Path("/sys/bus/pci/drivers/amdgpu")):
    # Standalone service, installed separately and run with python -I.
    try:
        cards = sorted(dev.name for dev in driver.glob("????:??:??.?")
                       if (dev / "vendor").read_text().strip() == "0x1002"
                       and (dev / "device").read_text().strip() in ("0x66af", "0x66a1"))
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


SENSORS = (("edge", "ядро", 85000), ("junction",
           "hotspot", 95000), ("mem", "HBM", 85000))
HOLD_SECONDS = 3


class ProtectionError(Exception):
    pass


def cool(cards, since=None, pci=Path("/sys/bus/pci/devices")):
    # Admission has no grace period. Running jobs tolerate short excursions and transient SMU read glitches.
    for card in cards:
        prefix = f"Защита GPU {card}"
        sensor = "hwmon"
        io_key = (card, "io")
        try:
            hw, = (pci / card / "hwmon").glob("hwmon*")
            sensor = "PPT"
            if not 0 < int((hw / "power1_cap").read_text()) <= 200000000:
                raise ProtectionError(
                    f"{prefix} — лимит мощности вне диапазона 0–200 Вт.")
            for i, (label, sensor, limit) in enumerate(SENSORS, 1):
                require((hw / f"temp{i}_label").read_text().strip() == label)
                value = int((hw / f"temp{i}_input").read_text())
                require(value > 0)
                key = (card, label)
                if value < limit:
                    if since is not None:
                        since.pop(key, None)
                    continue
                reason = f"{prefix} — {sensor} {value/1000:g} °C"
                if since is None:
                    raise ProtectionError(
                        f"{reason}, порог запуска {limit//1000} °C.")
                if value >= limit + 5000:
                    raise ProtectionError(
                        f"{reason}, аварийный порог {limit//1000 + 5} °C.")
                now = time.monotonic()
                if now - since.setdefault(key, now) >= HOLD_SECONDS:
                    raise ProtectionError(
                        f"{reason}, не ниже {limit//1000} °C в течение {HOLD_SECONDS} с.")
            if since is not None:
                since.pop(io_key, None)
        except OSError as error:
            if since is not None:
                now = time.monotonic()
                if now - since.setdefault(io_key, now) < HOLD_SECONDS:
                    continue
            raise ProtectionError(
                f"{prefix} — недостоверные показания {sensor}.") from error
        except ValueError as error:
            raise ProtectionError(
                f"{prefix} — недостоверные показания {sensor}.") from error


def report_stop(uid, error):
    print(str(error), file=sys.stderr, flush=True)
    # Only the unprivileged monitor writes here, outside all container mounts.
    path = Path(os.environ["XDG_RUNTIME_DIR"]) / ("rh-stop-" + uid)
    try:
        with path.open("x", encoding="utf-8") as out:
            out.write(str(error))
    except FileExistsError:
        pass


def report_exit(uid):
    """Persist the systemd result before the transient unit is collected."""
    require(str(UUID(uid)) == uid)
    result = os.environ.get("SERVICE_RESULT")
    runtime = Path(os.environ["XDG_RUNTIME_DIR"])
    # pids.events records denied forks, even when the application exits normally.
    # The cabinet only uses this evidence when the container failed.
    try:
        relative = Path(
            "/proc/self/cgroup").read_text().split("0::", 1)[1].strip().lstrip("/")
        events = dict(line.split() for line in (
            Path("/sys/fs/cgroup") / relative / "pids.events").read_text().splitlines())
        if int(events.get("max", "0")):
            (runtime / ("rh-pids-" + uid)).touch(exist_ok=True)
    except (OSError, ValueError, IndexError):
        pass
    reasons = {
        "oom-kill": "Недостаточно оперативной памяти (OOM). Увеличьте лимит RAM или уменьшите число параллельных процессов.",
        "timeout": "Превышен предельный срок работы контейнера.",
        "resources": "Compute не смог выделить ресурсы для запуска контейнера.",
        "protocol": "Ошибка запуска системной службы контейнера.",
        "start-limit-hit": "Слишком много неудачных попыток запуска контейнера.",
        "watchdog": "Системная служба контейнера перестала отвечать.",
        "core-dump": "Аварийное завершение системной службы контейнера (core dump).",
        "signal": "Системная служба контейнера завершена сигналом.",
        "exit-code": "Системная служба контейнера завершилась с ошибкой.",
    }
    reason = reasons.get(result)
    if reason:
        path = runtime / ("rh-failure-" + uid)
        try:
            with path.open("x", encoding="utf-8") as out:
                out.write(reason)
        except FileExistsError:
            return
        print(reason, file=sys.stderr, flush=True)


def launch(req):
    uid = req["id"]
    require(str(UUID(uid)) == uid)
    cards = req["cards"]
    require(isinstance(cards, list) and 1 <= len(cards)
            <= 2 and len(set(cards)) == len(cards))
    devices = [render(card) for card in cards]
    # A task may take every logical CPU the caller may run on, as runtime.py reports them to the cabinet.
    for key, limit in (("cpu", len(os.sched_getaffinity(0))), ("ram", RAM_MIB), ("seconds", MAX_SECONDS)):
        require(type(req[key]) is int and 1 <= req[key] <= limit)
    cool(cards)
    runtime = "/run/user/" + str(pwd.getpwnam("rh-worker").pw_uid)
    cmd = ["/usr/bin/systemd-run", "--quiet", "--collect", "--service-type=exec",
           "--unit=rh-gpu-" + uid, "--uid=rh-worker", "-E", "XDG_RUNTIME_DIR=" + runtime,
           "-p", "DevicePolicy=closed", "-p", "DeviceAllow=/dev/kfd rw",
           # pasta opens the TAP device on the host. Do not mount it inside jobs.
           "-p", "DeviceAllow=/dev/net/tun rw",
           "-p", f"CPUQuota={req['cpu']*100}%", "-p", f"MemoryMax={req['ram']}M",
           "-p", "TasksMax=512", "-p", f"RuntimeMaxSec={req['seconds']+205}",
           "-p", "TimeoutStopSec=2", "-p", "KillMode=control-group",
           "-p", f"ExecStopPost=/usr/bin/python3 -I {SCRIPT} --report-exit {uid}"]
    for device in devices:
        cmd.extend(["-p", "DeviceAllow=" + device + " rw"])
    subprocess.run([*cmd, "/usr/bin/python3", "-I",
                   SCRIPT, uid, *cards], check=True)


def watch(uid, cards):
    locks = []
    for card in sorted(cards):
        lock = open(Path(os.environ["XDG_RUNTIME_DIR"]
                         ) / ("rh-" + card + ".lock"), "a")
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
    name = "root-hub-task-" + uid
    proc = subprocess.Popen(["/usr/bin/podman", "--cgroup-manager=cgroupfs", "start", "--attach", name],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    since = {}
    try:
        while proc.poll() is None:
            cool(cards, since)
            time.sleep(0.5)
    except ProtectionError as error:
        report_stop(uid, error)
        # Stop via Podman before exiting so conmon records the container exit
        # instead of being SIGKILLed by systemd KillMode=control-group.
        try:
            subprocess.run(["/usr/bin/podman", "--cgroup-manager=cgroupfs", "stop", "-t", "1", name],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
            proc.wait(timeout=2)
        except (OSError, subprocess.SubprocessError):
            pass
        raise


if __name__ == "__main__":
    if os.getuid() == 0:
        require(len(sys.argv) == 1)
        launch(json.loads(sys.stdin.buffer.readline(1024)))
    else:
        if sys.argv[1] == "--report-exit":
            require(len(sys.argv) == 3)
            report_exit(sys.argv[2])
            sys.exit(0)
        try:
            watch(sys.argv[1], sys.argv[2:])
        except ProtectionError as error:
            report_stop(sys.argv[1], error)
            sys.exit(1)
