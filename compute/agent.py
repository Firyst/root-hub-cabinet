"""Read-only Linux telemetry. No Django, container runtime or GPU device access."""
import argparse
from http.client import HTTPException
import json
import os
from pathlib import Path
import re
import shutil
import sys
import time
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import build_opener, HTTPRedirectHandler, Request


def read(path):
    try:
        return path.read_text().strip()
    except OSError:
        return ""


def number(path, divisor=1):
    try:
        return round(int(read(path)) / divisor, 2)
    except (ValueError, OverflowError):
        return None


def cards(drm):
    result = []
    for render in sorted(drm.glob("renderD[0-9]*")):
        device = render / "device"
        if read(device / "vendor") != "0x1002":
            continue
        hw = next((device / "hwmon").glob("hwmon*"), device / "hwmon")
        temperatures = {read(label): number(label.with_name(label.name.replace("label", "input")), 1000)
                        for label in hw.glob("temp*_label")}
        power = number(hw / "power1_average", 10**6)
        if power is None:
            power = number(hw / "power1_input", 10**6)
        model = read(device / "product_name")
        if not model:
            dev_id, rev = read(device / "device"), read(device / "revision")
            if dev_id == "0x66a1":
                model = "Instinct MI50"
            elif dev_id == "0x66af" and rev == "0xc1":
                model = "Radeon VII"
        result.append({
            "id": device.resolve().name, "name": model or "AMD GPU",
            "usage": number(device / "gpu_busy_percent"),
            "used_mib": number(device / "mem_info_vram_used", 2**20),
            "total_mib": number(device / "mem_info_vram_total", 2**20),
            "edge": temperatures.get("edge"), "hotspot": temperatures.get("junction"),
            "hbm": temperatures.get("mem"), "power": power,
            "core_mhz": number(hw / "freq1_input", 10**6),
            "memory_mhz": number(hw / "freq2_input", 10**6),
        })
    return result


def cpu_ticks():
    ticks = list(map(int, Path("/proc/stat").read_text().splitlines()[0].split()[1:9]))
    return sum(ticks), ticks[3] + ticks[4]


def snapshot(previous, current):
    total = current[0] - previous[0]
    idle = current[1] - previous[1]
    memory = {line.split(":")[0]: int(line.split()[1]) // 1024
              for line in Path("/proc/meminfo").read_text().splitlines() if line.startswith(("MemTotal:", "MemAvailable:"))}
    disks = []
    for name, path in (("system", "/"), ("bulk", "/srv/root-hub/bulk")):
        if os.path.ismount(path):
            usage = shutil.disk_usage(path)
            disks.append({"name": name, "used_gib": round(usage.used / 2**30, 2),
                          "total_gib": round(usage.total / 2**30, 2)})
    return {
        "uptime": int(float(read(Path("/proc/uptime")).split()[0])),
        "cpus": os.cpu_count(), "load": list(os.getloadavg()),
        "cpu_percent": round(100 * (total-idle) / total, 2) if 0 <= idle <= total and total else None,
        "ram_total_mib": memory["MemTotal"], "ram_free_mib": memory["MemAvailable"],
        "disks": disks, "gpus": cards(Path("/sys/class/drm")),
    }


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--snapshot", action="store_true")
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    if not args.snapshot:
        base = os.environ["COMPUTE_URL"].rstrip("/")
        node = os.environ["COMPUTE_NODE"]
        token = os.environ["COMPUTE_TOKEN"]
        url = urlsplit(base)
        if (url.scheme != "https" or not url.hostname or url.username or url.query or url.fragment
                or not re.fullmatch("[a-z0-9-]{1,48}", node) or len(token) < 32):
            sys.exit("Invalid compute configuration")
        endpoint = f"{base}/cabinet/tasks/worker/v1/{node}/heartbeat/"
        client = build_opener(NoRedirect())
    previous = cpu_ticks()
    time.sleep(1)
    delay = 3
    while True:
        try:
            current = cpu_ticks()
            data = json.dumps(snapshot(previous, current)).encode()
            previous = current
            if args.snapshot:
                print(data.decode())
                return
            request = Request(endpoint, data, {"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
            with client.open(request, timeout=5) as response:
                if response.status != 204:
                    raise ValueError("Unexpected response")
            if args.once:
                return
            delay = 3
        except (OSError, HTTPException, ValueError, KeyError, IndexError) as exc:
            error = f"HTTP {exc.code}" if isinstance(exc, HTTPError) else type(exc).__name__
            print(f"Telemetry failed ({error})", file=sys.stderr)
            if args.snapshot or args.once:
                sys.exit(1)
            delay = min(delay * 2, 30)
        time.sleep(delay)


if __name__ == "__main__":
    main()
