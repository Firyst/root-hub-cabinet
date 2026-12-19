import asyncio
import io
import json
import socket
import threading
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
            "STATE_DIRECTORY": str(directory / "state"),
        })
        self.cabinet = FakeCabinet()
        self.logs, self.reports = [], []
        self.enterContext(patch.object(gateway, "cabinet", self.cabinet))
        self.enterContext(patch.object(gateway, "report_usage", self.report))
        self.enterContext(patch.object(gateway, "log", lambda event, **fields: self.logs.append(event)))
        self.enterContext(patch.object(gateway, "POLL", 0.05))

    def report(self, config, attempt, seq, requests, busy_seconds, load_seconds):
        """A usage call to the cabinet: it is recorded and accepted."""
        self.reports.append({"attempt": attempt, "seq": seq, "requests": requests,
                             "busy_seconds": busy_seconds, "load_seconds": load_seconds})
        return "ok"

    async def serve(self, loaded=True, key=KEY):
        """The gateway and the model server of its task, both in this loop."""
        self.fake = FakeModel(key)
        self.cabinet.answer = {"state": "running", "attempt": "attempt", "port": self.fake.port, "reason": ""}
        if loaded:
            await self.fake.load()
        self.model = gateway.Model(self.config, KEY)
        listener = await gateway.listen(self.config, self.model)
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

    def test_forwarded_requests_are_measured_as_busy_time(self):
        async def scenario():
            listener = await self.serve()
            self.assertEqual(parsed(await ask(self.port))[0], 200)
            self.assertEqual(self.model.requests, 1)
            self.assertGreater(self.model.busy_seconds(), 0.2)  # the stream of the answer takes 0.3 s
            await self.model.flush()
            self.assertEqual([(item["attempt"], item["seq"], item["requests"]) for item in self.reports],
                             [("attempt", 1, 1)])
            await self.stop(listener)

        asyncio.run(scenario())

    def test_a_health_probe_of_a_client_is_not_the_model_working(self):
        async def scenario():
            listener = await self.serve()
            self.assertEqual(parsed(await ask(self.port, target="/health"))[0], 200)
            await self.model.flush()
            self.assertEqual((self.model.requests, self.model.busy_seconds()), (0, 0))
            self.assertEqual([(item["requests"], item["busy_seconds"]) for item in self.reports], [(0, 0)])
            await self.stop(listener)

        asyncio.run(scenario())

    def test_a_new_attempt_settles_the_work_of_the_previous_one(self):
        async def scenario():
            listener = await self.serve()
            self.assertEqual(parsed(await ask(self.port))[0], 200)
            await self.fake.unload()  # the task of the model ended, the scheduler started another one
            self.cabinet.answer = {"state": "running", "attempt": "second", "port": self.fake.port, "reason": ""}
            asyncio.create_task(self.load_later(0.2))
            self.assertEqual(parsed(await ask(self.port))[0], 200)
            self.assertEqual([(item["attempt"], item["seq"], item["requests"]) for item in self.reports],
                             [("attempt", 1, 1)])
            self.assertEqual(self.model.attempt, "second")
            await self.stop(listener)

        asyncio.run(scenario())


