"""Optional transport for running the mock worker without database access."""

import json
from uuid import UUID

from django.conf import settings
from django.http import JsonResponse
from django.utils.crypto import constant_time_compare
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from .task_mock import MockConfig, release, tick

CONFIG_LIMITS = {
    "gpu_count": (int, 0, 2),
    "cpus": (int, 1, 512),
    "ram_mib": (int, 128, 1_048_576),
    "load": (float, 0, 512),
    "cpu_threshold": (float, 0.01, 4),
    "checkpoint_delay": (int, 0, 60),
    "fail_jobs": (bool, False, True),
    "fail_builds": (bool, False, True),
}


def parse_config(data):
    if not isinstance(data, dict) or data.keys() - CONFIG_LIMITS.keys():
        raise ValueError("Invalid mock configuration")
    for key, value in data.items():
        kind, minimum, maximum = CONFIG_LIMITS[key]
        allowed_types = (float, int) if kind is float else (kind,)
        if type(value) not in allowed_types or not minimum <= value <= maximum:
            raise ValueError("Invalid mock configuration")
    return MockConfig(**data)


@csrf_exempt
@require_POST
def mock_worker_poll(request):
    token = settings.TASKS_WORKER_TOKEN
    if not token:
        return JsonResponse({"error": "endpoint_disabled"}, status=404)
    if not constant_time_compare(request.headers.get("Authorization", ""), f"Bearer {token}"):
        return JsonResponse({"error": "unauthorized"}, status=401)
    try:
        if request.content_type != "application/json" or len(request.body) > 4096:
            raise ValueError("Invalid payload")
        data = json.loads(request.body)
        worker_id = UUID(data["worker"])
        action = data["action"]
        if action not in ("tick", "release"):
            raise ValueError("Invalid action")
        config = parse_config(data.get("configuration", {}))
    except (AttributeError, KeyError, TypeError, ValueError, RecursionError):
        return JsonResponse({"error": "invalid_payload"}, status=400)
    if action == "release":
        release(worker_id)
        return JsonResponse({"ok": True})

    return JsonResponse({"accepted": tick(worker_id, config)})
