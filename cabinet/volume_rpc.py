"""JSON line control messages, raw bytes for uploads and downloads."""
import asyncio
import json
import re
import subprocess
import sys

from django.conf import settings

from compute.volume_files import Problem

SECRET = settings.BASE_DIR / ".secrets"


def start(volume, action, **params):
    env = None
    if volume.on_compute:
        host = settings.VOLUME_COMPUTE_HOST
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9.-]*", host):
            raise Problem("Узел хранения не настроен.")
        command = [
            "/usr/bin/ssh", "-T", "-F", "/dev/null", "-oBatchMode=yes", "-oIdentitiesOnly=yes",
            "-oConnectTimeout=5", "-oServerAliveInterval=10", "-oServerAliveCountMax=2",
            "-oStrictHostKeyChecking=yes", f"-oUserKnownHostsFile={SECRET}/volumes.known_hosts",
            "-i", str(SECRET / "volumes.key"), "rh-worker@" + host, "volumes",
        ]
    else:
        root = settings.TASK_VOLUME_BULK_ROOT if volume.storage == "bulk" else settings.TASK_VOLUME_RELIABLE_ROOT
        command = [sys.executable, "-I", str(settings.BASE_DIR / "compute/volume_files.py"), "--local"]
        env = {"RH_LOCAL_ROOT": str(root.resolve())}
    request = dict(params, action=action, storage=volume.storage, id=str(volume.pk))
    process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=env)
    try:
        process.stdin.write(json.dumps(request, ensure_ascii=False).encode() + b"\n")
        process.stdin.flush()
    except Exception:
        close(process)
        raise
    return process


def close(process):
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
    process.stdout.close()
    process.stdin.close()


def receive(process):
    line = process.stdout.readline()
    if not line:
        raise Problem("Нет ответа хранилища. Проверь подключение к Compute.")
    message = json.loads(line)
    if "error" in message:
        raise Problem(message["error"])
    return message


def rpc(volume, action, upload=None, progress=None, **params):
    process = start(volume, action, **params)
    try:
        if upload is not None:
            for block in upload.chunks():
                process.stdin.write(block)
        if not progress:
            process.stdin.close()
        while True:
            response = receive(process)
            if "result" in response:
                return response["result"]
            if progress:
                try:
                    progress(response)
                except Exception:
                    # EOF asks the helper to discard its staging directory.
                    process.stdin.close()
                    try:
                        process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        pass
                    raise
                process.stdin.write(b"next\n")
                process.stdin.flush()
    finally:
        close(process)


async def stream(process):
    try:
        while block := await asyncio.to_thread(process.stdout.read, 256 * 1024):
            yield block
    finally:
        await asyncio.to_thread(close, process)
