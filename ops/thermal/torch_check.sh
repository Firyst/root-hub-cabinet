#!/usr/bin/env bash
# Trusted diagnostic only. ROCR_VISIBLE_DEVICES is not an isolation boundary.
set -euo pipefail
cd "$(dirname "$0")"
export XDG_RUNTIME_DIR=/run/user/$(id -u)
exec 9>"$XDG_RUNTIME_DIR/root-hub-thermal.lock"
flock -n 9
systemctl is-active --quiet root-hub-gpu-sensors
args=()
for i in 0 1; do
    device=/sys/bus/pci/devices/0000:0$((i+1)):00.0
    hw=$(realpath "$device"/hwmon/hwmon*)
    render=("$device"/drm/renderD*)
    [[ $(cat "$hw"/temp{1,2,3}_label | paste -sd,) == edge,junction,mem ]]
    [[ $(cat "$device/gpu_busy_percent") == 0 ]]
    args+=(--device="/dev/dri/${render[0]##*/}" --mount "type=bind,src=$hw,dst=/sensor$i,ro")
    if (( i == 0 )); then args+=(--mount "type=bind,src=$(realpath "$device")/gpu_busy_percent,dst=/busy,ro"); fi
done
podman run --rm --pull=never --network=none --timeout=90 --group-add keep-groups \
    --device=/dev/kfd "${args[@]}" -e ROCR_VISIBLE_DEVICES=0 --read-only \
    --cap-drop=ALL --security-opt=no-new-privileges -i localhost/rh-torch:rocm62 python -u - <torch_check.py
