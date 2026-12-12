import re
import secrets
from datetime import timedelta
from hashlib import sha256

from django.contrib.auth.forms import SetPasswordForm
from django.db import transaction
from django.utils import timezone

from accounts.models import Invitation, User

from .models import VirtualMachineQuota

TOKEN_FORMAT = re.compile(r"[A-Za-z0-9_-]{43}\Z")


def token_digest(token):
    return sha256(token.encode()).hexdigest()


def issue_token(invite, days):
    token = secrets.token_urlsafe(32)
    invite.token_hash = token_digest(token)
    invite.expires_at = timezone.now() + timedelta(days=days)
    invite.save()
    return token


def find_invite(token):
    if not TOKEN_FORMAT.fullmatch(token):
        return None
    invite = Invitation.objects.select_related("account").filter(token_hash=token_digest(token)).first()
    if invite and invite.can_accept() and not invite.account.is_active and not invite.account.has_usable_password():
        return invite
    return None


@transaction.atomic
def accept_invite(invite, token, data):
    account = User.objects.select_for_update().filter(pk=invite.account_id).first()
    if account is None:
        return False, None
    locked = Invitation.objects.select_for_update().filter(pk=invite.pk, token_hash=token_digest(token)).first()
    if not locked or not locked.can_accept() or account.is_active or account.has_usable_password():
        return False, None

    form = SetPasswordForm(account, data)
    if not form.is_valid():
        return False, form

    account = form.save(commit=False)
    account.is_active = True
    account.save(update_fields=["password", "is_active"])
    locked.accepted_at = timezone.now()
    locked.token_hash = None
    locked.save(update_fields=["accepted_at", "token_hash"])
    VirtualMachineQuota.objects.filter(owner=account, active_until__isnull=True).update(
        active_until=locked.accepted_at + timedelta(days=locked.quota_days),
    )
    return True, form