class UsageTests(SimpleTestCase):
    """What the gateway measures itself: merged busy windows, load seconds, and the reports of them."""

    def setUp(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        self.state = directory / "state"
        self.config = gateway.Config({"MODEL_WAKE_TOKEN": "t" * 32, "STATE_DIRECTORY": str(self.state)})
        self.logs, self.reports, self.outcomes = [], [], []
        self.enterContext(patch.object(gateway, "report_usage", self.report))
        self.enterContext(patch.object(gateway, "log", lambda event, **fields: self.logs.append(event)))

    def report(self, config, attempt, seq, requests, busy_seconds, load_seconds):
        self.reports.append({"attempt": attempt, "seq": seq, "requests": requests,
                             "busy_seconds": busy_seconds, "load_seconds": load_seconds})
        return self.outcomes.pop(0) if self.outcomes else "ok"

    def saved(self, **fields):
        self.state.mkdir(parents=True, exist_ok=True)
        self.state.joinpath("usage.json").write_text(json.dumps({"attempt": "old", **fields}))

    def test_parallel_requests_bill_one_merged_window(self):
        async def scenario():
            model = gateway.Model(self.config, KEY)
            model.attempt = "attempt"
            model.add_busy(0.0, 10.0)
            model.add_busy(5.0, 20.0)
            model.add_busy(30.0, 35.0)
            await model.flush()
            self.assertEqual((self.reports[-1]["busy_seconds"], self.reports[-1]["requests"]), (25, 3))
            model.add_busy(20.0, 27.0)  # the merged window grows: only its new part bills again
            await model.flush()
            self.assertEqual(self.reports[-1]["busy_seconds"], 7)
            model.add_busy(1.0, 3.0)  # time inside a window the cabinet has already billed
            await model.flush()
            self.assertEqual(self.reports[-1]["busy_seconds"], 0)
            self.assertEqual([item["seq"] for item in self.reports], [1, 2, 3])

        asyncio.run(scenario())

    def test_load_seconds_bill_in_full(self):
        async def scenario():
            model = gateway.Model(self.config, KEY)
            model.attempt = "attempt"
            model.load = 12.9
            await model.flush()
            self.assertEqual(self.reports[-1]["load_seconds"], 12)
            model.load += 0.5  # the part of a second the cabinet has not been paid for yet
            await model.flush()
            self.assertEqual(self.reports[-1]["load_seconds"], 1)

        asyncio.run(scenario())

    def test_a_cabinet_that_does_not_answer_keeps_the_measurement(self):
        async def scenario():
            model = gateway.Model(self.config, KEY)
            model.attempt = "attempt"
            model.add_busy(0.0, 9.0)
            self.outcomes.append("retry")
            await model.flush()
            self.assertEqual(self.reports[-1]["busy_seconds"], 9)
            self.assertEqual(json.loads(self.state.joinpath("usage.json").read_text())["seq"], 0)
            await model.flush()  # the same numbered report is offered again
            self.assertEqual([(item["seq"], item["busy_seconds"]) for item in self.reports], [(1, 9), (1, 9)])
            self.assertEqual(model.attempt, "attempt")

        asyncio.run(scenario())

    def test_a_report_cancelled_on_the_way_bills_once(self):
        async def scenario():
            model = gateway.Model(self.config, KEY)
            model.attempt = "attempt"
            model.add_busy(0.0, 9.0)
            arrived, release = threading.Event(), threading.Event()

            def report(config, attempt, seq, requests, busy_seconds, load_seconds):
                self.reports.append({"attempt": attempt, "seq": seq, "requests": requests,
                                     "busy_seconds": busy_seconds, "load_seconds": load_seconds})
                arrived.set()
                release.wait(5)  # the gateway is stopped while the cabinet still takes the report
                return "ok"

            with patch.object(gateway, "report_usage", report):
                task = asyncio.create_task(model.flush())
                while not arrived.is_set():
                    await asyncio.sleep(0.01)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
                release.set()
            self.assertEqual(model.seq, 0)
            await model.flush()  # the window is offered again under the number the cabinet deduplicates by
            self.assertEqual([(item["seq"], item["busy_seconds"]) for item in self.reports], [(1, 9), (1, 9)])

        asyncio.run(scenario())

    def test_a_finished_attempt_stops_the_reports(self):
        async def scenario():
            model = gateway.Model(self.config, KEY)
            model.attempt = "attempt"
            model.add_busy(0.0, 9.0)
            self.outcomes.append("drop")
            await model.flush()
            self.assertEqual((model.attempt, model.seq, model.requests), (None, 0, 0))
            self.assertEqual(self.logs, ["USAGE_DROP"])
            self.assertFalse(self.state.joinpath("usage.json").exists())
            await model.flush()  # nothing is measured and nothing is reported any more
            self.assertEqual(len(self.reports), 1)

        asyncio.run(scenario())

    def test_a_restart_reports_what_the_previous_process_measured(self):
        async def scenario():
            self.saved(seq=3, reported=5.0, intervals=[[0.0, 12.0]], requests=2, load=1.0)
            model = gateway.Model(self.config, KEY)
            await model.switch("new")
            self.assertEqual(self.reports, [{"attempt": "old", "seq": 4, "requests": 2,
                                             "busy_seconds": 7, "load_seconds": 1}])
            self.assertEqual((model.attempt, model.seq, model.busy_seconds()), ("new", 0, 0))
            self.assertFalse(self.state.joinpath("usage.json").exists())

        asyncio.run(scenario())

    def test_a_settled_window_waits_for_an_unreachable_cabinet(self):
        async def scenario():
            self.saved(seq=2, reported=0.0, intervals=[[0.0, 9.0]], requests=1, load=0.0)
            self.outcomes.append("retry")
            model = gateway.Model(self.config, KEY)
            await model.switch("new")
            self.assertEqual(self.reports[-1]["busy_seconds"], 9)
            self.assertEqual(json.loads(self.state.joinpath("usage.json").read_text())["attempt"], "old")
            self.outcomes.append("ok")
            await model.switch("new")  # the same numbered window is offered again
            self.assertEqual([item["seq"] for item in self.reports], [3, 3])
            self.assertFalse(self.state.joinpath("usage.json").exists())

        asyncio.run(scenario())

    def test_a_restart_in_the_middle_of_an_attempt_continues_its_numbering(self):
        async def scenario():
            self.saved(attempt="attempt", seq=4, reported=10.0, intervals=[[0.0, 15.0]], requests=1, load=0.0)
            model = gateway.Model(self.config, KEY)
            await model.switch("attempt")
            self.assertEqual((model.seq, model.reported, model.requests), (4, 10.0, 1))
            await model.flush()
            self.assertEqual([(item["seq"], item["busy_seconds"]) for item in self.reports], [(5, 5)])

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

    def test_usage_calls_of_the_gateway(self):
        def opener(code):
            return MagicMock(open=MagicMock(side_effect=HTTPError("https://root-hub.ru/x", code, "x", {}, io.BytesIO(b""))))

        for code, expected in ((404, "retry"), (410, "drop"), (400, "drop"), (503, "retry")):
            with self.subTest(code=code), patch.object(gateway, "build_opener", return_value=opener(code)):
                self.assertEqual(gateway.report_usage(self.config, "attempt", 1, 2, 30, 4), expected)
        accepted = MagicMock(status=200)
        accepted.read.return_value, accepted.__enter__.return_value = b'{"ok": true}', accepted
        with patch.object(gateway, "build_opener", return_value=MagicMock(open=MagicMock(return_value=accepted))):
            self.assertEqual(gateway.report_usage(self.config, "attempt", 1, 2, 30, 4), "ok")

    def test_configuration_is_checked(self):
        self.assertFalse(gateway.Config({}).valid())  # no token and no key file
        self.assertTrue(self.config.valid())
