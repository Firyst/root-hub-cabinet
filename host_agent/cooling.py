"""Two independent fan zones. All temperatures on the wire are milli-degrees C."""
import argparse
import hashlib
import hmac
import logging
import os
from pathlib import Path
import re
import secrets
import signal
import socket
import struct
import subprocess
import time

HOST = "192.168.100.1"
COMPUTE = "192.168.100.101"
PORT = 49261
KEY = Path(os.environ.get("CREDENTIALS_DIRECTORY", "/etc/root-hub")) / "cooling.key"
CPU, GPU = 0x10, 0x11
NAMES = {CPU: "CPU", GPU: "GPU"}
CARDS = ("0000:01:00.0", "0000:02:00.0")
SENSORS = ("edge", "junction", "mem")
READINGS = struct.Struct("!6i")
ERRORS = (OSError, ValueError, IndexError, KeyError, RuntimeError, subprocess.SubprocessError)


def require(ok, message):
    if not ok:
        raise ValueError(message)


def pwm(temp):
    """Nearest byte, rounding half up. The minimum is 63.75 of 255."""
    if type(temp) is not int or not 0 < temp < 150000:
        return 255
    offset = min(35000, max(0, temp - 25000))
    return (255 * (35000 + 3 * offset) + 70000) // 140000


def temperature(label):
    prefix = label.name.removesuffix("_label")
    fault = label.with_name(prefix + "_fault")
    try:
        require(int(fault.read_text()) == 0, f"{label}: sensor fault")
    except FileNotFoundError:
        pass
    value = int(label.with_name(prefix + "_input").read_text())
    require(0 < value < 150000, f"{label}: invalid temperature")
    return value


def cpu_readings(hwmon=Path("/sys/class/hwmon"), cpus=Path("/sys/devices/system/cpu")):
    # Both SMT threads share one physical core sensor.
    expected = set()
    for cpu in cpus.glob("cpu[0-9]*"):
        topology = cpu / "topology"
        pair = tuple(int((topology / field).read_text()) for field in ("physical_package_id", "core_id"))
        require(min(pair) >= 0, "unknown CPU topology")
        expected.add(pair)
    require(expected, "no physical cores")
    readings = {}
    for hw in hwmon.glob("hwmon*"):
        if (hw / "name").read_text().strip() != "coretemp":
            continue
        labels = {path: path.read_text().strip() for path in hw.glob("temp*_label")}
        packages = [int(label.split()[-1]) for label in labels.values() if re.fullmatch(r"Package id \d+", label)]
        require(len(packages) == 1, "missing CPU package label")
        for path, label in labels.items():
            if re.fullmatch(r"Core \d+", label):
                key = (packages[0], int(label.split()[-1]))
                require(key not in readings, "duplicate CPU core")
                readings[key] = temperature(path)
    require(readings.keys() == expected, f"coretemp and topology disagree: {readings.keys() ^ expected}")
    return tuple(readings[key] for key in sorted(readings))


def gpu_readings(pci=Path("/sys/bus/pci/devices")):
    readings = []
    for card in CARDS:
        monitors = [hw for hw in (pci / card / "hwmon").glob("hwmon*")
                    if (hw / "name").read_text().strip() == "amdgpu"]
        require(len(monitors) == 1, f"missing amdgpu at {card}")
        labels = {}
        for path in monitors[0].glob("temp*_label"):
            name = path.read_text().strip()
            require(name not in labels, "duplicate GPU sensor")
            labels[name] = path
        readings.extend(temperature(labels[name]) for name in SENSORS)
    return tuple(readings)


def key():
    secret = bytes.fromhex(KEY.read_text().strip())
    require(len(secret) == 32, "invalid cooling key")
    return secret


def sign(secret, body):
    return body + hmac.digest(secret, body, hashlib.sha256)


def valid(secret, packet, length):
    return len(packet) == length + 32 and hmac.compare_digest(packet, sign(secret, packet[:-32]))


