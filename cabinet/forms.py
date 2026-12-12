import base64
import binascii
import uuid

from django import forms
from django.utils.formats import localize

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
        label="Операционная система",
        choices=((VirtualMachineRequest.OperatingSystem.UBUNTU_2604, "Ubuntu 26.04"),),
    )
    name = forms.RegexField(
        label="Название", regex=r"\A[A-Za-z](?:[A-Za-z0-9-]{0,14}[A-Za-z0-9])?\Z", max_length=16,
        widget=forms.TextInput(attrs={"placeholder": "sandbox", "spellcheck": "false"}),
        error_messages={"invalid": "Начните с латинской буквы. Допустимы латиница, цифры и дефисы внутри названия."},
    )

    ssh_public_key = forms.CharField(
        label="Публичный SSH-ключ", max_length=4096, required=False,
        widget=forms.TextInput(attrs={"placeholder": "ssh-ed25519 AAAA…", "spellcheck": "false"}),
    )

    def clean_ssh_public_key(self):
        key = self.cleaned_data["ssh_public_key"]
        if not key:
            return ""
        parts = key.split(maxsplit=2)
        valid_types = {"ssh-ed25519", "ssh-rsa", "ecdsa-sha2-nistp256", "ecdsa-sha2-nistp384", "ecdsa-sha2-nistp521"}
        if len(parts) >= 2 and parts[0] in valid_types and len(key.splitlines()) == 1:
            try:
                data = base64.b64decode(parts[1], validate=True)
            except (binascii.Error, ValueError):
                pass
            else:
                kind = parts[0].encode()
                prefix = len(kind).to_bytes(4, "big") + kind
                if data.startswith(prefix) and len(data) >= len(prefix) + 8:
                    return f"{parts[0]} {parts[1]}"
        raise forms.ValidationError("Вставь одну строку из публичного файла .pub в формате OpenSSH.")

    def clean_name(self):
        return self.cleaned_data["name"].lower()

    def resource_fields(self, quota_summary):
        quota = {resource["field"]: resource for resource in quota_summary}
        fields = []
        for name, resource_name, unit in (
            ("vcpus", "vcpus", 1),
            ("ram_gib", "ram_mib", MIB_PER_GIB),
            ("disk_gib", "disk_mib", MIB_PER_GIB),
        ):
            bound_field = self[name]
            field = bound_field.field
            resource = quota[resource_name]
            limit = resource["limit"]
            if limit is None:
                bound_field.help_text = "Без лимита"
            elif resource["incomplete"]:
                bound_field.help_text = "Данные неполные"
            else:
                available = max(0, limit - resource["used"]) // unit
                bound_field.help_text = f"Осталось {localize(available)}"
                field.widget.attrs["max"] = min(available, field.max_value)
            fields.append(bound_field)
        return fields

    def requested_resources(self):
        return {
            "machine_count": 1,
            "vcpus": self.cleaned_data["vcpus"],
            "ram_mib": self.cleaned_data["ram_gib"] * MIB_PER_GIB,
            "disk_mib": self.cleaned_data["disk_gib"] * MIB_PER_GIB,
        }


class VirtualMachineChangeForm(forms.Form):
    vcpus = forms.IntegerField(label="vCPU", min_value=1, max_value=MAX_INTEGER)
    ram_mib = forms.IntegerField(label="ОЗУ, МиБ", min_value=1, max_value=MAX_INTEGER)
    disk_mib = forms.IntegerField(label="Диск, МиБ", min_value=1, max_value=MAX_INTEGER)
