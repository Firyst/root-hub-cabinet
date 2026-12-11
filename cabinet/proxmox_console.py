import json
import re
import shlex
from pathlib import Path
from urllib.parse import quote, urlencode
from urllib.error import HTTPError
from urllib.request import Request

from django.conf import settings

from .proxmox import ProxmoxClient, ProxmoxError, _qemu_nodes


def _credentials():
    values = {}
    path = Path(settings.PROXMOX_CONSOLE_ENV)
    for line in path.read_text().splitlines():
        key, separator, value = line.strip().partition("=")
        if separator and key.strip() in {"PROXMOX_CONSOLE_USERNAME", "PROXMOX_CONSOLE_PASSWORD"}:
            parts = shlex.split(value, comments=True)
            if len(parts) == 1:
                values[key.strip()] = parts[0]
    username = values.get("PROXMOX_CONSOLE_USERNAME", "")
    password = values.get("PROXMOX_CONSOLE_PASSWORD", "")
    if not re.fullmatch(r"[^@!\s]+@[^@!\s]+", username) or not password:
        raise ProxmoxError("Для консоли укажи логин Proxmox в формате user@realm и пароль этой учётки.")
    return username, password


def _post(client, path, values, headers=None):
    request = Request(
        client.url + path,
        data=urlencode(values).encode(),
        headers=headers or {},
        method="POST",
    )
    with client.opener.open(request, timeout=5) as response:
        return json.load(response)["data"]


def prepare_console(vmid):
    """Open a short-lived VNC proxy via the console service user's session."""
    try:
        username, password = _credentials()
        client = ProxmoxClient(settings.PROXMOX_API_ENV)
        nodes = _qemu_nodes(client.get("/cluster/resources?type=vm"))
        node = quote(nodes[vmid], safe="")
        try:
            session = _post(client, "/access/ticket", {"username": username, "password": password})
        except HTTPError as error:
            if error.code == 401:
                raise ProxmoxError("Proxmox отклонил логин или пароль консольной учётки.") from error
            raise
        headers = {
            "Cookie": "PVEAuthCookie=" + session["ticket"],
            "CSRFPreventionToken": session["CSRFPreventionToken"],
        }
        vm_path = f"/nodes/{node}/qemu/{vmid}"
        try:
            console = _post(client, f"{vm_path}/vncproxy", {"websocket": 1}, headers)
        except HTTPError as error:
            if error.code == 403:
                raise ProxmoxError("У консольной учётки нет доступа к этой ВМ в Proxmox.") from error
            raise
        query = urlencode({"port": console["port"], "vncticket": console["ticket"]})
        url = f"wss://{client.url.removeprefix('https://')}{vm_path}/vncwebsocket?{query}"
        return url, headers["Cookie"], console.get("password") or console["ticket"], client.ssl_context
    except (OSError, KeyError, ValueError, TypeError, AttributeError) as error:
        raise ProxmoxError("Не удалось открыть консоль Proxmox.") from error