def serve():
    secret = key()
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.bind((COMPUTE, PORT))
        while True:
            packet, peer = sock.recvfrom(128)
            if peer[0] != HOST or not valid(secret, packet, 16):
                continue
            try:
                values = gpu_readings()
                sock.sendto(sign(secret, packet[:16] + READINGS.pack(*values)), peer)
            except ERRORS as error:
                logging.error("GPU telemetry unavailable: %s", error)


def decode(secret, nonce, reply):
    require(valid(secret, reply, 16 + READINGS.size) and reply[:16] == nonce, "invalid GPU response")
    values = READINGS.unpack(reply[16:-32])
    require(all(0 < n < 150000 for n in values), "invalid GPU temperature")
    return values


def poll():
    secret = key()
    nonce = secrets.token_bytes(16)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.settimeout(0.65)
        sock.bind((HOST, 0))
        sock.connect((COMPUTE, PORT))
        started = time.monotonic()
        sock.send(sign(secret, nonce))
        reply = sock.recv(128)
        require(time.monotonic() - started < 1, "stale GPU response")
        return decode(secret, nonce, reply)


def write(zone, duty):
    require(zone in NAMES and type(duty) is int and 0 <= duty <= 255, "invalid PWM command")
    subprocess.run(["/usr/bin/ipmitool", "-I", "open", "raw", "0x30", "0x91", "0x5a", "0x03",
                    f"0x{zone:02x}", f"0x{duty:02x}"], check=True, timeout=2, stdin=subprocess.DEVNULL)


def full_speed():
    failed = []
    for zone in (CPU, GPU):
        try:
            write(zone, 255)
        except ERRORS as error:
            failed.append(NAMES[zone])
            logging.critical("Cannot set %s to maximum: %s", NAMES[zone], error)
    if failed:
        raise RuntimeError("Check BMC immediately: " + ", ".join(failed))


def measure(zone):
    try:
        values = cpu_readings() if zone == CPU else poll()
        return pwm(max(values)), values, ""
    except ERRORS as error:
        return 255, (), str(error) or type(error).__name__


def cycle(previous, control, verbose=False):
    healthy = True
    for zone, label in NAMES.items():
        duty, values, error = measure(zone)
        healthy &= not error
        now = time.monotonic()
        old, last, problem = previous.get(zone, (None, 0, None))
        if verbose and values:
            logging.info("%s temperatures °C: %s", label, [v / 1000 for v in values])
        if verbose or duty != old or error != problem or now - last >= 30:
            detail = f"fallback: {error}" if error else f"max={max(values)/1000:g}°C n={len(values)}"
            logging.info("%s %s %s PWM=%.1f%% (0x%02x)", "AUTO" if control else "MONITOR",
                         label, detail, duty * 100 / 255, duty)
            if control:
                write(zone, duty)
            previous[zone] = (duty, now, error)
    return healthy


def watchdog():
    address = os.environ.get("NOTIFY_SOCKET")
    if address:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
            sock.settimeout(1)
            sock.sendto(b"WATCHDOG=1", address.replace("@", "\x00", 1) if address.startswith("@") else address)


def stop(signum, frame):
    raise SystemExit(0)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=("gpu", "serve", "check", "monitor", "auto", "full"))
    mode = parser.parse_args().mode
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    if mode == "gpu":
        values = gpu_readings()
        for index, card in enumerate(CARDS):
            print(card, {name: values[3 * index + n] / 1000 for n, name in enumerate(SENSORS)})
        return
    if mode == "serve":
        return serve()
    if mode == "check":
        raise SystemExit(0 if cycle({}, False, True) else 1)
    if mode == "full":
        return full_speed()
    control = mode == "auto"
    if control:
        # The systemd unit also runs an independent full-speed command on exit.
        signal.signal(signal.SIGTERM, stop)
        full_speed()
    previous = {}
    try:
        while True:
            started = time.monotonic()
            cycle(previous, control)
            watchdog()
            time.sleep(max(0, 1 - (time.monotonic() - started)))
    finally:
        if control:
            full_speed()


if __name__ == "__main__":
    main()
