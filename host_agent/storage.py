"""Local, read-only collection. Never accepts commands or paths from the cabinet."""
import hashlib
import json
from pathlib import Path
import re
import subprocess

ATA = {5: "reallocated", 187: "reported", 188: "timeouts", 193: "load_cycles", 196: "events",
       197: "pending", 198: "offline_bad", 199: "crc"}
NVME = {"critical_warning": "critical", "percentage_used": "wear", "available_spare": "spare",
        "available_spare_threshold": "threshold", "media_errors": "media", "num_err_log_entries": "log",
        "unsafe_shutdowns": "unsafe", "data_units_written": "written", "data_units_read": "read",
        "warning_temp_time": "warm_minutes", "critical_comp_time": "hot_minutes", "controller_busy_time": "busy",
        "host_reads": "host_reads", "host_writes": "host_writes"}
SAS = ("read", "write", "verify")


def run(*args):
    try:
        result = subprocess.run(args, capture_output=True, timeout=20, env={"LC_ALL": "C", "PATH": "/usr/sbin:/usr/bin"})
        return result.returncode, result.stdout.decode(errors="replace")
    except (OSError, subprocess.TimeoutExpired):
        return -1, ""


def identity(value):
    return hashlib.sha256(value.encode()).hexdigest()


def numbers(data):
    return {key: value for key, value in data.items() if type(value) is int and value >= 0}


def smart(data, code, slot):
    model = str(data.get("model_name") or data.get("product") or "Диск")[:100]
    serial = str(data.get("serial_number") or "").strip()
    values = {"hours": data.get("power_on_time", {}).get("hours"), "cycles": data.get("power_cycle_count"),
              "temperature": data.get("temperature", {}).get("current"),
              "grown": data.get("scsi_grown_defect_list"),
              "ata_log": data.get("ata_smart_error_log", {}).get("summary", {}).get("count")}
    attributes = []
    for item in data.get("ata_smart_attributes", {}).get("table", []):
        raw = item.get("raw", {}).get("value")
        if item["id"] in ATA:
            values[ATA[item["id"]]] = raw
        attributes.append({"name": str(item.get("name", ""))[:80], **numbers({
            "id": item["id"], "value": item.get("value"), "worst": item.get("worst"),
            "threshold": item.get("thresh"), "raw": raw,
        })})
    nvme = data.get("nvme_smart_health_information_log", {})
    values.update({key: nvme.get(source) for source, key in NVME.items()})
    for source, key in (("power_on_hours", "hours"), ("power_cycles", "cycles"), ("temperature", "temperature")):
        if values[key] is None:
            values[key] = nvme.get(source)
    for kind in SAS:
        counters = data.get("scsi_error_counter_log", {}).get(kind, {})
        values["sas_" + kind] = counters.get("total_uncorrected_errors")
        values["corrected_" + kind] = counters.get("total_errors_corrected")
    passed = data.get("smart_status", {}).get("passed")
    if passed is False or (code >= 0 and code & 8) or values.get("critical"):
        state = "FAILED"
    elif code < 0 or code & 3 or passed is not True:
        state = "UNKNOWN"
    elif (code & 0x94 or values.get("pending") or values.get("offline_bad")
          or (values.get("wear") or 0) >= 100
          or (values.get("spare") is not None and values["spare"] < (values.get("threshold") or 0))):
        state = "WARNING"
    else:
        state = "PASSED"
    return {"id": identity(model + ":" + serial) if serial else "", "slot": slot, "model": model,
            "state": state, "values": numbers(values), "attributes": attributes}


def devices():
    code, raw = run("/usr/sbin/smartctl", "--scan", "-j")
    try:
        scan = json.loads(raw)["devices"]
    except (ValueError, KeyError, TypeError):
        scan = []
        code = -1
    found = {}
    for item in scan:
        name, driver = item["name"], item["type"]
        if not re.fullmatch(r"/dev/[a-zA-Z0-9_./-]+", name) or ".." in name or not re.fullmatch(r"[a-zA-Z0-9_,+.-]+", driver):
            code = -1
            continue
        if driver == "scsi" and re.fullmatch("/dev/sd[a-z]+", name):
            driver = "auto"  # allow SAT detection on SATA devices
        found.setdefault(name, []).append(driver)
    for path in Path("/sys/block").glob("*"):
        if re.fullmatch(r"(sd|hd|vd)[a-z]+", path.name):
            found.setdefault("/dev/" + path.name, ["auto"])
    for path in Path("/sys/class/nvme").glob("nvme[0-9]*"):
        if not any(re.fullmatch("/dev/" + path.name + r"(n\d+)?", device) for device in found):
            found["/dev/" + path.name] = ["nvme"]
    disks = []
    for name, drivers in sorted(found.items()):
        for driver in drivers:
            slot = name.removeprefix("/dev/") + (":" + driver if len(drivers) > 1 else "")
            standby = [] if driver == "nvme" else ["-n", "standby"]
            status, raw = run("/usr/sbin/smartctl", "-a", "-j", *standby, "-d", driver, name)
            try:
                disks.append(smart(json.loads(raw), status, slot))
            except (KeyError, TypeError, AttributeError, ValueError):
                disks.append(smart({}, -1, slot))
    return disks, code == 0


def leaf(device, ids):
    short = Path(device).name
    # Resolve by-id without following arbitrary paths supplied by a pool.
    if re.fullmatch("[A-Za-z0-9_.:+-]+", short) and short not in (".", ".."):
        alias = Path("/dev/disk/by-id") / short
        if alias.is_symlink():
            short = alias.resolve().name
        if re.fullmatch(r"(?:sd|hd|vd)[a-z]+[0-9]*|nvme[0-9]+n[0-9]+(?:p[0-9]+)?", short):
            slot = short.rstrip("0123456789")
            if short.startswith("nvme"):
                slot = short.rsplit("n", 1)[0]
            return short, ids.get(slot) or device
    return "Диск " + identity(device)[:6], device


def pools(raw, ids=None):
    result = []
    for block in re.split(r"^\s*pool: ", raw, flags=re.M)[1:]:
        name = block.splitlines()[0].strip()
        state = re.search(r"^\s*state: (\S+)", block, re.M)
        if not state:
            raise ValueError
        pool = {"name": name, "state": state[1], "members": [],
                "errors": "errors: No known data errors" not in block,
                "scan": "resilver" if "resilver in progress" in block else
                        "scrub" if "scrub in progress" in block else "idle"}
        for match in re.finditer(r"^\s*(\S+)\s+(\w+)\s+(\d+)\s+(\d+)\s+(\d+)(?=\s|$)", block, re.M):
            device, health, read, write, checksum = match.groups()
            # A leaf name may contain a drive serial. Never send raw by-id paths.
            if device == name or re.fullmatch(r"(raidz[123]|mirror|draid\w*)-\d+", device):
                label, key = device, device
            else:
                label, key = leaf(device, ids or {})
            pool["members"].append({"id": identity(name + ":" + key), "label": label, "state": health,
                                    "values": {"read": int(read), "write": int(write), "checksum": int(checksum)}})
        if not pool["members"]:
            raise ValueError
        result.append(pool)
    return result


def snapshot():
    disks, smart_ok = devices()
    code, raw = run("/usr/sbin/zpool", "status", "-p")
    try:
        groups = pools(raw, {d["slot"]: d["id"] for d in disks}) if code == 0 else []
    except ValueError:
        groups = []
    return {"disks": disks, "smart_ok": smart_ok, "pools": groups, "zfs_ok": bool(groups)}


if __name__ == "__main__":
    print(json.dumps(snapshot(), ensure_ascii=False))
