import base64
import json
import re
import subprocess

from django.conf import settings
from django.utils import timezone

from .task_runtime import ContainerEngine, InvalidContainer, RuntimeUnavailable
from .volume_rpc import SECRET


class ComputeEngine(ContainerEngine):
    def request(self, action, **params):
        host = settings.VOLUME_COMPUTE_HOST
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9.-]*", host):
            raise RuntimeUnavailable("Укажите VOLUME_COMPUTE_HOST.")
        command = ["/usr/bin/ssh", "-T", "-F", "/dev/null", "-oBatchMode=yes", "-oIdentitiesOnly=yes",
                   "-oConnectTimeout=5", "-oStrictHostKeyChecking=yes",
                   f"-oUserKnownHostsFile={SECRET}/volumes.known_hosts", "-i", str(SECRET / "runtime.key"),
                   "rh-worker@" + host, "runtime"]
        try:
            reply = subprocess.run(command, input=json.dumps(dict(action=action, **params), ensure_ascii=False)+"\n",
                                   capture_output=True, timeout=22, text=True)
            if reply.returncode:
                raise RuntimeUnavailable(reply.stderr[-500:] or "Compute недоступен.")
            return json.loads(reply.stdout)
        except (ValueError, OSError, subprocess.TimeoutExpired) as error:
            raise RuntimeUnavailable(str(error)) from error

    def run(self, *args):
        if args[0] == "image":
            result = self.request("image", image=args[-1])
        elif args[0] == "info":
            result = self.request("info")
        else:
            action = args[2].split("=")[1] if args[1] == "kill" else args[1]
            result = self.request(action, id=args[-1].removeprefix("root-hub-task-"))
        return subprocess.CompletedProcess(args, **result)

    def create(self, attempt):
        job = attempt.job
        if any("\0" in arg for arg in job.argv):
            raise InvalidContainer("Недопустимый символ в команде.")
        snapshot = None
        if job.ssh_login:
            env = job.environment
            if env.owner_id is not None and (env.owner_id != job.owner_id or env.source_type != "snapshot"):
                raise InvalidContainer("Окружение песочницы недоступно.")
            if env.source_type == "snapshot":
                if env.image_id != job.image_id:
                    raise InvalidContainer("Окружение песочницы недоступно.")
                snapshot = str(env.pk)
        home = None
        mounts = []
        for link in job.volume_links.select_related("volume"):
            volume = link.volume
            if not volume.on_compute or (volume.owner_id != job.owner_id and volume.access != "shared"):
                raise InvalidContainer("Том недоступен на Compute.")
            if link.is_home:
                if not job.ssh_login or volume.owner_id != job.owner_id or volume.access != "private" or link.read_only:
                    raise InvalidContainer("Домашний том недоступен.")
                home = str(volume.pk)
            mounts.append((volume.storage, str(volume.pk), link.read_only or volume.owner_id != job.owner_id))
        if len(mounts) > 128:
            raise InvalidContainer("Слишком много томов.")
        script = None
        if job.assets:
            script = dict(job.assets[0], data=base64.b64encode(job.script.content).decode())
        ports = list(job.connections.filter(released=False).values_list("host_port", "target"))
        result = self.request("create", job_id=str(job.pk), attempt=job.attempts.count(),
                              ports=ports, home=home, snapshot=snapshot, id=str(attempt.pk), image=job.image_id, argv=job.argv,
                              sandbox=[job.ssh_login, job.ssh_key] if job.ssh_login else None,
                              script=script, cards=attempt.gpu_ids, cpu=job.vcpus, ram=job.ram_mib, mounts=mounts,
                              seconds=max(1, int((attempt.deadline-timezone.now()).total_seconds())))
        if result["returncode"]:
            existing = self.inspect(attempt)
            if existing:
                return existing["Id"]
            raise InvalidContainer(result["stderr"][-1500:])
        return result["stdout"].strip()
