"""Personal API keys of the cabinet's users for the model. The chat page issues them; the model gateway learns them."""
import hashlib
import re
import secrets

from django.conf import settings
from django.db.models import Sum
from django.http import HttpResponse, JsonResponse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

from .model_service import token_ok
from .task_models import ModelKey, TaskCharge, TaskQuota
from .task_scheduler import month_start

PREFIX = "rh-"
DIGEST = re.compile(r"[0-9a-f]{64}")


def digest(key):
    return hashlib.sha256(key.encode()).hexdigest()


def issue(owner):
    """A new personal key for the user, in place of the previous one. The key itself is not kept."""
    key = PREFIX + secrets.token_hex(24)
    ModelKey.objects.update_or_create(owner=owner, defaults={"digest": digest(key), "hint": key[:11]})
    return key


@never_cache
@require_GET
def keys_api(request):
    """host/v1/model/keys/: the personal keys with their users, and who has GPU hours left."""
    if not settings.MODEL_WAKE_DIGEST:
        return HttpResponse(status=404)
    if not token_ok(request):
        return HttpResponse(status=401)
    keys = list(ModelKey.objects.select_related("owner").filter(owner__is_active=True).order_by("owner_id"))
    ids = [key.owner_id for key in keys]
    limits = dict(TaskQuota.objects.filter(owner_id__in=ids).values_list("owner_id", "monthly_gpu_hours"))
    spent = {
        row["owner"]: row["seconds"] for row in TaskCharge.objects.filter(owner_id__in=ids, period=month_start(timezone.now()))
        .values("owner").annotate(seconds=Sum("used_seconds", default=0) + Sum("reserved_seconds", default=0))
    }
    return JsonResponse({"keys": [
        {"digest": key.digest, "user": key.owner_id, "name": key.owner.username,
         "allowed": spent.get(key.owner_id, 0) < limits.get(key.owner_id, 0) * 3600}
        for key in keys
    ]})
