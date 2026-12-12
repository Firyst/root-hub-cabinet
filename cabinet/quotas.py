from django.utils import timezone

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
            amounts = []
            for machine in machines:
                amount = getattr(machine, field)
                change = getattr(machine, "configuration_change", None)
                if amount is not None and change and change.pending:
                    amount = max(amount, getattr(change, field))
                amounts.append(amount)
            known = [amount for amount in amounts if amount is not None]
            used = sum(known) if known or not amounts else None
            incomplete = len(known) != len(amounts)

        limit = getattr(quota, field, None)
        summary.append({
            "field": field,
            "label": label,
            "is_storage": is_storage,
            "used": used,
            "limit": limit,
            "incomplete": incomplete,
            "over_limit": limit is not None and used is not None and used > limit,
        })
    return summary


def vm_quota_state(owner):
    machines = list(owner.virtual_machines.select_related('configuration_change'))
    pending_requests = list(owner.virtual_machine_requests.filter(machine__isnull=True))
    quota = getattr(owner, "virtual_machine_quota", None)
    summary = summarize_vm_quota(machines + pending_requests, quota)
    return machines, pending_requests, summary, quota


def quota_is_expired(quota):
    return bool(quota and quota.active_until and quota.active_until <= timezone.now())


def quota_problem(summary, requested, quota, *, increases_only=False):
    if quota_is_expired(quota) and (not increases_only or any(requested.values())):
        return "Срок действия квоты истёк."
    for resource in summary:
        limit = resource["limit"]
        if limit is None or (increases_only and requested[resource["field"]] == 0):
            continue
        label = resource["label"]
        if (resource["used"] or 0) + requested[resource["field"]] > limit:
            return f"Недостаточно квоты на {label}."
        if resource["incomplete"]:
            return f"Не удаётся проверить квоту на {label}. Заполнены не все конфигурации ВМ."
    return None
