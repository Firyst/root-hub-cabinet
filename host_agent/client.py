"""Run as rh-routes. No access to NGINX configuration or TLS keys."""
from pathlib import Path
import sys
from urllib.request import build_opener, HTTPRedirectHandler, Request


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def exchange():
    token = Path("/etc/root-hub/routes.token").read_text().strip()
    data = sys.stdin.buffer.read(65537)
    request = Request("https://root-hub.ru/cabinet/host/v1/routes/", data or None, {
        "Authorization": f"Bearer {token}", "Content-Type": "application/json",
    })
    with build_opener(NoRedirect()).open(request, timeout=6) as response:
        if response.status != (204 if data else 200):
            raise ValueError("Unexpected response")
        if not data:
            sys.stdout.buffer.write(response.read(131073))


if __name__ == "__main__":
    exchange()
