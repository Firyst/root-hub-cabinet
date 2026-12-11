import uuid

from django import forms

from .models import MIN_VM_RESOURCES, VirtualMachineRequest

MAX_INTEGER = 2_147_483_647
MIB_PER_GIB = 1024
MIN_RAM_GIB = MIN_VM_RESOURCES["ram_mib"] // MIB_PER_GIB
MIN_DISK_GIB = MIN_VM_RESOURCES["disk_mib"] // MIB_PER_GIB


class VirtualMachineRequestForm(forms.Form):
    submission_id = forms.UUIDField(initial=uuid.uuid4, widget=forms.HiddenInput)
    vcpus = forms.IntegerField(
        label="vCPU", min_value=MIN_VM_RESOURCES["vcpus"], max_value=MAX_INTEGER, initial=MIN_VM_RESOURCES["vcpus"]
    )
    ram_gib = forms.IntegerField(
        label="ОЗУ, ГиБ", min_value=MIN_RAM_GIB,
        max_value=MAX_INTEGER // MIB_PER_GIB, initial=MIN_RAM_GIB,
    )
    disk_gib = forms.IntegerField(
        label="Диск, ГиБ", min_value=MIN_DISK_GIB,
        max_value=MAX_INTEGER // MIB_PER_GIB, initial=MIN_DISK_GIB,
    )
    operating_system = forms.ChoiceField(
        label="Операционная система", choices=VirtualMachineRequest.OperatingSystem.choices
    )
    subdomain = forms.RegexField(
        label="Субдомен",
        required=False,
        regex=r"\A[a-zA-Z0-9](?:[a-zA-Z0-9-]*[a-zA-Z0-9])?\Z",
        max_length=63,
        widget=forms.TextInput(attrs={"placeholder": "my-vm", "spellcheck": "false"}),
        error_messages={"invalid": "Используйте латинские буквы, цифры и дефисы внутри имени."},
    )

    def requested_resources(self):
        return {
            "machine_count": 1,
            "vcpus": self.cleaned_data["vcpus"],
            "ram_mib": self.cleaned_data["ram_gib"] * MIB_PER_GIB,
            "disk_mib": self.cleaned_data["disk_gib"] * MIB_PER_GIB,
        }
