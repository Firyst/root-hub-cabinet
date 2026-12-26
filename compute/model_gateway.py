"""Standing model gateway of the Compute host.

A request for the model arrives here. When the model's standing task is not running, the cabinet is
asked to start it and the request waits. Then everything is passed to the task's container as it is,
streams included. The gateway measures the time it spent forwarding requests, per user, and reports
it to the cabinet, which bills each user for their own requests by that time instead of billing the
whole session to the task's owner. A user comes with a personal API key: the gateway knows the keys'
digests from the cabinet and swaps the key for the model server's own one. The service runs as a
dynamic user: no Podman and no access to volumes.
"""
import asyncio
import copy
import hashlib
import hmac
import json
import os
import re
import signal
import sys
import time
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

UPSTREAM = "127.0.0.1"  # pasta binds every published port of a task on the host's loopback
WAKE_PATH = "/cabinet/host/v1/model/wake/"
USAGE_PATH = "/cabinet/host/v1/model/usage/"
KEYS_PATH = "/cabinet/host/v1/model/keys/"
ADMIT_GRACE = 20  # seconds for the scheduler to start the task before the client is told to wait
WAKE_TIMEOUT = 300  # seconds for the model to load once the task is running
REPORT_SECONDS = 60  # seconds between usage reports and key lists while the gateway runs
KEYS_GRACE = 10  # seconds between two key lists asked for because of an unknown key
POLL = 2
MAX_HEAD = 64 << 10
MAX_BODY = 64 << 20
MAX_WAITERS = 64
MAX_REPORT_USERS = 64  # users in one usage report; the rest wait for the next one
DIGEST = re.compile(r"[0-9a-f]{64}")
REQUEST_HOP = frozenset((
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailer",
    "transfer-encoding", "upgrade", "proxy-connection", "expect", "host", "content-length",
))
RESPONSE_HOP = frozenset((
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailer",
    "upgrade", "proxy-connection",
))
REASONS = {
    200: "OK", 400: "Bad Request", 401: "Unauthorized", 402: "Payment Required", 411: "Length Required",
    413: "Content Too Large", 431: "Request Header Fields Too Large", 500: "Internal Server Error",
    502: "Bad Gateway", 503: "Service Unavailable", 504: "Gateway Timeout",
}


class Refusal(Exception):
    """An answer for the client instead of the model."""

    def __init__(self, status, message, retry_after=None, kind="server_error"):
        super().__init__(message)
        self.status, self.message, self.retry_after, self.kind = status, message, retry_after, kind


class Closed(Exception):
    """The peer left before its whole message arrived: there is nobody to answer."""


class Malformed(Exception):
    """A request the gateway cannot read."""


