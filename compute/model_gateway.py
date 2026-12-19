"""Standing model gateway of the Compute host.

A request for the model arrives here. When the model's standing task is not running, the cabinet is
asked to start it and the request waits. Then everything is passed to the task's container as it is,
streams included. The service runs as a dynamic user: no Podman and no access to volumes.
"""
import asyncio
import hmac
import json
import os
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
ADMIT_GRACE = 20  # seconds for the scheduler to start the task before the client is told to wait
WAKE_TIMEOUT = 300  # seconds for the model to load once the task is running
POLL = 2
MAX_HEAD = 64 << 10
MAX_BODY = 64 << 20
MAX_WAITERS = 64
REQUEST_HOP = frozenset((
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailer",
    "transfer-encoding", "upgrade", "proxy-connection", "expect", "host", "content-length",
))
RESPONSE_HOP = frozenset((
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailer",
    "upgrade", "proxy-connection",
))
REASONS = {
    200: "OK", 400: "Bad Request", 401: "Unauthorized", 411: "Length Required", 413: "Content Too Large",
    431: "Request Header Fields Too Large", 500: "Internal Server Error", 502: "Bad Gateway",
    503: "Service Unavailable", 504: "Gateway Timeout",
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
        self.token = env.get("MODEL_WAKE_TOKEN", "")
        self.model = env.get("MODEL", "")
        self.key_file = Path(env.get("CREDENTIALS_DIRECTORY", "/etc/root-hub")) / "strata.key"

    def valid(self):
        url = urlsplit(self.wake_url)
        return (url.scheme == "https" and bool(url.hostname) and not url.query and not url.fragment
                and len(self.token) >= 32 and self.key_file.is_file())


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def cabinet(config):
    """One wake call to the cabinet. Returns its answer as a dict, or raises Refusal with its reason."""
    payload = json.dumps({"model": config.model} if config.model else {}).encode()
    request = Request(config.wake_url, payload, {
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
        raise Refusal(502, "Кабинет отказал в запуске модели.") from error
    except (OSError, HTTPException, ValueError, RecursionError) as error:
        raise Refusal(502, "Кабинет недоступен.") from error
    if not isinstance(info, dict):
        raise Refusal(502, "Кабинет вернул непонятный ответ.")
    return info


def log(event, **fields):
    print(event, *(f"{name}={value}" for name, value in fields.items()), flush=True)


def authorized(headers, key):
    """The client carries the model server's own key, as a bearer token or in x-api-key."""
    auth = headers.get("authorization", "")
    given = auth[7:].strip() if auth.lower().startswith("bearer ") else headers.get("x-api-key", "")
    return hmac.compare_digest(given.encode(), key.encode())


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
    """The port of the standing task's server and whether it is up. One wake at a time."""

    def __init__(self, config, key):
        self.config, self.key = config, key
        self.port, self.ready, self.waking = None, False, None
        self.waiters = asyncio.Semaphore(MAX_WAITERS)

    async def ensure(self):
        """The port of the model server. The first request after a sleep waits for the wake."""
        if self.ready:
            return self.port
        waking = self.waking or asyncio.create_task(self.wake())
        self.waking = waking
        try:
            # The shared wake goes on when a single waiting client gives up.
            self.port = await asyncio.shield(waking)
        finally:
            if self.waking is waking and waking.done():
                self.waking = None
        return self.port

    async def wake(self):
        started = time.monotonic()
        while True:
            info = await asyncio.to_thread(cabinet, self.config)
            if info.get("retry_after") or info.get("state") not in ("queued", "running", "stopping"):
                raise Refusal(503, info.get("reason") or "Модель не запущена.", info.get("retry_after"))
            if info.get("attempt"):
                port = info.get("port")
                if port and await status_of(port, "/health", {}) == 200:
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


async def forward(reader, writer, model, method, target, headers, body):
    """The request to the model server and its answer to the client. Returns the answer's status."""
    port = model.port
    upstream_writer = None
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
                    raise Refusal(503, "Сервер модели не отвечает.", 10) from None
                port = await model.ensure()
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
    if not authorized(headers, model.key):
        raise Refusal(401, "missing or wrong API key", kind="authentication_error")
    body = await request_body(reader, headers)
    if model.waiters.locked():
        raise Refusal(503, "Слишком много запросов ждут модель.", 10)
    async with model.waiters:
        await model.ensure()
    record["status"] = await forward(reader, writer, model, method, target, headers, body)


async def serve(reader, writer, config, model):
    """One client connection: a request answered by the model, or by a refusal."""
    record, started = {"method": "-", "path": "-", "status": "-"}, time.monotonic()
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


async def run(config, model):
    server = await listen(config, model)
    stopped = asyncio.Event()
    for number in (signal.SIGTERM, signal.SIGINT):
        asyncio.get_running_loop().add_signal_handler(number, stopped.set)
    log("GATEWAY_START", address=f"{config.listen}:{server.sockets[0].getsockname()[1]}",
        model=config.model or "-", wake=config.wake_url)
    await stopped.wait()
    server.close()
    await server.wait_closed()


def main():
    config = Config()
    key = config.key_file.read_text().strip() if config.key_file.is_file() else ""
    if not config.valid() or not key:
        sys.exit("Invalid model gateway configuration")
    asyncio.run(run(config, Model(config, key)))


if __name__ == "__main__":
    main()
