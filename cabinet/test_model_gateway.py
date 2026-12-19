import asyncio
import io
import json
import socket
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError, URLError

from django.test import SimpleTestCase

from compute import model_gateway as gateway

KEY = "s" * 64  # the model server's key; the gateway checks every request against it
AUTH = {"Authorization": f"Bearer {KEY}"}
EVENTS = 3  # pieces of one streamed answer, 0.1 s apart


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def parsed(data):
    """(status, headers, body) of an answer."""
    head, _, body = data.partition(b"\r\n\r\n")
    lines = head.decode().split("\r\n")
    return int(lines[0].split()[1]), dict(line.split(": ", 1) for line in lines[1:]), body


def request(target="/v1/chat/completions", headers=AUTH, body=b"{}"):
    head = f"POST {target} HTTP/1.1\r\nHost: ai.root-hub.ru\r\nContent-Length: {len(body)}\r\n"
    return (head + "".join(f"{name}: {value}\r\n" for name, value in headers.items()) + "\r\n").encode() + body


async def ask(port, raw=None, **options):
    """The gateway's whole answer to one request, read until it closes the connection."""
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(raw if raw is not None else request(**options))
    await writer.drain()
    data = await asyncio.wait_for(reader.read(-1), 10)
    writer.close()
    return data


class FakeModel:
    """The server of a model task: nothing listens until load(), then /health, /v1/models and a stream."""

    def __init__(self, key=KEY):
        self.port, self.server, self.key = free_port(), None, key
        self.requests = []
        self.hung_up = asyncio.Event()

    async def load(self):
        self.server = await asyncio.start_server(self.handle, "127.0.0.1", self.port)

    async def unload(self):
        self.server.close()
        await self.server.wait_closed()

    async def reply(self, writer, status, payload):
        body = json.dumps(payload).encode()
        writer.write(f"HTTP/1.0 {status} X\r\nContent-Type: application/json\r\n"
                     f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode() + body)
        await writer.drain()
        writer.close()

    async def watch(self, reader):
        while await reader.read(65536):
            pass
        self.hung_up.set()

    async def handle(self, reader, writer):
        try:
            method, target, headers = await gateway.request_head(reader)
            self.requests.append((method, target, headers, await gateway.request_body(reader, headers)))
            known = headers.get("authorization") == f"Bearer {self.key}" or headers.get("x-api-key") == self.key
            if target == "/health":
                await self.reply(writer, 200, {"loaded": True})
            elif not known:
                await self.reply(writer, 401, {"error": "missing or wrong API key"})
            elif target == "/v1/models":
                await self.reply(writer, 200, {"data": [{"id": "model"}]})
            else:
                writer.write(b"HTTP/1.0 200 OK\r\nContent-Type: text/event-stream\r\nX-Accel-Buffering: no\r\n"
                             b"Cache-Control: no-cache\r\nConnection: close\r\n\r\n")
                await writer.drain()
                watching = asyncio.create_task(self.watch(reader))
                for index in range(EVENTS):
                    await asyncio.sleep(0.1)
                    writer.write(f'data: {{"n": {index}}}\n\n'.encode())
                    await writer.drain()
                watching.cancel()
                writer.close()
        except (OSError, asyncio.IncompleteReadError, gateway.Closed):
            pass  # the gateway closed the connection


class FakeCabinet:
    """The wake endpoint of the cabinet: a scripted answer and a count of calls."""

    def __init__(self):
        self.answer, self.calls = {}, 0

    def __call__(self, config):
        self.calls += 1
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


