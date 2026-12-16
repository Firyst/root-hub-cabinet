#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"
die() { echo "$*" >&2; exit 1; }
export XDG_RUNTIME_DIR=${XDG_RUNTIME_DIR:-/run/user/$(id -u)}
[[ -d $XDG_RUNTIME_DIR && -O $XDG_RUNTIME_DIR ]] || die "Нет каталога Podman: $XDG_RUNTIME_DIR"
seconds=${1:-30}
if [[ $seconds == --check ]]; then
    seconds=0
else
    [[ $seconds =~ ^[1-9][0-9]{0,4}$ ]] && (( seconds <= 86400 )) || die "Укажи 1–86400 секунд или --check"
fi
image=localhost/root-hub-rocm:test
systemctl is-active --quiet root-hub-gpu-sensors || die "Служба датчиков GPU не активна"
exec 9>"$XDG_RUNTIME_DIR/root-hub-thermal.lock"
flock -n 9 || die "Другой тест уже запущен"
tmp=$(mktemp -d)
trap 'rm -f "$tmp/load"; rmdir "$tmp"' EXIT
expected=0
args=(--device=/dev/kfd)
for i in 0 1; do
    device=/sys/bus/pci/devices/0000:0$((i+1)):00.0
    hw=("$device"/hwmon/hwmon*)
    render=("$device"/drm/renderD*)
    [[ $(cat "$hw/name") == amdgpu ]] || die "GPU $i: драйвер amdgpu недоступен"
    cap=$(cat "$hw/power1_cap")
    echo "GPU $i: PPT = $cap µW" >&2
    [[ $cap =~ ^[1-9][0-9]{0,8}$ ]] && (( cap <= 150000000 )) || die "GPU $i: требуется PPT до 150 Вт включительно"
    if (( i == 0 )); then expected=$cap; fi
    (( cap == expected )) || die "Лимиты двух GPU отличаются"
    [[ $(cat "$hw"/temp{1,2,3}_label | paste -sd,) == edge,junction,mem ]] || die "GPU $i: неожиданный набор датчиков"
    [[ $(cat "$device/gpu_busy_percent") == 0 ]] || die "GPU $i занята"
    args+=(--device="/dev/dri/${render[0]##*/}" --mount "type=bind,src=$(realpath "$hw"),dst=/sensor$i,ro" --mount "type=bind,src=$(realpath "$device")/gpu_busy_percent,dst=/busy$i,ro")
done
podman run --rm --pull=never --network=none -v "$PWD/load.cpp:/load.cpp:ro" -v "$tmp:/out" "$image" hipcc --offload-arch=gfx906 -O2 /load.cpp -o /out/load
podman run --name rh-thermal --rm --pull=never --network=none --timeout "$((seconds+15))" --group-add keep-groups "${args[@]}" -v "$tmp:/test:ro" "$image" /test/load "$seconds" "$expected"
