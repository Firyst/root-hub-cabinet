from django.contrib import admin

from .models import TaskAsset, VirtualMachine, VirtualMachineRequest


@admin.register(VirtualMachine)
class VirtualMachineAdmin(admin.ModelAdmin):
    list_display = ("name", "vmid", "owner", "status")
    exclude = ("active_until", "load_average_1m", "load_average_5m", "load_average_15m")
    list_select_related = ("owner",)
    search_fields = ("name", "vmid__exact", "owner__username")


@admin.register(VirtualMachineRequest)
class VirtualMachineRequestAdmin(admin.ModelAdmin):
    list_display = ("id", "owner", "machine", "stage", "operating_system", "vcpus", "ram_mib", "disk_mib", "subdomain", "created_at")
    list_select_related = ("owner",)

    def has_delete_permission(self, request, obj=None):
        return (obj is None or obj.machine_id is None) and super().has_delete_permission(request, obj)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False


@admin.register(TaskAsset)
class TaskAssetAdmin(admin.ModelAdmin):
    list_display = ("name", "kind", "owner", "enabled")
    list_filter = ("kind", "enabled")
    list_select_related = ("owner",)
