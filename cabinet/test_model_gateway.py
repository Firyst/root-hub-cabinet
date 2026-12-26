import asyncio
import hashlib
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
PERSONAL = "rh-" + "p" * 48  # a user's personal key, as the cabinet issues it
DIGEST = hashlib.sha256(PERSONAL.encode()).hexdigest()
EVENTS = 3  # pieces of one streamed answer, 0.1 s apart
USERS = [{"user": 7, "requests": 2, "busy_seconds": 30}]  # a report's split of the busy time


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
        self.answer, self.calls, self.users = {}, 0, []

    def __call__(self, config, user=None):
        self.calls += 1
        self.users.append(user)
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
        self.keys, self.key_fetches = {}, 0  # the personal keys the cabinet lists
        self.logs, self.reports = [], []
        self.enterContext(patch.object(gateway, "cabinet", self.cabinet))
        self.enterContext(patch.object(gateway, "fetch_keys", self.fetch_keys))
        self.enterContext(patch.object(gateway, "report_usage", self.report))
        self.enterContext(patch.object(gateway, "log", lambda event, **fields: self.logs.append((event, fields))))
        self.enterContext(patch.object(gateway, "POLL", 0.05))

    def fetch_keys(self, config):
        self.key_fetches += 1
        return self.keys

    def report(self, config, attempt, seq, requests, busy_seconds, load_seconds, users):
        """A usage call to the cabinet: it is recorded and accepted."""
        self.reports.append({"attempt": attempt, "seq": seq, "requests": requests,
                             "busy_seconds": busy_seconds, "load_seconds": load_seconds, "users": users})
        return "ok"

    def events(self, name):
        return [fields for event, fields in self.logs if event == name]

    def count(self, event):
        return sum(1 for name, _ in self.logs if name == event)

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
            self.assertEqual((self.cabinet.calls, self.count("MODEL_READY")), (0, 0))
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
            self.assertEqual(set(self.cabinet.users), {None})  # the server's own key wakes for nobody in particular
            # Ready now: the next request goes straight to the model, without asking the cabinet.
            calls = self.cabinet.calls
            self.assertEqual(parsed(await ask(self.port))[0], 200)
            self.assertEqual((self.cabinet.calls, self.count("MODEL_READY")), (calls, 1))
            await self.stop(listener)

        asyncio.run(scenario())

    def test_parallel_requests_share_one_wake(self):
        async def scenario():
            listener = await self.serve(loaded=False)
            asyncio.create_task(self.load_later(0.3))
            answers = await asyncio.gather(*(ask(self.port) for _ in range(5)))
            self.assertEqual([parsed(answer)[0] for answer in answers], [200] * 5)
            self.assertEqual(self.count("MODEL_READY"), 1)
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
            self.assertEqual(self.count("MODEL_READY"), 2)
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

    def test_a_personal_key_reaches_the_server_as_its_own_key(self):
        async def scenario():
            self.keys[DIGEST] = (7, "alice", True)
            listener = await self.serve(loaded=False)
            asyncio.create_task(self.load_later(0.2))
            status, _, body = parsed(await ask(self.port, headers={"Authorization": f"Bearer {PERSONAL}"}))
            self.assertEqual((status, body.count(b"data:")), (200, EVENTS))
            self.assertEqual(self.fake.requests[-1][2]["authorization"], f"Bearer {KEY}")
            self.assertEqual(self.events("REQUEST")[-1]["user"], "alice")
            await self.model.flush()
            self.assertEqual([(item["user"], item["requests"]) for item in self.reports[-1]["users"]], [(7, 1)])
            await self.stop(listener)

        asyncio.run(scenario())

    def test_a_personal_key_stays_in_the_header_it_came_and_no_other_credential_passes(self):
        async def scenario():
            self.keys[DIGEST] = (7, "alice", True)
            listener = await self.serve()
            self.assertEqual(parsed(await ask(self.port, headers={"x-api-key": PERSONAL}))[0], 200)
            forwarded = self.fake.requests[-1][2]
            self.assertEqual((forwarded["x-api-key"], "authorization" in forwarded), (KEY, False))
            self.assertEqual(parsed(await ask(
                self.port, headers={"Authorization": f"Bearer {PERSONAL}", "x-api-key": "another-secret"}))[0], 200)
            forwarded = self.fake.requests[-1][2]
            self.assertEqual((forwarded["authorization"], "x-api-key" in forwarded), (f"Bearer {KEY}", False))
            await self.stop(listener)

        asyncio.run(scenario())

    def test_an_unknown_key_is_refused_without_a_wake(self):
        async def scenario():
            listener = await self.serve(loaded=False)
            status, _, body = parsed(await ask(self.port, headers={"Authorization": "Bearer " + "u" * 60}))
            self.assertEqual((status, json.loads(body)["error"]["type"]), (401, "authentication_error"))
            self.assertEqual((self.cabinet.calls, self.key_fetches), (0, 1))  # the list is asked for once
            await self.stop(listener)

        asyncio.run(scenario())

    def test_a_key_issued_a_moment_ago_is_found_by_the_next_request(self):
        async def scenario():
            listener = await self.serve()
            personal = {"Authorization": f"Bearer {PERSONAL}"}
            self.assertEqual(parsed(await ask(self.port, headers=personal))[0], 401)
            self.keys[DIGEST] = (7, "alice", True)  # the user issued the key in the cabinet
            self.model.keys_at = 0.0  # the list the gateway has is older than the grace period
            self.assertEqual(parsed(await ask(self.port, headers=personal))[0], 200)
            self.assertEqual(parsed(await ask(self.port, headers={"Authorization": "Bearer " + "u" * 60}))[0], 401)
            self.assertEqual(self.key_fetches, 2)  # a fresh list is not asked for again at once
            await self.stop(listener)

        asyncio.run(scenario())

    def test_a_user_without_gpu_hours_is_refused(self):
        async def scenario():
            self.keys[DIGEST] = (7, "alice", False)
            listener = await self.serve(loaded=False)
            status, _, body = parsed(await ask(self.port, headers={"Authorization": f"Bearer {PERSONAL}"}))
            self.assertEqual((status, json.loads(body)["error"]["type"]), (402, "insufficient_quota"))
            self.assertEqual(self.cabinet.calls, 0)
            await self.stop(listener)

        asyncio.run(scenario())

    def test_the_wake_is_asked_for_the_user_of_the_request_that_started_it(self):
        async def scenario():
            self.keys[DIGEST] = (7, "alice", True)
            listener = await self.serve(loaded=False)
            asyncio.create_task(self.load_later(0.2))
            first = asyncio.create_task(ask(self.port, headers={"Authorization": f"Bearer {PERSONAL}"}))
            while not self.cabinet.calls:
                await asyncio.sleep(0.01)
            self.assertEqual(parsed(await ask(self.port))[0], 200)
            self.assertEqual((await first).count(b"data:"), EVENTS)
            self.assertEqual(set(self.cabinet.users), {7})  # one wake for both: the load bills to who asked first
            await self.stop(listener)

        asyncio.run(scenario())

    def test_the_keys_are_asked_for_while_the_gateway_runs(self):
        async def scenario():
            model = gateway.Model(self.config, KEY)
            with patch.object(gateway, "REPORT_SECONDS", 0.05):
                housekeeping = asyncio.create_task(gateway.maintain(model))
                await asyncio.sleep(0.12)
                housekeeping.cancel()
            self.assertGreaterEqual(self.key_fetches, 2)  # also while the model is asleep

        asyncio.run(scenario())

    def test_an_unreachable_cabinet_leaves_the_keys_the_gateway_has(self):
        async def scenario():
            model = gateway.Model(self.config, KEY)
            model.keys = {DIGEST: (7, "alice", True)}
            with patch.object(gateway, "fetch_keys", lambda config: None):
                await model.refresh_keys()
                await model.refresh_keys()
            self.assertEqual(model.keys, {DIGEST: (7, "alice", True)})
            self.assertEqual(self.logs, [("KEYS_UNAVAILABLE", {})])  # the outage is reported once
            model.keys_at = 0.0
            await model.refresh_keys()
            self.assertEqual(model.keys, {})  # the cabinet is back: its list replaces the old one

        asyncio.run(scenario())


