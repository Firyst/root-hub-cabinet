#!/bin/bash
# Only lower PPT on the two passed-through Radeon VII cards.
set -euo pipefail
shopt -s nullglob
for slot in 01 02; do
    dev=/sys/bus/pci/devices/0000:$slot:00.0
    [[ $(<"$dev/vendor") == 0x1002 && $(<"$dev/device") == 0x66af ]]
    caps=("$dev"/hwmon/hwmon*/power1_cap)
    [[ ${#caps[@]} == 1 ]]
    cap=${caps[0]}
    [[ $(<"${cap%/*}/name") == amdgpu ]]
    current=$(<"$cap")
    if (( current > 120000000 )); then
        echo 120000000 > "$cap"
    fi
    actual=$(<"$cap")
    echo "$slot:00.0 PPT $actual microwatts"
    (( actual > 0 && actual <= 120000000 ))
done
