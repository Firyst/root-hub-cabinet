"""Hourly GPU occupancy for the tasks dashboard.

The panel is derived from task attempts rather than from telemetry samples. An attempt
occupies its GPUs for its whole lifetime, including model loading and idle time. Usage
reports are used only for the per-user request breakdown of model tasks.
"""
from collections import defaultdict
from datetime import datetime, time, timedelta, timezone as datetime_timezone

from django.contrib.auth import get_user_model
from django.db.models import Q
from django.utils import timezone

from .task_models import TaskAttempt, TaskJob

DAYS = 5
HOURS = 24
SECONDS_PER_HOUR = 3600
KIND_COLORS = {
    "model": "#79e5da",  # the cabinet's aqua
    "sandbox": "#ffab58",
    "task": "#8fca7a",
}
KIND_LABELS = {
    "model": "Модель",
    "sandbox": "Песочница",
    "task": "Обычная задача",
}


def _kind(job):
    if job.billing == TaskJob.Billing.USAGE:
        return "model"
    if job.ssh_login:
        return "sandbox"
    return "task"


def _merged_seconds(intervals):
    """Union of aware datetime intervals, so overlapping attempts do not inflate coverage."""
    if not intervals:
        return 0.0
    intervals = sorted(intervals)
    total = 0.0
    start, end = intervals[0]
    for next_start, next_end in intervals[1:]:
        if next_start <= end:
            end = max(end, next_end)
        else:
            total += (end - start).total_seconds()
            start, end = next_start, next_end
    return total + (end - start).total_seconds()


def _rgba(color, alpha):
    red, green, blue = (int(color[index:index + 2], 16) for index in (1, 3, 5))
    return f"rgba({red}, {green}, {blue}, {alpha:.3f})"


def _background(kind_seconds, coverage):
    """A muted single colour or a conic gradient for several task types."""
    alpha = max(0.2, coverage)  # keep even a very short occupation visible
    total = sum(kind_seconds.values())
    if not total:
        return ""
    if len(kind_seconds) == 1:
        kind = next(iter(kind_seconds))
        return _rgba(KIND_COLORS[kind], alpha)
    parts = []
    angle = 0.0
    for kind in ("model", "sandbox", "task"):
        seconds = kind_seconds.get(kind, 0.0)
        if not seconds:
            continue
        end_angle = angle + 360 * seconds / total
        parts.append(f"{_rgba(KIND_COLORS[kind], alpha)} {angle:.2f}deg {end_angle:.2f}deg")
        angle = end_angle
    return f"conic-gradient({', '.join(parts)})"


def _hour_start(day, hour):
    return timezone.make_aware(
        datetime.combine(day, time(hour)), timezone.get_current_timezone(),
    )


def _report_shares(report):
    """Old gateways without a user split are treated as server-key requests."""
    shares = report.users or []
    if not shares and (report.requests or report.busy_seconds):
        return [{"user": None, "requests": report.requests, "busy_seconds": report.busy_seconds}]
    return shares


def load_panel(now=None):
    """Return five rows of 24 hourly cells, ordered today first."""
    now = now or timezone.now()
    if timezone.is_naive(now):
        now = timezone.make_aware(now, timezone.get_current_timezone())
    now_utc = now.astimezone(datetime_timezone.utc)
    local_now = timezone.localtime(now_utc)
    today = local_now.date()

    rows = []
    for row in range(DAYS):
        day = today - timedelta(days=row)
        cells = []
        for hour in range(HOURS):
            start = _hour_start(day, hour)
            end = _hour_start(day + timedelta(days=1), 0) if hour == HOURS - 1 else _hour_start(day, hour + 1)
            start_utc = start.astimezone(datetime_timezone.utc)
            end_utc = end.astimezone(datetime_timezone.utc)
            # At exactly 12:00 the first twelve cells are visible. The current
            # hour appears as soon as it has started and is shown with partial coverage.
            visible = start_utc < now_utc
            cells.append({
                "index": row * HOURS + hour,
                "start": start,
                "end": end,
                "start_utc": start_utc,
                "end_utc": end_utc,
                "visible": visible,
                "intervals": defaultdict(list),
                "all_intervals": [],
                "jobs": {},
                "tasks": [],
                "background": "",
                "coverage": 0.0,
            })
        rows.append(cells)

    range_start = rows[-1][0]["start_utc"]
    attempts = TaskAttempt.objects.filter(started_at__lt=now_utc).filter(
        Q(finished_at__isnull=True) | Q(finished_at__gt=range_start),
    ).select_related("job__owner").prefetch_related("usage_reports")

    for attempt in attempts:
        # CPU-only attempts do not occupy a video card and are not part of this panel.
        if not attempt.gpu_ids:
            continue
        job = attempt.job
        kind = _kind(job)
        attempt_end = attempt.finished_at or now_utc
        report_buckets = defaultdict(list)
        if kind == "model":
            for report in attempt.usage_reports.all():
                local_report = timezone.localtime(report.created_at)
                row = (today - local_report.date()).days
                if 0 <= row < DAYS and rows[row][local_report.hour]["visible"]:
                    report_buckets[(row, local_report.hour)].append(report)

        for row in range(DAYS):
            for hour in range(HOURS):
                cell = rows[row][hour]
                if not cell["visible"]:
                    continue
                start = max(attempt.started_at, cell["start_utc"])
                end = min(attempt_end, cell["end_utc"], now_utc)
                if end <= start:
                    continue
                cell["all_intervals"].append((start, end))
                cell["intervals"][kind].append((start, end))
                entry = cell["jobs"].get(job.pk)
                if entry is None:
                    entry = {
                        "id": job.pk,
                        "name": job.name,
                        "owner": job.owner.get_username(),
                        "kind": kind,
                        "kind_label": KIND_LABELS[kind],
                        "model_users": defaultdict(lambda: {"requests": 0, "busy_seconds": 0}),
                    }
                    cell["jobs"][job.pk] = entry
                if kind == "model":
                    for report in report_buckets.get((row, hour), ()):
                        for share in _report_shares(report):
                            if not isinstance(share, dict):
                                continue
                            user_id = share.get("user")
                            stats = entry["model_users"][user_id]
                            stats["requests"] += share.get("requests") or 0
                            stats["busy_seconds"] += share.get("busy_seconds") or 0

    user_ids = {
        user_id
        for row in rows for cell in row for entry in cell["jobs"].values()
        for user_id in entry["model_users"] if user_id is not None
    }
    users = get_user_model().objects.in_bulk(user_ids) if user_ids else {}

    for row in rows:
        for cell in row:
            all_seconds = _merged_seconds(cell["all_intervals"])
            cell["coverage"] = min(1.0, all_seconds / SECONDS_PER_HOUR)
            kind_seconds = {}
            for kind, intervals in cell["intervals"].items():
                seconds = _merged_seconds(intervals)
                if seconds:
                    kind_seconds[kind] = seconds
            cell["background"] = _background(kind_seconds, cell["coverage"]) if all_seconds else ""
            for entry in sorted(cell["jobs"].values(), key=lambda item: (item["owner"], item["name"], item["id"])):
                model_users = []
                for user_id, stats in entry["model_users"].items():
                    if user_id is None:
                        name = f"{entry['owner']} · ключ сервера"
                    elif user_id in users:
                        name = users[user_id].get_username()
                    else:
                        name = f"Пользователь #{user_id}"
                    model_users.append({
                        "name": name,
                        "requests": stats["requests"],
                        "busy_seconds": stats["busy_seconds"],
                    })
                entry["model_users"] = sorted(model_users, key=lambda item: item["name"])
                cell["tasks"].append(entry)
    return rows
