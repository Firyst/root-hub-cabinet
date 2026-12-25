#!/usr/bin/python3 -I
"""Restricted root helper to persist and apply the GPU PPT limit via root-hub-gpu-power.service."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

MIN_WATTS = 50
MAX_WATTS = 200
STEP_WATTS = 10
DEFAULT_WATTS = 150
STATE_FILE = Path("/etc/root-hub/gpu-power-watts")
SERVICE = "root-hub-gpu-power.service"


def validate_watts(value):
    if type(value) is not int or not (MIN_WATTS <= value <= MAX_WATTS) or value % STEP_WATTS != 0:
        raise ValueError(f"Мощность должна быть от {MIN_WATTS} до {MAX_WATTS} Вт с шагом {STEP_WATTS} Вт.")
    return value


def write_state(path, text):
    path.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".gpu-power-", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_name, 0o644)
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def set_power(watts, state_file=STATE_FILE, service=SERVICE):
    watts = validate_watts(watts)
    previous = state_file.read_text(encoding="utf-8") if state_file.is_file() else None
    write_state(state_file, f"{watts}\n")
    result = subprocess.run(
        ["/usr/bin/systemctl", "restart", service],
        stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=15,
    )
    if result.returncode != 0:
        try:
            if previous is None:
                state_file.unlink(missing_ok=True)
            else:
                write_state(state_file, previous)
        except OSError:
            pass
        detail = (result.stderr or result.stdout).strip()
        raise RuntimeError(detail or f"Не удалось перезапустить {service}.")
    return watts


if __name__ == "__main__":
    if os.getuid() != 0 or len(sys.argv) != 1:
        sys.exit("Invalid invocation")
    try:
        req = json.loads(sys.stdin.buffer.readline(128))
        watts = set_power(req["watts"])
        print(json.dumps({"watts": watts}))
    except (ValueError, TypeError, KeyError, OSError, RuntimeError, subprocess.TimeoutExpired) as error:
        print(str(error), file=sys.stderr)
        sys.exit(1)
