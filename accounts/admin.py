from django.contrib import admin
from django.contrib.auth.admin import UserAdmin

from cabinet.models import VirtualMachineQuota

from .models import User


class VirtualMachineQuotaInline(admin.StackedInline):
    model = VirtualMachineQuota
    max_num = 1
    extra = 1
    fields = ("machine_count", "vcpus", "ram_mib", "disk_mib", "active_until")


@admin.register(User)
class AccountAdmin(UserAdmin):
    inlines = (VirtualMachineQuotaInline,)