class GatewayTests(SimpleTestCase):
    def setUp(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        directory.joinpath("strata.key").write_text(KEY + "\n")
        self.config = gateway.Config({
            "LISTEN": "127.0.0.1", "PORT": "0", "ALLOW": "127.0.0.1", "MODEL_WAKE_TOKEN": "t" * 32,
            "CREDENTIALS_DIRECTORY": str(directory), "MODEL": "qwen3.8-flash-next",
        })
        self.cabinet = FakeCabinet()
        self.logs = []
        self.enterContext(patch.object(gateway, "cabinet", self.cabinet))
        self.enterContext(patch.object(gateway, "log", lambda event, **fields: self.logs.append(event)))
        self.enterContext(patch.object(gateway, "POLL", 0.05))

    async def serve(self, loaded=True, key=KEY):
        """The gateway and the model server of its task, both in this loop."""
        self.fake = FakeModel(key)
        self.cabinet.answer = {"state": "running", "attempt": "attempt", "port": self.fake.port, "reason": ""}
        if loaded:
            await self.fake.load()
        listener = await gateway.listen(self.config, gateway.Model(self.config, KEY))
        self.port = listener.sockets[0].getsockname()[1]
        return listener

    async def load_later(self, delay):
        await asyncio.sleep(delay)
        await self.fake.load()

    async def stop(self, listener):
        listener.close()
        await listener.wait_closed()
        if self.fake.server:
            await self.fake.unload()

    def test_request_without_the_key_is_refused_without_a_wake(self):
        async def scenario():
            listener = await self.serve(loaded=False)
            for headers in ({}, {"Authorization": "Bearer " + "x" * 64}, {"x-api-key": KEY + "0"}):
                status, _, body = parsed(await ask(self.port, headers=headers))
                self.assertEqual((status, json.loads(body)["error"]["type"]), (401, "authentication_error"))
            self.assertEqual((self.cabinet.calls, self.logs.count("MODEL_READY")), (0, 0))
            await self.stop(listener)

        asyncio.run(scenario())

    def test_request_waits_for_the_model_to_load(self):
        async def scenario():
            listener = await self.serve(loaded=False)
            asyncio.create_task(self.load_later(0.4))
            started = time.monotonic()
            status, headers, body = parsed(await ask(self.port, body=b'{"prompt":"hi"}'))
            self.assertGreaterEqual(time.monotonic() - started, 0.35)
            self.assertEqual((status, body.count(b"data:")), (200, EVENTS))
            self.assertEqual((headers["content-type"], headers["x-accel-buffering"]), ("text/event-stream", "no"))
            sent = self.fake.requests
            self.assertEqual([target for _, target, _, _ in sent], ["/health", "/v1/models", "/v1/chat/completions"])
            method, _, forwarded, payload = sent[-1]
            self.assertEqual((method, payload), ("POST", b'{"prompt":"hi"}'))
            self.assertEqual(forwarded["authorization"], f"Bearer {KEY}")
            # Ready now: the next request goes straight to the model, without asking the cabinet.
            calls = self.cabinet.calls
            self.assertEqual(parsed(await ask(self.port))[0], 200)
            self.assertEqual((self.cabinet.calls, self.logs.count("MODEL_READY")), (calls, 1))
            await self.stop(listener)

        asyncio.run(scenario())

    def test_parallel_requests_share_one_wake(self):
        async def scenario():
            listener = await self.serve(loaded=False)
            asyncio.create_task(self.load_later(0.3))
            answers = await asyncio.gather(*(ask(self.port) for _ in range(5)))
            self.assertEqual([parsed(answer)[0] for answer in answers], [200] * 5)
            self.assertEqual(self.logs.count("MODEL_READY"), 1)
            await self.stop(listener)

        asyncio.run(scenario())

    def test_sleeping_model_is_woken_again(self):
        async def scenario():
            listener = await self.serve()
            self.assertEqual(parsed(await ask(self.port))[0], 200)
            await self.fake.unload()
            asyncio.create_task(self.load_later(0.2))
            started = time.monotonic()
            self.assertEqual(parsed(await ask(self.port))[0], 200)
            self.assertGreaterEqual(time.monotonic() - started, 0.15)
            self.assertEqual(self.logs.count("MODEL_READY"), 2)
            await self.stop(listener)

        asyncio.run(scenario())

    def test_busy_gpus_answer_503_with_the_cabinet_reason(self):
        async def scenario():
            listener = await self.serve(loaded=False)
            self.cabinet.answer = {"state": "queued", "attempt": None, "port": 21000, "reason": "Ожидает свободные GPU"}
            with patch.object(gateway, "ADMIT_GRACE", 0.2):
                status, headers, body = parsed(await ask(self.port))
            self.assertEqual(status, 503)
            self.assertEqual(headers["Retry-After"], "30")
            self.assertEqual(json.loads(body)["error"]["message"], "Ожидает свободные GPU")
            await self.stop(listener)

        asyncio.run(scenario())

    def test_recently_failed_task_is_not_restarted(self):
        async def scenario():
            listener = await self.serve(loaded=False)
            self.cabinet.answer = {"state": "failed", "reason": "Код 1", "retry_after": 60}
            status, headers, body = parsed(await ask(self.port))
            self.assertEqual((status, headers["Retry-After"], self.cabinet.calls), (503, "60", 1))
            self.assertEqual(json.loads(body)["error"]["message"], "Код 1")
            await self.stop(listener)

        asyncio.run(scenario())

    def test_cabinet_out_of_reach_answers_502(self):
        async def scenario():
            listener = await self.serve(loaded=False)
            self.cabinet.answer = gateway.Refusal(502, "Кабинет недоступен.")
            status, _, body = parsed(await ask(self.port))
            self.assertEqual((status, json.loads(body)["error"]["message"]), (502, "Кабинет недоступен."))
            await self.stop(listener)

        asyncio.run(scenario())

    def test_key_mismatch_with_the_model_server_is_reported(self):
        async def scenario():
            listener = await self.serve(key="o" * 64)
            status, _, body = parsed(await ask(self.port))
            self.assertEqual(status, 500)
            self.assertIn("Ключ шлюза не совпадает", json.loads(body)["error"]["message"])
            await self.stop(listener)

        asyncio.run(scenario())

    def test_peer_outside_the_allow_list_is_closed(self):
        async def scenario():
            listener = await self.serve()
            self.config.allow = frozenset({"192.168.100.1"})
            reader, writer = await asyncio.open_connection("127.0.0.1", self.port)
            writer.write(request())
            await writer.drain()
            try:
                answer = await asyncio.wait_for(reader.read(-1), 5)
            except ConnectionResetError:
                answer = b""  # closed with the request unread
            writer.close()
            self.assertEqual((answer, self.cabinet.calls), (b"", 0))
            await self.stop(listener)

        asyncio.run(scenario())

    def test_stream_arrives_piece_by_piece(self):
        async def scenario():
            listener = await self.serve()
            reader, writer = await asyncio.open_connection("127.0.0.1", self.port)
            writer.write(request())
            await writer.drain()
            await reader.readuntil(b"\r\n\r\n")
            arrivals = []
            while line := await reader.readline():
                if line.startswith(b"data:"):
                    arrivals.append(time.monotonic())
            writer.close()
            self.assertEqual(len(arrivals), EVENTS)
            self.assertGreaterEqual(arrivals[-1] - arrivals[0], 0.15)
            await self.stop(listener)

        asyncio.run(scenario())

    def test_client_leaving_lets_the_server_stop_generating(self):
        async def scenario():
            listener = await self.serve()
            reader, writer = await asyncio.open_connection("127.0.0.1", self.port)
            writer.write(request())
            await writer.drain()
            await reader.readuntil(b"\r\n\r\n")
            await reader.readline()
            writer.close()
            await asyncio.wait_for(self.fake.hung_up.wait(), 2)
            await self.stop(listener)

        asyncio.run(scenario())

    def test_chunked_body_is_accepted(self):
        async def scenario():
            listener = await self.serve()
            raw = (f"POST /v1/chat/completions HTTP/1.1\r\nHost: ai.root-hub.ru\r\nx-api-key: {KEY}\r\n"
                   "Transfer-Encoding: chunked\r\n\r\n").encode() + b'5\r\n{"a":\r\n4\r\n123}\r\n0\r\n\r\n'
            status, _, _ = parsed(await ask(self.port, raw=raw))
            self.assertEqual((status, self.fake.requests[-1][2]["x-api-key"], self.fake.requests[-1][3]),
                             (200, KEY, b'{"a":123}'))
            await self.stop(listener)

        asyncio.run(scenario())

    def test_expect_continue_is_answered_before_the_body(self):
        async def scenario():
            listener = await self.serve()
            raw = (f"POST /v1/chat/completions HTTP/1.1\r\nExpect: 100-continue\r\nAuthorization: Bearer {KEY}\r\n"
                   "Content-Length: 2\r\n\r\n{}").encode()
            answer = await ask(self.port, raw=raw)
            self.assertTrue(answer.startswith(b"HTTP/1.1 100 Continue\r\n\r\nHTTP/1.1 200 OK"), answer[:80])
            await self.stop(listener)

        asyncio.run(scenario())

    def test_oversized_or_unreadable_requests_are_refused(self):
        async def scenario():
            listener = await self.serve()
            with patch.object(gateway, "MAX_BODY", 10):
                status, _, _ = parsed(await ask(self.port, body=b"x" * 20))
            self.assertEqual(status, 413)
            status, _, _ = parsed(await ask(self.port, raw=b"NONSENSE\r\n\r\n"))
            self.assertEqual((status, self.cabinet.calls), (400, 0))
            await self.stop(listener)

        asyncio.run(scenario())


class CabinetClientTests(SimpleTestCase):
    """The wake call itself: what the cabinet's answers and failures turn into."""

    def setUp(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        directory.joinpath("strata.key").write_text(KEY)
        self.config = gateway.Config({
            "MODEL_WAKE_TOKEN": "t" * 32, "MODEL": "qwen3.8-flash-next", "CREDENTIALS_DIRECTORY": str(directory),
        })

    def test_answer_and_model_name(self):
        response = MagicMock(status=200)
        response.read.return_value = b'{"state": "running", "port": 21000}'
        response.__enter__.return_value = response
        with patch.object(gateway, "build_opener", return_value=MagicMock(open=MagicMock(return_value=response))), \
                patch.object(gateway, "Request") as sent:
            self.assertEqual(gateway.cabinet(self.config), {"state": "running", "port": 21000})
        self.assertEqual(json.loads(sent.call_args.args[1]), {"model": "qwen3.8-flash-next"})
        self.assertEqual(sent.call_args.args[2]["Authorization"], "Bearer " + "t" * 32)

    def test_failures_of_the_cabinet(self):
        refusal = HTTPError("https://root-hub.ru/x", 503, "Unavailable", {}, io.BytesIO('{"error": "GPU заняты"}'.encode()))
        denied = HTTPError("https://root-hub.ru/x", 401, "Unauthorized", {}, io.BytesIO(b""))
        odd = MagicMock(status=200)
        odd.read.return_value, odd.__enter__.return_value = b"[]", odd
        for failure, expected in (
            (URLError("down"), (502, "Кабинет недоступен.")),
            (denied, (502, "Кабинет отказал в запуске модели.")),
            (refusal, (503, "GPU заняты")),
            (odd, (502, "Кабинет вернул непонятный ответ.")),
        ):
            with self.subTest(expected=expected):
                opener = MagicMock()
                if isinstance(failure, Exception):
                    opener.open.side_effect = failure
                else:
                    opener.open.return_value = failure
                with patch.object(gateway, "build_opener", return_value=opener):
                    with self.assertRaises(gateway.Refusal) as raised:
                        gateway.cabinet(self.config)
                self.assertEqual((raised.exception.status, raised.exception.message), expected)
                if expected[0] == 503:
                    self.assertEqual(raised.exception.retry_after, 30)

    def test_configuration_is_checked(self):
        self.assertFalse(gateway.Config({}).valid())  # no token and no key file
        self.assertTrue(self.config.valid())
