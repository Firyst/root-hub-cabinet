from django.contrib import admin

from .models import VirtualMachine


@admin.register(VirtualMachine)
class VirtualMachineAdmin(admin.ModelAdmin):
    list_display = ("name", "vmid", "owner", "status", "active_until")
    list_select_related = ("owner",)
    search_fields = ("name", "vmid__exact", "owner__username")
