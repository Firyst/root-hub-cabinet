from django import template
from django.utils.formats import localize

register = template.Library()


@register.filter
def storage_amount(mib):
    if mib is None:
        return "—"
    gib, remainder = divmod(mib, 1024)
    if mib and not remainder:
        return f"{localize(gib)} ГиБ"
    return f"{localize(mib)} МиБ"


@register.filter
def uptime_duration(seconds):
    if seconds is None or seconds == "":
        return "—"
    if seconds < 60:
        return f"{seconds} сек"
    days, remainder = divmod(seconds, 86400)
    hours, remainder = divmod(remainder, 3600)
    minutes = remainder // 60
    return " ".join(
        f"{value} {unit}"
        for value, unit in ((days, "д"), (hours, "ч"), (minutes, "мин"))
        if value
    )
