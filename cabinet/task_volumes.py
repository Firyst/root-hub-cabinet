import os
import shutil
import stat
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q

from .task_models import TaskJob, TaskJobVolume, TaskVolume

UNFINISHED = (TaskJob.State.QUEUED, TaskJob.State.RUNNING, TaskJob.State.STOPPING)
DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


@dataclass
class VolumeUsage:
    size: int = 0
    unavailable: int = 0

    def add(self, size):
        if size is None:
            self.unavailable += 1
        else:
            self.size += size


def visible_volumes(user):
    return TaskVolume.objects.filter(Q(owner=user) | Q(access=TaskVolume.Access.SHARED))


def volume_path(volume):
    roots = {
        TaskVolume.Storage.RELIABLE: Path(settings.TASK_VOLUME_RELIABLE_ROOT).resolve(),
        TaskVolume.Storage.BULK: Path(settings.TASK_VOLUME_BULK_ROOT).resolve(),
    }
    reliable, bulk = roots.values()
    if reliable == bulk or reliable in bulk.parents or bulk in reliable.parents:
        raise OSError("Volume storage roots overlap")
    return roots[volume.storage] / str(volume.pk)


def create_volume(owner, fields):
    volume = TaskVolume(owner=owner, **fields)
    path = volume_path(volume)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.mkdir(mode=0o700)
    try:
        volume.save(force_insert=True)
    except Exception:
        path.rmdir()
        raise
    return volume


def used_by_jobs(volume):
    return volume.job_links.filter(job__state__in=UNFINISHED)


@transaction.atomic
def change_access(volume, access):
    volume = TaskVolume.objects.select_for_update().get(pk=volume.pk)
    if volume.access == access:
        return
    if access == TaskVolume.Access.PRIVATE and used_by_jobs(volume).exclude(job__owner_id=volume.owner_id).exists():
        raise ValidationError("Том выбран в незавершённых задачах других пользователей.")
    volume.access = access
    volume.save(update_fields=("access",))


@transaction.atomic
def clear_volume(volume):
    volume = TaskVolume.objects.select_for_update().get(pk=volume.pk)
    if used_by_jobs(volume).exists():
        raise ValidationError("Том выбран в задаче, которая выполняется или стоит в очереди.")
    fd = os.open(volume_path(volume), DIRECTORY_FLAGS)
    try:
        with os.scandir(fd) as entries:
            for entry in entries:
                if entry.is_dir(follow_symlinks=False):
                    shutil.rmtree(entry.name, dir_fd=fd)
                else:
                    os.unlink(entry.name, dir_fd=fd)
    finally:
        os.close(fd)


@transaction.atomic
def save_job_with_volumes(job, volume_ids):
    # The same row lock serializes attaching a volume with clearing it or making it private.
    volumes = list(visible_volumes(job.owner).filter(pk__in=volume_ids).order_by("pk").select_for_update())
    if len(volumes) != len(volume_ids):
        raise ValidationError("Часть выбранных томов больше недоступна.")
    job.save()
    TaskJobVolume.objects.bulk_create([
        TaskJobVolume(job=job, volume=volume, read_only=job.owner_id != volume.owner_id)
        for volume in volumes
    ])


def propagate(error):
    raise error


def volume_size(volume):
    try:
        fd = os.open(volume_path(volume), DIRECTORY_FLAGS)
        try:
            seen = set()
            size = 0
            for _, _, files, directory in os.fwalk(".", dir_fd=fd, onerror=propagate):
                for name in files:
                    try:
                        info = os.stat(name, dir_fd=directory, follow_symlinks=False)
                    except FileNotFoundError:
                        continue
                    if stat.S_ISREG(info.st_mode):
                        inode = (info.st_dev, info.st_ino)
                        if info.st_nlink > 1:
                            if inode in seen:
                                continue
                            seen.add(inode)
                        size += info.st_size
            return size
        finally:
            os.close(fd)
    except (OSError, RuntimeError):
        return None


def usage_by_owner(volumes):
    totals = defaultdict(VolumeUsage)
    for volume in volumes:
        totals[volume.owner_id].add(volume_size(volume))
    return totals
