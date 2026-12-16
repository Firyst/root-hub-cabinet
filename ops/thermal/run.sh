#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"
seconds=${1:-30}
[[ $seconds =~ ^[1-9][0-9]{0,4}$ ]] && (( seconds <= 86400 )) || exit 1
image=localhost/root-hub-rocm:test
systemctl is-active --quiet root-hub-gpu-sensors
exec 9>"$XDG_RUNTIME_DIR/root-hub-thermal.lock"
flock -n 9 || exit 1
tmp=$(mktemp -d)
trap 'rm -f "$tmp/load"; rmdir "$tmp"' EXIT
podman run --rm --pull=never --network=none -v "$PWD/load.cpp:/load.cpp:ro" -v "$tmp:/out" "$image" hipcc --offload-arch=gfx906 -O2 /load.cpp -o /out/load
args=(--device=/dev/kfd)
for i in 0 1; do
    device=/sys/bus/pci/devices/0000:0$((i+1)):00.0
    hw=("$device"/hwmon/hwmon*)
    render=("$device"/drm/renderD*)
    [[ $(cat "$hw/name") == amdgpu && $(cat "$hw/power1_cap") == 150000000 ]]
    [[ $(cat "$hw"/temp{1,2,3}_label | paste -sd,) == edge,junction,mem ]]
    [[ $(cat "$device/gpu_busy_percent") == 0 ]]
    args+=(--device="/dev/dri/${render[0]##*/}" --mount "type=bind,src=$(realpath "$hw"),dst=/sensor$i,ro" --mount "type=bind,src=$(realpath "$device")/gpu_busy_percent,dst=/busy$i,ro")
done
podman run --name rh-thermal --rm --pull=never --network=none --timeout "$((seconds+15))" --group-add keep-groups "${args[@]}" -v "$tmp:/test:ro" "$image" /test/load "$seconds"
