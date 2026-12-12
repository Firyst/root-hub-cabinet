from django import forms

from accounts.models import User

from .forms import MAX_INTEGER, MIB_PER_GIB
from .models import VirtualMachine, VirtualMachineQuota
from .provisioning import GUEST_LOGIN


class InvitationForm(forms.Form):
    username = forms.RegexField(
        label="Логин", regex=rf"\A{GUEST_LOGIN.pattern}", max_length=32,
        error_messages={"invalid": "Используй строчные латинские буквы, цифры, дефис и подчёркивание. Начни с буквы или подчёркивания."},
    )
    expires_days = forms.IntegerField(label="Срок ссылки, дней", min_value=1, max_value=365, initial=7)
    quota_days = forms.IntegerField(label="Квота после активации, дней", min_value=1, max_value=3650, initial=30)
    machine_count = forms.IntegerField(label="Количество ВМ", min_value=0, max_value=99)
    vcpus = forms.IntegerField(label="vCPU", min_value=0, max_value=MAX_INTEGER)
    ram_gib = forms.IntegerField(label="ОЗУ, ГиБ", min_value=0, max_value=MAX_INTEGER // MIB_PER_GIB)
    disk_gib = forms.IntegerField(label="Диск, ГиБ", min_value=0, max_value=MAX_INTEGER // MIB_PER_GIB)

    def clean_username(self):
        username = self.cleaned_data["username"]
        if username == "root":
            raise forms.ValidationError("Для аккаунта нужен другой логин.")
        if User.objects.filter(username=username).exists():
            raise forms.ValidationError("Этот логин уже занят.")
        return username

    def quota(self):
        data = self.cleaned_data
        return {
            "machine_count": data["machine_count"], "vcpus": data["vcpus"],
            "ram_mib": data["ram_gib"] * MIB_PER_GIB, "disk_mib": data["disk_gib"] * MIB_PER_GIB,
        }


class AccountQuotaForm(forms.ModelForm):
    class Meta:
        model = VirtualMachineQuota
        fields = ("machine_count", "vcpus", "ram_mib", "disk_mib", "active_until")
        widgets = {"active_until": forms.DateTimeInput(format="%Y-%m-%dT%H:%M", attrs={"type": "datetime-local"})}


class TransferMachineChoice(forms.ModelChoiceField):
    def label_from_instance(self, machine):
        return f"{machine.name} · ID {machine.vmid} · {machine.owner.username}"


class MachineTransferForm(forms.Form):
    machine = TransferMachineChoice(
        label="ВМ", queryset=VirtualMachine.objects.none(), empty_label="Выбери ВМ",
    )

    def __init__(self, *args, account, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["machine"].queryset = VirtualMachine.objects.exclude(owner=account).select_related("owner")
