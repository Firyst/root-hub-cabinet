VM_RESOURCES = (
    ("machine_count", "ВМ", False),
    ("vcpus", "vCPU", False),
    ("ram_mib", "ОЗУ", True),
    ("disk_mib", "Диск", True),
)


def summarize_vm_quota(machines, quota):
    summary = []
    for field, label, is_storage in VM_RESOURCES:
        if field == "machine_count":
            used, incomplete = len(machines), False
        else:
            amounts = [getattr(machine, field) for machine in machines]
            known = [amount for amount in amounts if amount is not None]
            used = sum(known) if known or not amounts else None
            incomplete = len(known) != len(amounts)

        limit = getattr(quota, field, None)
        summary.append({
            "label": label,
            "is_storage": is_storage,
            "used": used,
            "limit": limit,
            "incomplete": incomplete,
            "over_limit": limit is not None and used is not None and used > limit,
        })
    return summary
