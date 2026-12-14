#!/usr/bin/env bash
set -euo pipefail
script_dir="$(dirname -- "${BASH_SOURCE[0]}")"
exec "$script_dir/manage.sh" shell --verbosity 0 -c '
from cabinet.models import MIN_VM_RESOURCES
from cabinet.provisioning import ProvisionError, VM_IDS, provision_target
from cabinet.proxmox import ProxmoxError

try:
    node, used = provision_target(MIN_VM_RESOURCES["disk_mib"])
except (ProvisionError, ProxmoxError) as error:
    raise SystemExit(f"Proxmox: {error}")
free = [vmid for vmid in VM_IDS if vmid not in used]
if not free:
    raise SystemExit("В диапазоне выдачи нет свободных VMID.")
print(f"Узел {node}. Свободных VMID: {len(free)}. Первый доступный: {free[0]}.")
'
