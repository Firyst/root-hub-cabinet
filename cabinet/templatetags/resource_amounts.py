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