class UsageTests(SimpleTestCase):
    """What the gateway measures itself: busy windows per user, load seconds, and the reports of them."""

    def setUp(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        self.state = directory / "state"
        self.config = gateway.Config({"MODEL_WAKE_TOKEN": "t" * 32, "STATE_DIRECTORY": str(self.state)})
        self.logs, self.reports, self.outcomes = [], [], []
        self.enterContext(patch.object(gateway, "report_usage", self.report))
        self.enterContext(patch.object(gateway, "log", lambda event, **fields: self.logs.append(event)))

    def report(self, config, attempt, seq, requests, busy_seconds, load_seconds, users):
        self.reports.append({"attempt": attempt, "seq": seq, "requests": requests,
                             "busy_seconds": busy_seconds, "load_seconds": load_seconds, "users": users})
        return self.outcomes.pop(0) if self.outcomes else "ok"

    def saved(self, **fields):
        self.state.mkdir(parents=True, exist_ok=True)
        self.state.joinpath("usage.json").write_text(json.dumps({"attempt": "old", **fields}))

    def shares(self):
        """(user, requests, busy seconds) of the last report's split; None is the server's own key."""
        return [(item["user"], item["requests"], item["busy_seconds"]) for item in self.reports[-1]["users"]]

    def test_parallel_requests_bill_one_merged_window(self):
        async def scenario():
            model = gateway.Model(self.config, KEY)
            model.attempt = "attempt"
            model.add_busy(None, 0.0, 10.0)
            model.add_busy(None, 5.0, 20.0)
            model.add_busy(None, 30.0, 35.0)
            await model.flush()
            self.assertEqual((self.reports[-1]["busy_seconds"], self.reports[-1]["requests"]), (25, 3))
            self.assertEqual(self.shares(), [(None, 3, 25)])
            model.add_busy(None, 20.0, 27.0)  # the merged window grows: only its new part bills again
            await model.flush()
            self.assertEqual((self.reports[-1]["busy_seconds"], self.shares()), (7, [(None, 1, 7)]))
            model.add_busy(None, 1.0, 3.0)  # time inside a window the cabinet has already billed
            await model.flush()
            self.assertEqual(self.reports[-1]["busy_seconds"], 0)
            self.assertEqual(self.shares(), [(None, 1, 0)])  # the request is still counted
            self.assertEqual([item["seq"] for item in self.reports], [1, 2, 3])

        asyncio.run(scenario())

    def test_each_user_pays_for_their_own_windows(self):
        async def scenario():
            model = gateway.Model(self.config, KEY)
            model.attempt = "attempt"
            model.add_busy(7, 0.0, 10.0)
            model.add_busy(8, 5.0, 20.0)
            model.add_busy(7, 8.0, 30.0)  # this user's second request overlaps the first: one window
            await model.flush()
            self.assertEqual(self.reports[-1]["busy_seconds"], 30)  # the union says when the cards were busy
            self.assertEqual(self.shares(), [(7, 2, 30), (8, 1, 15)])  # and each user pays for their own time
            self.assertEqual(json.loads(self.state.joinpath("usage.json").read_text())["windows"], {
                "7": [[0.0, 30.0]], "8": [[5.0, 20.0]]})

        asyncio.run(scenario())

    def test_a_report_takes_so_many_users_and_the_rest_wait_for_the_next_one(self):
        async def scenario():
            model = gateway.Model(self.config, KEY)
            model.attempt = "attempt"
            for user in range(gateway.MAX_REPORT_USERS + 6):
                model.add_busy(user + 1, 0.0, 5.0)
            await model.flush()
            self.assertEqual(len(self.reports[-1]["users"]), gateway.MAX_REPORT_USERS)
            await model.flush()
            self.assertEqual((self.reports[-1]["seq"], len(self.reports[-1]["users"])), (2, 6))
            await model.flush()  # nothing is left to report
            self.assertEqual(len(self.reports), 2)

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
            model.add_busy(None, 0.0, 9.0)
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
            model.add_busy(None, 0.0, 9.0)
            arrived, release = threading.Event(), threading.Event()

            def report(config, attempt, seq, requests, busy_seconds, load_seconds, users):
                self.reports.append({"attempt": attempt, "seq": seq, "requests": requests,
                                     "busy_seconds": busy_seconds, "load_seconds": load_seconds, "users": users})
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
            model.add_busy(None, 0.0, 9.0)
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
            self.saved(seq=3, load=1.0, windows={"": [[0.0, 12.0]]}, counts={"": 2}, accepted={"": 5.0}, taken=5.0)
            model = gateway.Model(self.config, KEY)
            await model.switch("new")
            self.assertEqual(self.reports, [{"attempt": "old", "seq": 4, "requests": 2, "busy_seconds": 7,
                                            "load_seconds": 1, "users": [{"user": None, "requests": 2, "busy_seconds": 7}]}])
            self.assertEqual((model.attempt, model.seq, model.busy_seconds()), ("new", 0, 0))
            self.assertFalse(self.state.joinpath("usage.json").exists())

        asyncio.run(scenario())

    def test_a_saved_ledger_is_settled_per_user(self):
        async def scenario():
            self.saved(seq=5, windows={"7": [[0.0, 10.0]], "9": [[20.0, 25.0]]}, counts={"7": 1, "9": 2},
                       accepted={"7": 4.0, "9": 0.0}, taken=9.0)
            model = gateway.Model(self.config, KEY)
            await model.switch("new")
            self.assertEqual((self.reports[-1]["busy_seconds"], self.shares()), (6, [(7, 1, 6), (9, 2, 5)]))

        asyncio.run(scenario())

    def test_a_state_of_an_older_gateway_bills_the_owner(self):
        async def scenario():
            self.saved(seq=2, reported=0.0, intervals=[[0.0, 9.0]], requests=1, load=0.0)  # no users in it
            model = gateway.Model(self.config, KEY)
            await model.switch("new")
            self.assertEqual((self.reports[-1]["busy_seconds"], self.shares()), (9, [(None, 1, 9)]))
            self.assertFalse(self.state.joinpath("usage.json").exists())

        asyncio.run(scenario())

    def test_a_settled_window_waits_for_an_unreachable_cabinet(self):
        async def scenario():
            self.saved(seq=2, windows={"7": [[0.0, 9.0]]}, counts={"7": 1}, accepted={"7": 0.0}, taken=0.0)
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
            self.saved(attempt="attempt", seq=4, windows={"7": [[0.0, 15.0]]}, counts={"7": 1},
                       accepted={"7": 10.0}, taken=10.0)
            model = gateway.Model(self.config, KEY)
            await model.switch("attempt")
            self.assertEqual((model.seq, model.ledger.taken, model.requests), (4, 10.0, 1))
            await model.flush()
            self.assertEqual([(item["seq"], item["busy_seconds"]) for item in self.reports], [(5, 5)])
            self.assertEqual(self.shares(), [(7, 1, 5)])

        asyncio.run(scenario())

    def test_an_unreadable_state_bills_nobody_and_still_numbers_the_reports(self):
        async def scenario():
            self.state.mkdir(parents=True, exist_ok=True)
            self.state.joinpath("usage.json").write_text(json.dumps({"attempt": "old", "seq": "x", "windows": 5}))
            model = gateway.Model(self.config, KEY)
            await model.switch("new")  # nothing can be made of the file: it is dropped, not retried
            self.assertEqual((self.reports[-1]["busy_seconds"], model.seq), (0, 0))
            self.assertFalse(self.state.joinpath("usage.json").exists())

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
                self.assertEqual(gateway.report_usage(self.config, "attempt", 1, 2, 30, 4, USERS), expected)
        accepted = MagicMock(status=200)
        accepted.read.return_value, accepted.__enter__.return_value = b'{"ok": true}', accepted
        with patch.object(gateway, "build_opener", return_value=MagicMock(open=MagicMock(return_value=accepted))), \
                patch.object(gateway, "Request") as sent:
            self.assertEqual(gateway.report_usage(self.config, "attempt", 1, 2, 30, 4, USERS), "ok")
        self.assertEqual(json.loads(sent.call_args.args[1]), {
            "attempt": "attempt", "seq": 1, "requests": 2, "busy_seconds": 30, "load_seconds": 4, "users": USERS})

    def test_the_wake_names_the_user_of_the_key(self):
        response = MagicMock(status=200)
        response.read.return_value, response.__enter__.return_value = b'{"state": "running"}', response
        with patch.object(gateway, "build_opener", return_value=MagicMock(open=MagicMock(return_value=response))), \
                patch.object(gateway, "Request") as sent:
            gateway.cabinet(self.config, 7)
            gateway.cabinet(self.config)
        self.assertEqual(json.loads(sent.call_args_list[0].args[1]), {"model": "qwen3.8-flash-next", "user": 7})
        self.assertEqual(json.loads(sent.call_args_list[1].args[1]), {"model": "qwen3.8-flash-next"})

    def test_a_user_without_gpu_hours_is_told_so_by_the_cabinets_reason(self):
        spent = HTTPError("https://root-hub.ru/x", 402, "x", {}, io.BytesIO('{"error": "Исчерпаны GPU-часы месяца."}'.encode()))
        unexplained = HTTPError("https://root-hub.ru/x", 402, "x", {}, io.BytesIO(b""))
        for failure, expected in ((spent, (402, "insufficient_quota", "Исчерпаны GPU-часы месяца.")),
                                  (unexplained, (502, "server_error", "Кабинет отказал в запуске модели."))):
            with self.subTest(expected=expected), patch.object(
                    gateway, "build_opener", return_value=MagicMock(open=MagicMock(side_effect=failure))):
                with self.assertRaises(gateway.Refusal) as raised:
                    gateway.cabinet(self.config, 7)
            self.assertEqual((raised.exception.status, raised.exception.kind, raised.exception.message), expected)

    def test_the_key_list_of_the_cabinet(self):
        listed = MagicMock(status=200)
        listed.read.return_value = json.dumps({"keys": [
            {"digest": DIGEST, "user": 7, "name": "alice", "allowed": True},
            {"digest": "not-a-digest", "user": 8, "name": "bob", "allowed": True},
            {"digest": "f" * 64, "user": 0, "name": "zero", "allowed": True},
            {"digest": "e" * 64, "user": 9, "name": "carol", "allowed": "yes"},
            "junk",
        ]}).encode()
        listed.__enter__.return_value = listed
        with patch.object(gateway, "build_opener", return_value=MagicMock(open=MagicMock(return_value=listed))), \
                patch.object(gateway, "Request") as sent:
            self.assertEqual(gateway.fetch_keys(self.config), {DIGEST: (7, "alice", True)})  # unusable rows are left out
        self.assertEqual(sent.call_args.kwargs["headers"]["Authorization"], "Bearer " + "t" * 32)  # the wake token
        for failure in (URLError("down"), HTTPError("https://root-hub.ru/x", 404, "x", {}, io.BytesIO(b""))):
            with self.subTest(failure=failure), patch.object(
                    gateway, "build_opener", return_value=MagicMock(open=MagicMock(side_effect=failure))):
                self.assertIsNone(gateway.fetch_keys(self.config))

    def test_configuration_is_checked(self):
        self.assertFalse(gateway.Config({}).valid())  # no token and no key file
        self.assertTrue(self.config.valid())


class MultiModelGatewayTests(SimpleTestCase):
    async def test_model_selection_wake_and_separate_credentials(self):
        with TemporaryDirectory() as directory:
            path = Path(directory)
            (path / "strata.key").write_text(KEY)
            mistral_key = "m" * 64
            (path / "mistral.key").write_text(mistral_key)
            config = gateway.Config({
                "LISTEN": "127.0.0.1", "PORT": "0", "ALLOW": "127.0.0.1",
                "CREDENTIALS_DIRECTORY": directory, "STATE_DIRECTORY": directory,
                "MODEL_WAKE_TOKEN": "t" * 32, "MODEL": "mistral-5-nano",
                "MODELS": json.dumps({
                    "mistral-5-nano": {"credential": "mistral.key", "aliases": ["Mistral-Full"]},
                    "qwen3.8-flash-next": {"credential": "strata.key"},
                }),
            })
            router = gateway.ModelRouter(config)
            mistral, qwen = FakeModel(mistral_key), FakeModel()
            await mistral.load()
            await qwen.load()
            for model in router.models.values():
                model.keys = {DIGEST: (7, "alice", True)}
                model.keys_at = time.monotonic()
            server = await gateway.listen(config, router)
            port = server.sockets[0].getsockname()[1]
            wakes = []

            def wake(item, user):
                wakes.append((item.model, user))
                model = mistral if item.model == "mistral-5-nano" else qwen
                return {"state": "running", "attempt": item.model + "-attempt", "port": model.port}

            try:
                with patch.object(gateway, "cabinet", side_effect=wake):
                    headers = {"Authorization": f"Bearer {PERSONAL}"}
                    raw = f"GET /v1/models HTTP/1.1\r\nAuthorization: Bearer {PERSONAL}\r\n\r\n".encode()
                    status, _, body = parsed(await ask(port, raw=raw))
                    self.assertEqual(status, 200)
                    self.assertEqual([item["id"] for item in json.loads(body)["data"]], ["mistral-5-nano", "qwen3.8-flash-next"])
                    self.assertEqual(wakes, [])
                    self.assertEqual(parsed(await ask(port, headers=headers))[0], 200)
                    self.assertEqual(parsed(await ask(port, headers=headers, body=b'{"model":"qwen3.8-flash-next"}'))[0], 200)
                    self.assertEqual(parsed(await ask(port, headers=headers, body=b'{"model":"Mistral-Full"}'))[0], 200)
                    self.assertEqual(parsed(await ask(port, headers=headers, body=b'{"model":"unknown"}'))[0], 400)
                    self.assertEqual(wakes, [("mistral-5-nano", 7), ("qwen3.8-flash-next", 7)])
                    self.assertEqual(mistral.requests[-1][2]["authorization"], f"Bearer {mistral_key}")
                    self.assertEqual(qwen.requests[-1][2]["authorization"], f"Bearer {KEY}")
                    self.assertNotEqual(router.models["mistral-5-nano"].config.state_file, router.models["qwen3.8-flash-next"].config.state_file)
            finally:
                server.close()
                await server.wait_closed()
                await mistral.unload()
                await qwen.unload()

    async def test_usage_drop_resets_ready_and_reattaches_same_port(self):
        with TemporaryDirectory() as directory:
            path = Path(directory)
            (path / "strata.key").write_text(KEY)
            config = gateway.Config({
                "LISTEN": "127.0.0.1", "PORT": "0", "ALLOW": "127.0.0.1",
                "CREDENTIALS_DIRECTORY": directory, "STATE_DIRECTORY": directory,
                "MODEL_WAKE_TOKEN": "t" * 32, "MODEL": "mistral-5-nano",
                "MODELS": json.dumps({"mistral-5-nano": {"credential": "strata.key"}}),
            })
            router = gateway.ModelRouter(config)
            model = router.models["mistral-5-nano"]
            fake = FakeModel()
            await fake.load()
            model.keys = {DIGEST: (7, "alice", True)}
            model.keys_at = time.monotonic()
            server = await gateway.listen(config, router)
            port = server.sockets[0].getsockname()[1]
            attempts = iter(["attempt-old", "attempt-new"])
            wakes = []

            def wake(item, user):
                aid = next(attempts)
                wakes.append((aid, user))
                return {"state": "running", "attempt": aid, "port": fake.port}

            try:
                with patch.object(gateway, "cabinet", side_effect=wake):
                    headers = {"Authorization": f"Bearer {PERSONAL}"}
                    self.assertEqual(parsed(await ask(port, headers=headers))[0], 200)
                    self.assertEqual(model.attempt, "attempt-old")
                    self.assertTrue(model.ready)

                    # Cabinet drops usage for the ended attempt; new session stays on the same port.
                    with patch.object(gateway, "report_usage", return_value="drop"):
                        await model.flush()
                    self.assertFalse(model.ready)
                    self.assertIsNone(model.attempt)
                    self.assertIsNone(model.port)

                    # Next request must re-wake to attach to the new attempt ID instead of reusing the port blindly.
                    self.assertEqual(parsed(await ask(port, headers=headers))[0], 200)
                    self.assertEqual(model.attempt, "attempt-new")
                    self.assertTrue(model.ready)
                    self.assertEqual(wakes, [("attempt-old", 7), ("attempt-new", 7)])
            finally:
                server.close()
                await server.wait_closed()
                await fake.unload()