class Config:
    def __init__(self, env=None):
        env = os.environ if env is None else env
        self.listen = env.get("LISTEN", "192.168.100.101")
        self.port = int(env.get("PORT", "8095"))
        self.allow = frozenset(part.strip() for part in env.get("ALLOW", "192.168.100.1,192.168.100.100").split(",")
                               if part.strip())
        self.wake_url = env.get("CABINET_URL", "https://root-hub.ru").rstrip("/") + WAKE_PATH
        self.usage_url = env.get("CABINET_URL", "https://root-hub.ru").rstrip("/") + USAGE_PATH
        self.keys_url = env.get("CABINET_URL", "https://root-hub.ru").rstrip("/") + KEYS_PATH
        self.token = env.get("MODEL_WAKE_TOKEN", "")
        self.model = env.get("MODEL", "")
        self.models = json.loads(env.get("MODELS", "{}"))
        self.key_file = Path(env.get("CREDENTIALS_DIRECTORY", "/etc/root-hub")) / "strata.key"
        self.state_file = Path(env.get("STATE_DIRECTORY", "/var/lib/model-gateway")) / "usage.json"

    def valid(self):
        url = urlsplit(self.wake_url)
        return (url.scheme == "https" and bool(url.hostname) and not url.query and not url.fragment
                and len(self.token) >= 32 and (self.models or self.key_file.is_file()))


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def cabinet(config, user=None):
    """One wake call to the cabinet. Returns its answer as a dict, or raises Refusal with its reason.

    user is whose key woke the model: the cabinet bills the load to them.
    """
    data = {"model": config.model} if config.model else {}
    if user is not None:
        data["user"] = user
    request = Request(config.wake_url, json.dumps(data).encode(), {
        "Authorization": f"Bearer {config.token}", "Content-Type": "application/json",
    })
    try:
        with build_opener(NoRedirect()).open(request, timeout=45) as response:
            info = json.loads(response.read(65537))
    except HTTPError as error:
        try:
            reason = json.loads(error.read(4096))["error"]
        except (ValueError, KeyError, TypeError, OSError):
            reason = None
        if error.code == 503 and isinstance(reason, str):
            raise Refusal(503, reason, 30) from error
        if error.code == 402 and isinstance(reason, str):  # the user spent the month's GPU hours
            raise Refusal(402, reason, kind="insufficient_quota") from error
        raise Refusal(502, "Кабинет отказал в запуске модели.") from error
    except (OSError, HTTPException, ValueError, RecursionError) as error:
        raise Refusal(502, "Кабинет недоступен.") from error
    if not isinstance(info, dict):
        raise Refusal(502, "Кабинет вернул непонятный ответ.")
    return info


def report_usage(config, attempt, seq, requests, busy_seconds, load_seconds, users):
    """One usage call to the cabinet: "ok", "retry" or "drop" when the attempt is gone or billed."""
    payload = json.dumps({"attempt": attempt, "seq": seq, "requests": requests, "busy_seconds": busy_seconds,
                          "load_seconds": load_seconds, "users": users}).encode()
    request = Request(config.usage_url, payload, {
        "Authorization": f"Bearer {config.token}", "Content-Type": "application/json",
    })
    try:
        with build_opener(NoRedirect()).open(request, timeout=15) as response:
            response.read(4096)
        return "ok"
    except HTTPError as error:
        # 404 is a cabinet without the usage endpoint: the measurement waits for it.
        return "drop" if error.code in (400, 409, 410) else "retry"
    except (OSError, HTTPException, ValueError, RecursionError):
        return "retry"


def fetch_keys(config):
    """The personal API keys as the cabinet lists them: digest -> (user id, login, GPU hours left).

    None when the cabinet is out of reach or its answer cannot be read: the keys the gateway has stay.
    """
    request = Request(config.keys_url, headers={"Authorization": f"Bearer {config.token}"})
    try:
        with build_opener(NoRedirect()).open(request, timeout=15) as response:
            rows = json.loads(response.read(2 << 20))["keys"]
    except (OSError, HTTPException, ValueError, KeyError, TypeError, RecursionError):
        return None
    keys = {}
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict):
            continue
        digest, user, name, allowed = row.get("digest"), row.get("user"), row.get("name"), row.get("allowed")
        if (isinstance(digest, str) and DIGEST.fullmatch(digest) and type(user) is int and user > 0
                and isinstance(name, str) and isinstance(allowed, bool)):
            keys[digest] = (user, name, allowed)
    return keys


def label(user):
    """A user of the ledger as its files and reports name them: the model server's own key is ""."""
    return "" if user is None else str(user)


def unlabel(name):
    return None if name == "" else int(name)


def order(user):
    """The server's own key first, then users by their ids."""
    return user is not None, user or 0


