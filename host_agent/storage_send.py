"""Send one report without root privileges."""
from pathlib import Path
import sys
from urllib.request import HTTPRedirectHandler, Request, build_opener


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


if __name__ == "__main__":
    token = Path("/etc/root-hub/storage.token").read_text().strip()
    data = sys.stdin.buffer.read(524289)
    if not 0 < len(data) <= 524288:
        sys.exit("Invalid storage report size")
    request = Request("https://root-hub.ru/cabinet/host/v1/storage/", data, {
        "Authorization": f"Bearer {token}", "Content-Type": "application/json",
    })
    with build_opener(NoRedirect()).open(request, timeout=10) as response:
        if response.status != 204:
            sys.exit("Storage report rejected")
