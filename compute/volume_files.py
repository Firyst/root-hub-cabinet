"""Single-request storage helper. Installed as an SSH forced command on Linux."""
import contextlib
import fcntl
import http.client
import ipaddress
import json
import os
from pathlib import Path
import re
import shutil
import socket
import stat
import sys
import tempfile
import time
from urllib.parse import quote, urljoin, urlsplit
from uuid import UUID

ROOTS = {"reliable": Path("/srv/root-hub/reliable"), "bulk": Path("/srv/root-hub/bulk/volumes")}
DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
CHUNK = 512 * 1024


class Problem(Exception):
    pass


def check(condition, error="Некорректный запрос."):
    if not condition:
        raise Problem(error)


def component(name):
    check(isinstance(name, str) and name.isprintable() and 0 < len(name.encode()) <= 255
          and name not in (".", "..") and "/" not in name and "\\" not in name, "Недопустимое имя.")
    return name


def parts(path):
    check(isinstance(path, str) and len(path) <= 4096)
    return [component(name) for name in path.split("/")] if path else []


def uuid(value):
    check(str(UUID(value)) == value)
    return value


@contextlib.contextmanager
def directory(root, path):
    fd = os.open(root, DIR)
    try:
        for name in parts(path):
            child = os.open(name, DIR, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def remove(fd, name):
    if stat.S_ISDIR(os.stat(name, dir_fd=fd, follow_symlinks=False).st_mode):
        shutil.rmtree(name, dir_fd=fd)
    else:
        os.unlink(name, dir_fd=fd)


def size(fd):
    def fail(exc):
        raise exc
    total, seen = 0, set()
    for _, _, files, current in os.fwalk(".", dir_fd=fd, onerror=fail):
        for name in files:
            info = os.stat(name, dir_fd=current, follow_symlinks=False)
            if stat.S_ISREG(info.st_mode):
                if info.st_nlink > 1:
                    key = info.st_dev, info.st_ino
                    if key in seen:
                        continue
                    seen.add(key)
                total += info.st_size
    return total


def listing(fd):
    items = []
    with os.scandir(fd) as entries:
        for entry in entries:
            check(len(items) < 10000, "В папке более 10 000 файлов.")
            info = entry.stat(follow_symlinks=False)
            if not entry.name.isprintable() or "\\" in entry.name:
                continue
            if stat.S_ISDIR(info.st_mode):
                kind = "dir"
            elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                kind = "file"
            else:
                kind = "blocked"
            items.append({"name": entry.name, "kind": kind, "size": info.st_size})
    return sorted(items, key=lambda item: (item["kind"] != "dir", item["name"].casefold()))


def resolved_addresses(host):
    # rh-worker cannot send packets to the DNS stub on loopback. Ask
    # systemd-resolved over its local Varlink socket instead.
    request = {"method": "io.systemd.Resolve.ResolveHostname", "parameters": {"name": host, "family": 0}}
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(8)
        client.connect("/run/systemd/resolve/io.systemd.Resolve")
        client.sendall(json.dumps(request).encode() + b"\0")
        reply = bytearray()
        while b"\0" not in reply:
            chunk = client.recv(8192)
            if not chunk or len(reply) + len(chunk) > 65536:
                raise ValueError("Incomplete DNS response")
            reply.extend(chunk)
    records = json.loads(reply.split(b"\0", 1)[0])["parameters"]["addresses"]
    return [socket.inet_ntop(item["family"], bytes(item["address"])) for item in records]


def public_address(host):
    try:
        addresses = [addr[0] for *_, addr in socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)]
    except socket.gaierror as error:
        try:
            addresses = resolved_addresses(host) if error.errno == socket.EAI_AGAIN else []
        except (OSError, KeyError, TypeError, ValueError):
            addresses = []
    check(addresses, "Не удалось определить IP-адрес источника. Проверь DNS на узле хранения.")
    for address in addresses:
        ip = ipaddress.ip_address(address)
        check(ip.is_global and not ip.is_multicast and not ip.is_reserved and not ip.is_loopback
              and not getattr(ip, "ipv4_mapped", None) and not getattr(ip, "teredo", None)
              and not getattr(ip, "sixtofour", None) and "%" not in address, "Доступны только публичные адреса.")
    return next((address for address in addresses if ":" not in address), addresses[0])


class PublicHTTPS(http.client.HTTPSConnection):
    def connect(self):
        # Connect to the exact checked IP, retaining the hostname for TLS.
        address = public_address(self.host)
        raw = socket.create_connection((address, 443), timeout=self.timeout)
        try:
            self.sock = self._context.wrap_socket(raw, server_hostname=self.host)
        except Exception:
            raw.close()
            raise


@contextlib.contextmanager
def fetch(url):
    for _ in range(8):
        parsed = urlsplit(url)
        check(parsed.scheme == "https" and parsed.hostname and parsed.username is None
              and parsed.port in (None, 443) and "\\" not in url and "%" not in parsed.hostname,
              "Нужен публичный HTTPS-адрес без логина.")
        target = parsed.path or "/"
        if parsed.query:
            target += "?" + parsed.query
        with contextlib.closing(PublicHTTPS(parsed.hostname, timeout=30)) as client:
            client.request("GET", target, headers={"User-Agent": "RootHub/1", "Accept-Encoding": "identity"})
            with client.getresponse() as response:
                if response.status in (301, 302, 303, 307, 308):
                    check(response.getheader("Location"))
                    url = urljoin(url, response.getheader("Location"))
                    continue
                check(response.status == 200, f"Источник вернул HTTP {response.status}.")
                yield response
                return
    raise Problem("Слишком много перенаправлений.")