class Ledger:
    """Busy windows and request counts per user, with what the cabinet has already accepted.

    A user's windows merge when they overlap, so the user's parallel requests bill once. The union of
    everyone's windows is the time the cards were busy: the rest of an attempt's life is idle. A user
    is an id, or None for requests made with the model server's own key, which bill to the owner.
    """

    def __init__(self, windows=None, counts=None, accepted=None, taken=0.0):
        self.windows = windows if windows is not None else {}  # user -> [[start, end], ...]
        self.counts = counts if counts is not None else {}  # user -> requests since the last report
        self.accepted = accepted if accepted is not None else {}  # user -> busy seconds the cabinet took
        self.taken = taken  # seconds of the union the cabinet took

    def add(self, user, start, end):
        """One answered request window of a user."""
        self.counts[user] = self.counts.get(user, 0) + 1
        merged = []
        for low, high in self.windows.get(user, []):
            if high < start or low > end:
                merged.append([low, high])
            else:
                start, end = min(start, low), max(end, high)
        merged.append([start, end])
        self.windows[user] = merged

    def busy(self, user):
        return sum(high - low for low, high in self.windows.get(user, []))

    def span(self):
        """The seconds in which at least one request was being answered."""
        windows = sorted([window for user in self.windows.values() for window in user])
        total, start, end = 0.0, None, None
        for low, high in windows:
            if start is None:
                start, end = low, high
            elif low <= end:
                end = max(end, high)
            else:
                total += end - start
                start, end = low, high
        return total + (end - start) if start is not None else 0.0

    def requests(self):
        return sum(self.counts.values())

    def report(self, limit=MAX_REPORT_USERS):
        """(busy seconds of everyone together, the users' shares): what the cabinet has not taken yet.

        At most limit users go into one report; the others keep their counts for the next one.
        """
        entries = []
        for user in sorted(self.windows, key=order):
            busy = max(0, int(self.busy(user) - self.accepted.get(user, 0.0)))
            if busy or self.counts.get(user):
                entries.append({"user": user, "requests": self.counts.get(user, 0), "busy_seconds": busy})
                if len(entries) == limit:
                    break
        return max(0, int(self.span() - self.taken)), entries

    def accept(self, busy, entries):
        """The cabinet took a report: the busy union by busy seconds, the listed users by their shares."""
        self.taken += busy
        for entry in entries:
            user = entry["user"]
            self.accepted[user] = self.accepted.get(user, 0.0) + entry["busy_seconds"]
            self.counts[user] -= entry["requests"]

    def state(self):
        return {
            "windows": {label(user): windows for user, windows in self.windows.items()},
            "counts": {label(user): count for user, count in self.counts.items()},
            "accepted": {label(user): seconds for user, seconds in self.accepted.items()},
            "taken": self.taken,
        }


def number(value):
    """A float of what a file says, or 0.0 when it says nothing usable."""
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def ledger_of(saved):
    """The ledger a previous gateway process saved. A plain list of windows is the server key's: an
    older gateway measured nobody in particular, and the owner pays for that time."""
    try:
        if "windows" in saved:
            return Ledger(
                {unlabel(name): [[float(w[0]), float(w[1])] for w in windows]
                 for name, windows in saved["windows"].items()},
                {unlabel(name): int(count) for name, count in saved["counts"].items()},
                {unlabel(name): float(seconds) for name, seconds in saved["accepted"].items()},
                float(saved["taken"]),
            )
        windows = []
        for item in saved.get("intervals") or []:
            low, high = float(item[0]), float(item[1])
            if high > low:
                windows.append([low, high])
        taken = number(saved.get("reported"))
        return Ledger({None: windows}, {None: int(number(saved.get("requests")))}, {None: taken}, taken)
    except (TypeError, ValueError, IndexError, KeyError, AttributeError):
        return Ledger()


def log(event, **fields):
    print(event, *(f"{name}={value}" for name, value in fields.items()), flush=True)


def presented(headers):
    """The API key of a request and the header carrying it, as a bearer token or in x-api-key."""
    auth = headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        return auth[7:].strip(), "authorization"
    return headers.get("x-api-key", ""), "x-api-key"


