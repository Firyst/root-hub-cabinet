#!/bin/bash
# Apply the configured PPT power cap (50-200 W, step 10 W) to the two passed-through AMD GPUs.
set -euo pipefail
shopt -s nullglob

STATE_FILE="/etc/root-hub/gpu-power-watts"
watts=150
if [[ -f "$STATE_FILE" ]]; then
    watts=$(tr -d '[:space:]' < "$STATE_FILE")
fi
if [[ ! "$watts" =~ ^[0-9]+$ ]] || (( watts < 50 || watts > 200 || watts % 10 != 0 )); then
    echo "Invalid GPU power cap in $STATE_FILE: '$watts' (expected 50..200 step 10)" >&2
    exit 1
fi
target=$(( watts * 1000000 ))

cards=()
for dev in /sys/bus/pci/drivers/amdgpu/????:??:??.?; do
    if [[ $(<"$dev/vendor") == 0x1002 && ( $(<"$dev/device") == 0x66af || $(<"$dev/device") == 0x66a1 ) ]]; then
        cards+=("$dev")
    fi
done
if (( ${#cards[@]} != 2 )); then
    echo "Expected two Radeon VII / MI50 devices, found ${#cards[@]}" >&2
    exit 1
fi
for dev in "${cards[@]}"; do
    [[ $(<"$dev/vendor") == 0x1002 && ( $(<"$dev/device") == 0x66af || $(<"$dev/device") == 0x66a1 ) ]]
    caps=("$dev"/hwmon/hwmon*/power1_cap)
    [[ ${#caps[@]} == 1 ]]
    cap=${caps[0]}
    [[ $(<"${cap%/*}/name") == amdgpu ]]
    current=$(<"$cap")
    if (( current != target )); then
        echo "$target" > "$cap"
    fi
    actual=$(<"$cap")
    echo "${dev##*/} PPT $actual microwatts"
    (( actual == target && actual > 0 && actual <= 200000000 ))
done
