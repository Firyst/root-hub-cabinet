from datetime import timedelta

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.forms import SetPasswordForm
from django.contrib.auth.mixins import UserPassesTestMixin
from django.db import IntegrityError, transaction
from django.db.models import Count
from django.http import HttpResponseBadRequest
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters
from django.views.generic import View

from accounts.models import Invitation, User

from .compute_runtime import ComputeEngine
from .invitations import accept_invite, find_invite, issue_token
from .management_forms import AccountQuotaForm, InvitationForm, MachineTransferForm
from .models import VirtualMachine, VirtualMachineQuota
from .quotas import quota_is_expired, vm_quota_state
from .task_forms import TaskQuotaForm
from .task_models import TaskQuota
from .task_runtime import RuntimeUnavailable
from .task_scheduler import lock_node
from .views import CabinetView

GPU_POWER_CHOICES = tuple(range(50, 201, 10))
GPU_POWER_DEFAULT = 150


def fetch_gpu_power():
    if not settings.VOLUME_COMPUTE_HOST:
        return None, "Узел Compute не настроен (VOLUME_COMPUTE_HOST)."
    try:
        data = ComputeEngine("compute").request("gpu_power")
    except RuntimeUnavailable as error:
        return None, f"Не удалось получить лимит мощности GPU: {error}"
    return data, None


@method_decorator(never_cache, name="dispatch")
class ManagementView(CabinetView, UserPassesTestMixin):
    def test_func(self):
        return self.request.user.is_active and self.request.user.is_superuser

    def get_context_data(self, **kwargs):
        return super().get_context_data(section="management", **kwargs)

    def render_link(self, account, token):
        url = self.request.build_absolute_uri(reverse("cabinet:invitation-accept"))
        return render(self.request, "cabinet/invitation_link.html", self.get_context_data(
            account=account, invite_url=f"{url}#{token}",
        ))


class ManagementIndexView(ManagementView):
    template_name = "cabinet/management_index.html"

    def get_context_data(self, **kwargs):
        accounts = User.objects.select_related("invitation", "virtual_machine_quota").annotate(
            machine_total=Count("virtual_machines"),
        ).order_by("username")
        gpu_power, gpu_power_error = fetch_gpu_power()
        selected = GPU_POWER_DEFAULT
        if gpu_power:
            card_watts = [c["watts"] for c in gpu_power.get("cards", []) if isinstance(c.get("watts"), int)]
            if card_watts and len(set(card_watts)) == 1 and card_watts[0] in GPU_POWER_CHOICES:
                selected = card_watts[0]
            elif gpu_power.get("configured") in GPU_POWER_CHOICES:
                selected = gpu_power["configured"]
        return super().get_context_data(
            accounts=accounts,
            gpu_power=gpu_power,
            gpu_power_error=gpu_power_error,
            gpu_power_choices=GPU_POWER_CHOICES,
            gpu_power_selected=selected,
            **kwargs,
        )


class GpuPowerView(ManagementView):
    http_method_names = ["post"]

    def post(self, request):
        raw = request.POST.get("watts", "").strip()
        try:
            watts = int(raw)
        except ValueError:
            watts = None
        if watts not in GPU_POWER_CHOICES:
            messages.error(request, "Допустимый лимит мощности GPU — от 50 до 200 Вт с шагом 10 Вт.")
            return redirect("cabinet:management")
        if not settings.VOLUME_COMPUTE_HOST:
            messages.error(request, "Узел Compute не настроен (VOLUME_COMPUTE_HOST).")
            return redirect("cabinet:management")
        try:
            reply = ComputeEngine("compute").request("set_gpu_power", watts=watts)
        except RuntimeUnavailable as error:
            messages.error(request, f"Не удалось применить лимит мощности GPU: {error}")
            return redirect("cabinet:management")
        if reply.get("returncode") != 0:
            detail = (reply.get("stderr") or "").strip()
            messages.error(request, f"Служба мощности GPU вернула ошибку{': ' + detail if detail else '.'}")
        else:
            messages.success(request, f"Лимит мощности GPU установлен: {watts} Вт (применено через root-hub-gpu-power.service).")
        return redirect("cabinet:management")


class InviteCreateView(ManagementView):
    template_name = "cabinet/invitation_create.html"

    def get_context_data(self, **kwargs):
        kwargs.setdefault("form", InvitationForm())
        return super().get_context_data(**kwargs)

    def post(self, request):
        form = InvitationForm(request.POST)
        if form.is_valid():
            data = form.cleaned_data
            try:
                with transaction.atomic():
                    account = User.objects.create_user(username=data["username"], is_active=False)
                    VirtualMachineQuota.objects.create(owner=account, **form.quota())
                    token = issue_token(Invitation(account=account, quota_days=data["quota_days"]), data["expires_days"])
            except IntegrityError:
                if not User.objects.filter(username=data["username"]).exists():
                    raise
                form.add_error("username", "Этот логин уже занят.")
            else:
                return self.render_link(account, token)
        return self.render_to_response(self.get_context_data(form=form))