async def identify(model, headers):
    """(user id, login, header) of a request, (None, "owner", header) for the model server's own key.

    Raises Refusal for a key the cabinet does not know, or one whose user spent the month's GPU hours.
    """
    key, header = presented(headers)
    if hmac.compare_digest(key.encode(), model.key.encode()):
        return None, "owner", header
    if len(key) >= 20:
        digest = hashlib.sha256(key.encode()).hexdigest()
        if digest not in model.keys:
            await model.refresh_keys(KEYS_GRACE)  # a key issued a moment ago
        known = model.keys.get(digest)
        if known:
            user, login, allowed = known
            if not allowed:
                raise Refusal(402, "Исчерпаны GPU-часы месяца.", kind="insufficient_quota")
            return user, login, header
    raise Refusal(401, "missing or wrong API key", kind="authentication_error")


def impersonate(headers, header, key):
    """The client's headers with its personal key replaced by the model server's own one.

    The server of the model knows one key: the gateway's copy of it. Whatever other credential the
    client sent is left out, so no personal key ever reaches the container.
    """
    headers = {name: value for name, value in headers.items() if name not in ("authorization", "x-api-key")}
    headers[header] = f"Bearer {key}" if header == "authorization" else key
    return headers


async def answer_head(reader):
    """(status, headers) of an answer. The body, if any, stays unread."""
    lines, size = [], 0
    while True:
        line = await reader.readline()
        if not line:
            raise Closed()
        size += len(line)
        if size > MAX_HEAD or line in (b"\r\n", b"\n"):
            break
        lines.append(line)
    fields = lines[0].decode("latin-1").split(" ", 2) if lines else []
    if len(fields) < 2 or not fields[1].isdigit():
        raise Malformed()
    headers = {}
    for line in lines[1:]:
        name, colon, value = line.decode("latin-1").partition(":")
        if colon:
            headers[name.strip().lower()] = value.strip()
    return int(fields[1]), headers


async def request_head(reader):
    """(method, target, headers) of the client's request."""
    lines, size = [], 0
    while True:
        try:
            line = await reader.readline()
        except (ValueError, asyncio.LimitOverrunError) as error:
            raise Refusal(431, "Заголовок запроса слишком велик.") from error
        if not line:
            raise Closed()
        size += len(line)
        if size > MAX_HEAD:
            raise Refusal(431, "Заголовок запроса слишком велик.")
        if line in (b"\r\n", b"\n"):
            break
        lines.append(line)
    parts = lines[0].decode("latin-1").split() if lines else []
    if len(parts) != 3 or not parts[1].startswith("/") or not parts[2].startswith("HTTP/1."):
        raise Malformed()
    headers = {}
    for line in lines[1:]:
        name, colon, value = line.decode("latin-1").partition(":")
        if not colon or not name.strip():
            raise Malformed()
        headers[name.strip().lower()] = value.strip()
    return parts[0], parts[1], headers


async def request_body(reader, headers):
    """The whole request body: by Content-Length, or chunked. Bytes, never streamed."""
    if headers.get("transfer-encoding", "").lower() == "chunked":
        data = bytearray()
        while True:
            size = (await reader.readline()).split(b";")[0].strip()
            if not size or not all(part in b"0123456789abcdefABCDEF" for part in size):
                raise Malformed()
            if size == b"0":
                while (await reader.readline()) not in (b"\r\n", b"\n", b""):
                    pass  # the trailers end with an empty line
                return bytes(data)
            length = int(size, 16)
            if len(data) + length > MAX_BODY:
                raise Refusal(413, "Тело запроса больше 64 МиБ.")
            data += await reader.readexactly(length)
            await reader.readexactly(2)
    length = headers.get("content-length")
    if length is None:
        return b""
    if not length.isdigit():
        raise Malformed()
    if int(length) > MAX_BODY:
        raise Refusal(413, "Тело запроса больше 64 МиБ.")
    return await reader.readexactly(int(length))


async def exchange(port, method, target, headers):
    """(status, headers) of the model server's answer to a small request; the body is dropped."""
    writer = None
    try:
        reader, writer = await asyncio.wait_for(asyncio.open_connection(UPSTREAM, port, limit=MAX_HEAD), 5)
        lines = [f"{method} {target} HTTP/1.1".encode(), f"Host: {UPSTREAM}:{port}".encode()]
        lines += [f"{name}: {value}".encode("latin-1") for name, value in headers.items()]
        writer.write(b"\r\n".join([*lines, b"Content-Length: 0", b"Connection: close", b"", b""]))
        await writer.drain()
        return await answer_head(reader)
    finally:
        if writer:
            writer.close()


