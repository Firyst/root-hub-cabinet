from django.contrib import admin

from .models import VirtualMachine, VirtualMachineRequest


@admin.register(VirtualMachine)
class VirtualMachineAdmin(admin.ModelAdmin):
    list_display = ("name", "vmid", "owner", "status", "active_until")
    list_select_related = ("owner",)
    search_fields = ("name", "vmid__exact", "owner__username")


@admin.register(VirtualMachineRequest)
class VirtualMachineRequestAdmin(admin.ModelAdmin):
    list_display = ("id", "owner", "operating_system", "vcpus", "ram_mib", "disk_mib", "subdomain", "created_at")
    list_select_related = ("owner",)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False
