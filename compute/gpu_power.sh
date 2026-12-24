#!/bin/bash
# Only lower PPT on the two passed-through Radeon VII cards.
set -euo pipefail
shopt -s nullglob
cards=()
for dev in /sys/bus/pci/drivers/amdgpu/????:??:??.?; do
    if [[ $(<"$dev/vendor") == 0x1002 && ( $(<"$dev/device") == 0x66af || $(<"$dev/device") == 0x66a1 ) ]]; then
        cards+=("$dev")
    fi
done
if (( ${#cards[@]} != 2 )); then
    echo "Expected two Radeon VII devices, found ${#cards[@]}" >&2
    exit 1
fi
for dev in "${cards[@]}"; do
    [[ $(<"$dev/vendor") == 0x1002 && ( $(<"$dev/device") == 0x66af || $(<"$dev/device") == 0x66a1 ) ]]
    caps=("$dev"/hwmon/hwmon*/power1_cap)
    [[ ${#caps[@]} == 1 ]]
    cap=${caps[0]}
    [[ $(<"${cap%/*}/name") == amdgpu ]]
    current=$(<"$cap")
    if (( current != 150000000 )); then
        echo 150000000 > "$cap"
    fi
    actual=$(<"$cap")
    echo "${dev##*/} PPT $actual microwatts"
    (( actual > 0 && actual <= 150000000 ))
done