async def status_of(port, target, headers):
    """The status of an answer, or None when the server on the port is not answering."""
    try:
        return (await exchange(port, "GET", target, headers))[0]
    except (OSError, Closed, Malformed, asyncio.TimeoutError, asyncio.IncompleteReadError):
        return None


class Model:
    """The port of the standing task's server, whether it is up, and what it has worked on.

    The ledger keeps busy windows per user: a user's parallel requests share the cards and bill once,
    and requests of different users bill to each of them. The load window is the time from first seeing
    the running attempt until the model answers /health. Reports go to the cabinet numbered per attempt.
    The personal keys of the cabinet's users come from the cabinet and stay in memory.
    """

    def __init__(self, config, key):
        self.config, self.key = config, key
        self.port, self.ready, self.waking = None, False, None
        self.waiters = asyncio.Semaphore(MAX_WAITERS)
        self.keys, self.keys_at, self.keys_failed = {}, 0.0, False
        self.keys_lock = asyncio.Lock()
        self.attempt, self.seq = None, 0
        self.load, self.load_seen = 0.0, None
        self.ledger = Ledger()  # what the current attempt worked on, per user
        self.reporting = asyncio.Lock()
        self.saved = self.read_state()

    def read_state(self):
        """What a previous gateway process measured but could not report, or None."""
        try:
            saved = json.loads(self.config.state_file.read_text())
        except (OSError, ValueError):
            return None
        return saved if isinstance(saved, dict) and isinstance(saved.get("attempt"), str) else None

    def save_state(self):
        try:
            self.config.state_file.parent.mkdir(parents=True, exist_ok=True)
            self.config.state_file.write_text(json.dumps(
                {"attempt": self.attempt, "seq": self.seq, "load": self.load, **self.ledger.state()}))
        except OSError:
            pass

    def remove_state(self):
        try:
            self.config.state_file.unlink(missing_ok=True)
        except OSError:
            pass

    @property
    def requests(self):
        return self.ledger.requests()

    def add_busy(self, user, start, end):
        """One answered request window of a user; the user's overlapping windows merge."""
        self.ledger.add(user, start, end)

    def busy_seconds(self):
        """The time in which at least one request of anyone was being answered."""
        return self.ledger.span()

    async def refresh_keys(self, stale=0.0):
        """The personal keys as the cabinet lists them. A list fetched less than stale seconds ago stays."""
        if time.monotonic() - self.keys_at < stale:
            return
        async with self.keys_lock:
            if time.monotonic() - self.keys_at < stale:
                return
            self.keys_at = time.monotonic()
            keys = await asyncio.to_thread(fetch_keys, self.config)
            if keys is None:
                if not self.keys_failed:
                    log("KEYS_UNAVAILABLE")  # the cabinet is out of reach: the keys there are stay
                self.keys_failed = True
            else:
                self.keys, self.keys_failed = keys, False

    async def flush(self):
        """Report what the current attempt has worked on since the last accepted report."""
        if not self.attempt:
            return
        async with self.reporting:
            if not self.attempt:
                return
            busy, users = self.ledger.report()
            load = int(self.load)
            if not (busy or load or users or self.ready):
                return
            self.seq += 1
            try:
                outcome = await asyncio.to_thread(report_usage, self.config, self.attempt, self.seq,
                                                  self.requests, busy, load, users)
            except asyncio.CancelledError:  # the call may still arrive: the window keeps this number
                self.seq -= 1
                self.save_state()
                raise
            if outcome == "ok":
                self.ledger.accept(busy, users)
                self.load -= load
                self.save_state()
            elif outcome == "drop":  # the attempt ended and the cabinet already billed its tail
                log("USAGE_DROP", attempt=self.attempt, seq=self.seq)
                self.ready, self.port = False, None
                self.attempt, self.seq = None, 0
                self.load, self.load_seen, self.ledger = 0.0, None, Ledger()
                self.remove_state()
            else:  # the cabinet is out of reach: the same numbered report is offered again
                self.seq -= 1
                self.save_state()

    async def switch(self, attempt):
        """The standing task changed: settle the old attempt and start counting the new one."""
        await self.flush()
        resumed, seq = None, 0
        if self.saved:
            saved, self.saved = self.saved, None
            seq = int(number(saved.get("seq")))
            previous = ledger_of(saved)
            if saved["attempt"] == attempt:  # the gateway restarted while this attempt was running
                resumed = previous
                self.load = number(saved.get("load"))
            else:
                busy, users = previous.report()
                outcome = await asyncio.to_thread(
                    report_usage, self.config, saved["attempt"], seq + 1, previous.requests(), busy,
                    int(number(saved.get("load"))), users)
                log("USAGE_SETTLED", attempt=saved["attempt"], outcome=outcome)
                if outcome == "retry":
                    self.saved = saved  # the cabinet is out of reach: the window waits for it
                else:
                    self.remove_state()
        self.seq = seq if resumed is not None else 0
        self.ledger = resumed if resumed is not None else Ledger()
        if resumed is None:
            self.load = 0.0
        self.attempt, self.load_seen = attempt, time.monotonic()

    async def ensure(self, user=None):
        """The port of the model server. The first request after a sleep waits for the wake.

        user is whose request wakes the model: its load bills to them.
        """
        if self.ready and self.attempt:
            return self.port
        waking = self.waking or asyncio.create_task(self.wake(user))
        self.waking = waking
        try:
            # The shared wake goes on when a single waiting client gives up.
            self.port = await asyncio.shield(waking)
        finally:
            if self.waking is waking and waking.done():
                self.waking = None
        return self.port

    async def wake(self, user=None):
        started = time.monotonic()
        while True:
            info = await asyncio.to_thread(cabinet, self.config, user)
            if info.get("retry_after") or info.get("state") not in ("queued", "running", "stopping"):
                raise Refusal(503, info.get("reason") or "Модель не запущена.", info.get("retry_after"))
            if info.get("attempt"):
                if info["attempt"] != self.attempt:
                    await self.switch(info["attempt"])
                port = info.get("port")
                if port and await status_of(port, "/health", {}) == 200:
                    if self.load_seen is not None:  # what the model spent loading into the cards
                        self.load += time.monotonic() - self.load_seen
                        self.load_seen = None
                    # The gateway's key must be the server's own: a 401 here means the two files differ.
                    if await status_of(port, "/v1/models", {"Authorization": f"Bearer {self.key}"}) == 401:
                        raise Refusal(500, "Ключ шлюза не совпадает с ключом сервера модели.")
                    self.ready = True
                    log("MODEL_READY", port=port, seconds=round(time.monotonic() - started))
                    return port
                if time.monotonic() - started > WAKE_TIMEOUT:
                    raise Refusal(504, "Модель не загрузилась за отведённое время.", 60)
            elif time.monotonic() - started > ADMIT_GRACE:
                raise Refusal(503, info.get("reason") or "Модель ждёт запуска.", 30)
            await asyncio.sleep(POLL)