class ManageAccountView(ManagementView):
    template_name = "cabinet/management_account.html"

    def get(self, request, pk):
        account = get_object_or_404(User, pk=pk)
        return self.render_account(account)

    def post(self, request, pk):
        account = get_object_or_404(User, pk=pk)
        action = request.POST.get("action")
        if action == "transfer":
            form = MachineTransferForm(request.POST, account=account)
            if form.is_valid():
                error = self.transfer(form.cleaned_data["machine"], account)
                if error:
                    form.add_error("machine", error)
                else:
                    messages.success(request, "ВМ передана аккаунту.")
                    return redirect("cabinet:manage-account", pk=account.pk)
            return self.render_account(account, transfer_form=form)
        if action in {"revoke", "reissue"}:
            return self.change_invitation(account.pk, action)
        if action == "task-quota":
            with transaction.atomic():
                lock_node()
                quota = TaskQuota.objects.filter(owner=account).first() or TaskQuota(owner=account)
                form = TaskQuotaForm(request.POST, instance=quota)
                if form.is_valid():
                    form.save()
                    messages.success(request, "Квота GPU-часов сохранена.")
                    return redirect("cabinet:manage-account", pk=account.pk)
            return self.render_account(account, task_quota_form=form)
        if action != "quota":
            return HttpResponseBadRequest("Неизвестное действие.")
        with transaction.atomic():
            account = get_object_or_404(User.objects.select_for_update(), pk=pk)
            quota = getattr(account, "virtual_machine_quota", None)
            if quota is None:
                quota = VirtualMachineQuota(owner=account)
            form = AccountQuotaForm(request.POST, instance=quota)
            if form.is_valid():
                form.save()
                messages.success(request, "Квота сохранена.")
                return redirect("cabinet:manage-account", pk=account.pk)
        return self.render_account(account, quota_form=form)

    def render_account(self, account, **forms):
        machines, pending, summary, quota = vm_quota_state(account)
        return self.render_to_response(self.get_context_data(
            account=account, invite=getattr(account, "invitation", None), machines=machines,
            quota=quota, quota_summary=summary, pending_requests=pending, quota_expired=quota_is_expired(quota),
            quota_form=forms.get("quota_form", AccountQuotaForm(instance=quota)),
            task_quota_form=forms.get("task_quota_form") or TaskQuotaForm(instance=getattr(account, "taskquota", None)),
            transfer_form=forms.get("transfer_form", MachineTransferForm(account=account)),
        ))

    @transaction.atomic
    def change_invitation(self, pk, action):
        account = get_object_or_404(User.objects.select_for_update(), pk=pk)
        invite = get_object_or_404(Invitation.objects.select_for_update(), account=account, accepted_at__isnull=True)
        if account.is_active or account.has_usable_password():
            return HttpResponseBadRequest("Аккаунт уже активирован.")
        if action == "reissue":
            return self.render_link(account, issue_token(invite, 7))
        invite.token_hash = None
        invite.save(update_fields=["token_hash"])
        messages.success(self.request, "Приглашение отозвано.")
        return redirect("cabinet:manage-account", pk=pk)

    @staticmethod
    @transaction.atomic
    def transfer(selected, recipient):
        locked = list(User.objects.filter(pk__in=(selected.owner_id, recipient.pk)).order_by("pk").select_for_update())
        if len(locked) != 2:
            return "Владелец или получатель изменился. Повтори выбор."
        machine = get_object_or_404(VirtualMachine.objects.select_for_update(), pk=selected.pk)
        if machine.owner_id != selected.owner_id:
            return "Владелец ВМ изменился. Повтори выбор."
        if machine.management_blocked or (
            machine.power_requested_at and timezone.now() - machine.power_requested_at < timedelta(seconds=10)
        ):
            return "Дождись завершения текущей операции с ВМ."
        machine.owner_id = recipient.pk
        machine.save(update_fields=["owner"])
        return None


@method_decorator(never_cache, name="dispatch")
@method_decorator(sensitive_post_parameters("token", "new_password1", "new_password2"), name="dispatch")
class AcceptInvitationView(View):
    template_name = "cabinet/invitation_accept.html"

    def get(self, request):
        return self.page(request)

    def post(self, request):
        token = request.POST.get("token", "")
        invite = find_invite(token)
        if not invite:
            return self.page(request, invalid=True)
        if request.POST.get("activate") != "1":
            return self.page(request, account=invite.account, token=token, form=SetPasswordForm(invite.account))
        accepted, form = accept_invite(invite, token, request.POST)
        if accepted:
            messages.success(request, "Аккаунт активирован. Теперь можно войти.")
            return redirect("cabinet:login")
        if form:
            return self.page(request, account=invite.account, token=token, form=form)
        return self.page(request, invalid=True)

    def page(self, request, **context):
        response = render(request, self.template_name, context)
        response["Referrer-Policy"] = "same-origin"
        return response