def model_files(repo):
    check(re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9._-]*(?:/[A-Za-z0-9_-][A-Za-z0-9._-]*)?", repo),
          "Укажи модель в формате автор/модель.")
    with fetch("https://huggingface.co/api/models/" + repo) as response:
        metadata = json.loads(response.read(8 * 1024 * 1024))
    sha = metadata["sha"]
    check(re.fullmatch("[0-9a-f]{40}", sha))
    files = []
    for file in metadata["siblings"]:
        name = file["rfilename"]
        check(parts(name) and len(files) < 10000)
        files.append((name, f"https://huggingface.co/{repo}/resolve/{sha}/{quote(name)}"))
    check(files, "В репозитории нет файлов.")
    return files


def store(source, dest, expected, reserve, progress):
    copied = 0
    with dest.open("xb") as target:
        while block := source.read(CHUNK):
            check(shutil.disk_usage(dest.parent).free >= reserve + len(block), "На диске недостаточно места.")
            target.write(block)
            copied += len(block)
            progress(len(block))
    check(expected is None or copied == int(expected), "Загрузка прервалась.")


def emit(data):
    print(json.dumps(data, ensure_ascii=False), flush=True)


def notify(data):
    emit(data)
    check(sys.stdin.buffer.readline(16) == b"next\n", "Загрузка отменена.")


def transfer(fd, root, request, reserve):
    name = component(request["name"])
    action = request["action"]
    try:
        os.stat(name, dir_fd=fd, follow_symlinks=False)
    except FileNotFoundError:
        pass
    else:
        raise Problem("Такое имя уже занято.")
    total = last = 0

    def progress(count):
        nonlocal total, last
        total += count
        if action != "upload" and time.monotonic() - last >= 1:
            notify({"bytes": total, "file": index, "count": len(files)})
            last = time.monotonic()

    # Stage outside the mounted volume. A partial download is never published.
    with tempfile.TemporaryDirectory(dir=root, prefix=".import-") as tmp:
        dest = Path(tmp) / "result"
        if action == "upload":
            store(sys.stdin.buffer, dest, request["length"], reserve, progress)
        else:
            model = action == "model"
            files = model_files(request["source"]) if model else [("", request["source"])]
            for index, (relative, url) in enumerate(files, 1):
                target = dest / relative if model else dest
                target.parent.mkdir(parents=True, exist_ok=True)
                with fetch(url) as response:
                    store(response, target, response.getheader("Content-Length"), reserve, progress)
            notify({"bytes": total, "file": len(files), "count": len(files), "complete": True})
        os.rename(dest, name, dst_dir_fd=fd)
    return {"bytes": total}


def execute(req, roots=ROOTS):
    if req["action"] == "ping":
        check(os.path.ismount(roots["bulk"].parent) and
              all(root.is_dir() and os.access(root, os.W_OK) for root in roots.values()),
              "Проверь подключение дисков и права rh-worker.")
        return "ready"
    if req["action"] == "sizes":
        result = {}
        for storage, uid in req["items"]:
            try:
                result[uid] = execute({"action": "size", "storage": storage, "id": uid}, roots)
            except (OSError, Problem, RuntimeError):
                result[uid] = None
        return result
    storage, uid, action = req["storage"], uuid(req["id"]), req["action"]
    root = roots[storage]
    if roots is ROOTS and storage == "bulk":
        check(os.path.ismount(root.parent), "Дополнительный диск не подключён.")
    check(root.resolve() == root and root.is_dir(), "Хранилище недоступно.")
    path = root / uid
    if action == "create":
        path.mkdir(mode=0o700)
        return {}
    with directory(path, "") as base:
        if action not in ("list", "size", "download"):
            try:
                fcntl.flock(base, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise Problem("Том занят другой операцией.")
        if action == "size":
            return size(base)
        if action == "clear":
            for name in os.listdir(base):
                remove(base, name)
            return {}
        if action == "drop":
            path.rmdir()
            return {}
        with directory(path, req.get("path", "")) as fd:
            if action == "list":
                return listing(fd)
            name = component(req["name"])
            if action == "mkdir":
                os.mkdir(name, mode=0o700, dir_fd=fd)
            elif action == "remove":
                remove(fd, name)
            elif action == "download":
                with os.fdopen(os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd), "rb") as file:
                    info = os.fstat(file.fileno())
                    check(stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
                    emit({"length": info.st_size})
                    shutil.copyfileobj(file, sys.stdout.buffer, CHUNK)
                    return None
            elif action in ("upload", "url", "model"):
                reserve_gib = 16 if storage == "reliable" else 2
                return transfer(fd, root, req, reserve_gib * 2**30 if roots is ROOTS else 256 * 2**20)
            else:
                raise Problem("Неизвестная команда.")
            return {}


if __name__ == "__main__":
    os.umask(0o077)
    try:
        req = json.loads(sys.stdin.buffer.readline(32768))
        if sys.argv[1:] == ["--local"]:
            result = execute(req, {req["storage"]: Path(os.environ["RH_LOCAL_ROOT"])})
        else:
            result = execute(req)
        if result is not None:
            emit({"result": result})
    except Problem as error:
        emit({"error": str(error)})
    except (OSError, TypeError, ValueError, KeyError, RuntimeError, http.client.HTTPException):
        emit({"error": "Не удалось выполнить операцию. Проверь путь, источник и свободное место."})