class ModelRouter:
    """One independent standing task, credential and usage ledger per model."""

    def __init__(self, config):
        if not isinstance(config.models, dict) or config.model not in config.models:
            raise ValueError("MODELS must contain the default MODEL")
        self.models = {}
        self.aliases = {}
        for name, entry in config.models.items():
            if not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,63}", name):
                raise ValueError("Invalid model name")
            item = copy.copy(config)
            item.model = name
            item.key_file = config.key_file.parent / entry["credential"]
            if name != "qwen3.8-flash-next":
                item.state_file = config.state_file.with_name(f"usage-{name}.json")
            key = item.key_file.read_text().strip()
            if not key:
                raise ValueError("Empty model credential")
            self.models[name] = Model(item, key)
            for alias in (name, *entry.get("aliases", [])):
                normalized = alias.casefold()
                if normalized in self.aliases:
                    raise ValueError("Duplicate model alias")
                self.aliases[normalized] = name
        self.default = config.model

    def select(self, headers, body):
        requested = None
        if body:
            try:
                payload = json.loads(body)
            except (ValueError, RecursionError):
                raise Malformed() from None
            if isinstance(payload, dict):
                requested = payload.get("model")
        if requested is not None:
            if not isinstance(requested, str) or requested.casefold() not in self.aliases:
                raise Refusal(400, "Неизвестная модель.", kind="invalid_request_error")
            return self.models[self.aliases[requested.casefold()]]
        # An operational key without a model keeps addressing its own server.
        key, _ = presented(headers)
        for model in self.models.values():
            if hmac.compare_digest(key.encode(), model.key.encode()):
                return model
        return self.models[self.default]

    async def list_models(self, writer, headers):
        model = self.select(headers, b"")
        await identify(model, headers)
        payload = json.dumps({"object": "list", "data": [
            {"id": name, "object": "model", "owned_by": "root-hub"} for name in self.models
        ]}).encode()
        writer.write(f"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {len(payload)}\r\nConnection: close\r\n\r\n".encode() + payload)
        await writer.drain()


