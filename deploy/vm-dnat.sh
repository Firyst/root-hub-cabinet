#!/usr/bin/env bash
# TCP mappings for VM100..199. Default: print a fragment for the *nat table.
set -euo pipefail

rules() {
    local vm port target
    for ((vm=100; vm<=199; vm++)); do
        for ((port=40000+vm*10; port<40000+vm*10+10; port++)); do
            target=$port
            if (( port % 10 == 0 )); then target=22; fi
            printf '%s\n' "-A PREROUTING -d 192.168.1.45/32 -i vmbr0 -p tcp -m tcp --dport $port -j DNAT --to-destination 192.168.100.$vm:$target"
        done
    done
}

case ${1:---print} in
    --print) rules; exit 0 ;;
    --preview|--apply) ;;
    *) echo "Usage: $0 [--print|--preview|--apply]" >&2; exit 2 ;;
esac

# Compare against the canonical iptables-save output. Keep all existing rules.
exec 9>/run/root-hub-dnat.lock
flock 9
current=$(iptables-save -t nat)
missing=$(rules | awk '
    NR==FNR { seen[$0]=1; next }
    !($0 in seen)
' <(printf '%s\n' "$current") -)
if [[ -z $missing ]]; then
    echo "All 1000 rules already present." >&2
    exit 0
fi
if [[ $1 == --preview ]]; then
    printf '%s\n' "$missing"
    exit 0
fi
# A single 1000-rule netlink message can exceed the kernel socket limit.
mapfile -t lines <<< "$missing"
for phase in test apply; do
    opts=(--wait 10 --noflush)
    if [[ $phase == test ]]; then opts+=(--test); fi
    for ((i=0; i<${#lines[@]}; i+=100)); do
        printf '%s\n' '*nat' "${lines[@]:i:100}" COMMIT | iptables-restore "${opts[@]}"
    done
done
