"""Single-shot reconciler for a Proxmox host. Only a fixed template reaches NGINX."""
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import tempfile
import time

if __package__:
    from .policy import validate, valid_name
else:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from policy import validate, valid_name

BASE = Path("/run/root-hub-routes")
CONF = BASE / "routes.conf"
SOCKET = BASE / "generation.sock"
CACHE = Path("/var/lib/root-hub-routes/verified.json")
RESERVED_FILE = Path("/etc/root-hub/reserved")
CLIENT = "/opt/root-hub/routes/client.py"
NGINX = "/usr/sbin/nginx"
RELOAD = ["/usr/bin/systemctl", "reload", "nginx.service"]


def exchange(data=b""):
    return subprocess.run(
        ["/usr/bin/python3", "-I", CLIENT], input=data, stdout=subprocess.PIPE,
        user="rh-routes", group="rh-routes", extra_groups=[], cwd="/",
        env={"PATH": "/usr/bin:/bin"}, timeout=12, check=True,
    ).stdout


def matches(row):
    # Ignore pending settings and snapshot sections.
    path = Path("/etc/pve/qemu-server") / f"{row['vmid']}.conf"
    try:
        config = path.read_text().split("\n[", 1)[0]
    except OSError:
        return False
    smbios = re.search(r"^smbios1:[ \t]*(.*)$", config, re.M)
    return bool(smbios and f"uuid={row['uuid']}" in smbios[1].lower().split(",")
                and not re.search(r"^template:\s*1$", config, re.M))


def server(row):
    validate(row)
    domain = row["name"] + ".root-hub.ru"
    return f"""
# vm{row['vmid']}
server {{
    listen 80;
    server_name {domain};
    return 308 https://{domain}$request_uri;
}}
server {{
    listen 443 ssl;
    server_name {domain};
    ssl_certificate /etc/letsencrypt/live/root-hub.ru/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/root-hub.ru/privkey.pem;
    location / {{
        proxy_http_version 1.1;
        proxy_set_header Host {domain};
        proxy_set_header X-Forwarded-Host {domain};
        proxy_set_header X-Forwarded-Proto https;
        proxy_set_header X-Forwarded-Port 443;
        proxy_set_header X-Forwarded-For $remote_addr;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header Forwarded "";
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection $rh_route_connection;
        proxy_ignore_headers X-Accel-Redirect;
        proxy_read_timeout 3600s;
        proxy_pass http://192.168.100.{row['vmid']}:{row['port']};
    }}
}}
"""


def render(rows):
    body = "map $http_upgrade $rh_route_connection { default upgrade; '' close; }\n"
    body += "".join(server(row) for row in rows)
    generation = hashlib.sha256(body.encode()).hexdigest()
    body += f'server {{ listen unix:{SOCKET}; return 200 "{generation}"; }}\n'
    return body.encode(), generation.encode()


def atomic(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        try:
            tmp.write(data)
            tmp.flush()
            os.fsync(tmp.fileno())
            os.replace(tmp.name, path)
        finally:
            Path(tmp.name).unlink(missing_ok=True)


def running(generation):
    try:
        with socket.socket(socket.AF_UNIX) as sock:
            sock.settimeout(1)
            sock.connect(str(SOCKET))
            sock.sendall(b"GET / HTTP/1.0\r\nHost: localhost\r\n\r\n")
            with sock.makefile("rb") as response:
                return response.read(4096).partition(b"\r\n\r\n")[2] == generation
    except OSError:
        return False


def apply(rows):
    data, generation = render(rows)
    old = CONF.read_bytes() if CONF.exists() else None
    if old == data and running(generation):
        return
    atomic(CONF, data)
    attempted = False
    try:
        test = subprocess.run([NGINX, "-t"], capture_output=True, timeout=12)
        if test.returncode or b"conflicting server name" in test.stderr:
            print(test.stderr.decode(errors="replace"), file=sys.stderr)
            raise RuntimeError("NGINX rejected candidate")
        attempted = True
        subprocess.run(RELOAD, check=True, timeout=15)
        for _ in range(30):
            if running(generation):
                return
            time.sleep(0.2)
        raise RuntimeError("NGINX did not activate candidate")
    except Exception:
        if old is None:
            CONF.unlink(missing_ok=True)
        else:
            atomic(CONF, old)
        if attempted:
            subprocess.run(RELOAD, check=True, timeout=15)
        raise


def parse(raw):
    if len(raw) > 131072:
        raise ValueError("Oversize response")
    payload = json.loads(raw)
    if not isinstance(payload, dict) or payload.keys() != {"routes"}:
        raise ValueError("Bad response")
    rows = payload["routes"]
    if not isinstance(rows, list) or len(rows) > 512:
        raise ValueError("Bad route list")
    for row in rows:
        validate(row)
    for field in ("name", "revision"):
        if len({item[field] for item in rows}) != len(rows):
            raise ValueError("Duplicate route")
    return rows


def reconcile():
    try:
        rows = parse(exchange())
        online = True
    except (ValueError, TypeError, RecursionError, subprocess.SubprocessError):
        if not CACHE.exists():
            raise
        print("Cabinet unavailable or invalid response, rechecking cached routes", file=sys.stderr)
        rows = parse(CACHE.read_bytes())
        online = False

    reserved = set(RESERVED_FILE.read_text().lower().split())
    active, results = [], {}
    for row in rows:
        if row["remove"]:
            status = "removed"
        elif row["name"] in reserved or not matches(row):
            status = "blocked"
        else:
            active.append(row)
            status = "active"
        results[row["revision"]] = status

    try:
        apply(active)
        cached = json.dumps({"routes": active}).encode()
        if not CACHE.exists() or CACHE.read_bytes() != cached:
            atomic(CACHE, cached)
    except (RuntimeError, OSError, subprocess.SubprocessError):
        if online:
            exchange(json.dumps(dict.fromkeys(results, "error")).encode())
        raise
    if online:
        results["_reserved"] = sorted(name for name in reserved if valid_name(name))
        exchange(json.dumps(results).encode())


if __name__ == "__main__":
    with (BASE / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        reconcile()