async def forward(reader, writer, model, user, method, target, headers, body):
    """The request to the model server and its answer to the client. Returns the answer's status.

    user is whose request it is: its window goes to their line of the ledger.
    """
    port = model.port
    upstream_writer = None
    started = None  # set once the request reached the server: from there the cards are busy
    try:
        for attempt in (1, 2):
            try:
                upstream_reader, upstream_writer = await asyncio.wait_for(
                    asyncio.open_connection(UPSTREAM, port, limit=MAX_HEAD), 10)
                break
            except (OSError, TimeoutError):
                upstream_writer = None
                model.ready = False  # the task ended between two requests: the model went to sleep
                if attempt == 2:
                    await model.flush()  # what the model worked on before it fell asleep
                    raise Refusal(503, "Сервер модели не отвечает.", 10) from None
                port = await model.ensure(user)
        started = time.monotonic()
        lines = [f"{method} {target} HTTP/1.1".encode("latin-1"), f"Host: {UPSTREAM}:{port}".encode()]
        lines += [f"{name}: {value}".encode("latin-1") for name, value in headers.items() if name not in REQUEST_HOP]
        upstream_writer.write(b"\r\n".join(
            [*lines, f"Content-Length: {len(body)}".encode(), b"Connection: close", b"", b""]) + body)
        await upstream_writer.drain()
        try:
            status, fields = await answer_head(upstream_reader)
        except (OSError, Closed, Malformed) as error:
            raise Refusal(502, "Сервер модели не ответил на запрос.", 5) from error
        out = [f"HTTP/1.1 {status} {REASONS.get(status, '')}".strip().encode("latin-1")]
        out += [f"{name}: {value}".encode("latin-1") for name, value in fields.items() if name not in RESPONSE_HOP]
        writer.write(b"\r\n".join([*out, b"Connection: close", b"", b""]))
        await writer.drain()

        async def pump():
            while data := await upstream_reader.read(65536):
                writer.write(data)
                await writer.drain()

        async def watch():  # a client that left lets the server stop generating
            while await reader.read(65536):
                pass

        flowing, watching = asyncio.create_task(pump()), asyncio.create_task(watch())
        try:
            await asyncio.wait({flowing, watching}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in (flowing, watching):
                task.cancel()
        for task in (flowing, watching):
            if task.done() and not task.cancelled():
                task.exception()  # retrieved: the answer is over, whatever cut it
        return status
    finally:
        if upstream_writer:
            upstream_writer.close()
        if started is not None and target.partition("?")[0] != "/health":
            model.add_busy(user, started, time.monotonic())  # a health probe of a client is not the model working


async def respond(writer, refusal):
    payload = json.dumps({"error": {"type": refusal.kind, "message": refusal.message}}, ensure_ascii=False).encode()
    head = (f"HTTP/1.1 {refusal.status} {REASONS.get(refusal.status, '')}\r\nContent-Type: application/json\r\n"
            f"Content-Length: {len(payload)}\r\nConnection: close\r\n"
            + (f"Retry-After: {refusal.retry_after}\r\n" if refusal.retry_after else "") + "\r\n")
    try:
        writer.write(head.encode("latin-1") + payload)
        await writer.drain()
    except OSError:
        pass


async def handle(reader, writer, model, record):
    method, target, headers = await request_head(reader)
    record.update(method=method, path=target)
    if headers.get("expect", "").lower() == "100-continue":
        writer.write(b"HTTP/1.1 100 Continue\r\n\r\n")
        await writer.drain()
    if isinstance(model, ModelRouter):
        body = await request_body(reader, headers)
        if method == "GET" and target.partition("?")[0] == "/v1/models":
            await model.list_models(writer, headers)
            record["status"] = 200
            return
        model = model.select(headers, body)
        record["model"] = model.config.model
    else:
        body = None
    user, login, header = await identify(model, headers)
    record["user"] = login
    if user is not None or header != "authorization" and model.config.model == "mistral-5-nano":
        headers = impersonate(headers, "authorization" if model.config.model == "mistral-5-nano" else header, model.key)
    if body is None:
        body = await request_body(reader, headers)
    if model.waiters.locked():
        raise Refusal(503, "Слишком много запросов ждут модель.", 10)
    async with model.waiters:
        await model.ensure(user)
    record["status"] = await forward(reader, writer, model, user, method, target, headers, body)


async def serve(reader, writer, config, model):
    """One client connection: a request answered by the model, or by a refusal."""
    record, started = {"method": "-", "path": "-", "user": "-", "status": "-"}, time.monotonic()
    try:
        if (writer.get_extra_info("peername") or ("",))[0] in config.allow:
            try:
                await handle(reader, writer, model, record)
            except Refusal as refusal:
                record["status"] = refusal.status
                await respond(writer, refusal)
            except Malformed:
                record["status"] = 400
                await respond(writer, Refusal(400, "Некорректный запрос."))
    except (Closed, asyncio.IncompleteReadError, OSError):
        pass  # the client left
    finally:
        log("REQUEST", **record, seconds=round(time.monotonic() - started, 1))
        writer.close()


async def listen(config, model):
    return await asyncio.start_server(
        lambda reader, writer: serve(reader, writer, config, model), config.listen, config.port, limit=MAX_HEAD)


async def maintain(model):
    """Every minute: the personal keys as the cabinet lists them, and the work of a model that is up."""
    while True:
        await model.refresh_keys()
        if model.ready:
            await model.flush()
        await asyncio.sleep(REPORT_SECONDS)


async def run(config, model):
    server = await listen(config, model)
    stopped = asyncio.Event()
    for number in (signal.SIGTERM, signal.SIGINT):
        asyncio.get_running_loop().add_signal_handler(number, stopped.set)
    log("GATEWAY_START", address=f"{config.listen}:{server.sockets[0].getsockname()[1]}",
        model=config.model or "-", wake=config.wake_url)
    models = list(model.models.values()) if isinstance(model, ModelRouter) else [model]
    housekeeping = [asyncio.create_task(maintain(item)) for item in models]
    await stopped.wait()
    for task in housekeeping:
        task.cancel()
    await asyncio.gather(*housekeeping, return_exceptions=True)
    await asyncio.gather(*(item.flush() for item in models))
    server.close()
    await server.wait_closed()


def main():
    config = Config()
    if not config.valid():
        sys.exit("Invalid model gateway configuration")
    if config.models:
        model = ModelRouter(config)
    else:
        key = config.key_file.read_text().strip()
        if not key:
            sys.exit("Invalid model gateway configuration")
        model = Model(config, key)
    asyncio.run(run(config, model))


if __name__ == "__main__":
    main()
