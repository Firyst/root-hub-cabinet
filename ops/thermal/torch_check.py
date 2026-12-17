"""Single Radeon VII smoke test inside the trusted rh-torch image."""
from pathlib import Path
import time
import torch


def read_card(card):
    temps = [int(Path(f"/sensor{card}/temp{i}_input").read_text()) / 1000 for i in (1, 2, 3)]
    if any(not 0 < temp < limit for temp, limit in zip(temps, (65, 75, 65))):
        raise RuntimeError(f"Temperature outside test limits: {temps}")
    if not 0 < int(Path(f"/sensor{card}/power1_cap").read_text()) <= 100000000:
        raise RuntimeError("Check power limit")
    return temps


def sample():
    read_card(1)
    return read_card(0)


sample()
if torch.cuda.device_count() != 1 or not torch.version.hip:
    raise RuntimeError("Expected one ROCm GPU")
print(torch.__version__, torch.version.hip, torch.cuda.get_device_name(), flush=True)
x = torch.ones((2048, 2048), device="cuda")
y = torch.empty_like(x)
start = last = time.monotonic()
peak = sample()
count = 0
while time.monotonic() - start < 62:
    temps = sample()
    peak = list(map(max, peak, temps))
    torch.mm(x, x, out=y)
    torch.cuda.synchronize()
    count += 1
    now = time.monotonic()
    if now - last >= 5:
        print(round(now-start, 1), count, temps, "busy", Path("/busy").read_text().strip(), flush=True)
        last = now
    time.sleep(0.004)
if not torch.all(y == 2048).item():
    raise RuntimeError("Unexpected matrix product")
print("OK", time.monotonic()-start, count, "peak", peak)
