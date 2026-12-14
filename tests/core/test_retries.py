"""Retry behavior at the SDK library and caller boundaries."""

import json
import os
import secrets
import subprocess
import sys
from pathlib import Path

import pytest

from livetxt.core import TurnError, run_turn
from livetxt.core.api import Responses

ROOT = Path(__file__).resolve().parents[2]
WORKER = ROOT / "worker.py"


def test_shared_cache_and_response_ownership():
    cache = Responses()
    request = {"conversation": "shared", "id": "one", "input": "add 2"}
    key = secrets.token_bytes(32)
    first = run_turn(WORKER, request, key=key, cache=cache)
    original = json.loads(json.dumps(first))
    first["messages"].clear()
    first["events"].clear()
    assert first["state"] == original["state"]
    first["state"]["memory"].clear()
    retry = run_turn(WORKER, dict(request, state=None), key=key, cache=cache)
    assert retry == original
    retry["messages"].clear()
    assert run_turn(WORKER, request, key=key, cache=cache) == original
    other = secrets.token_bytes(32)
    second = run_turn(WORKER, request, key=other, cache=cache)
    assert second["state"]["signature"] != original["state"]["signature"]
    with pytest.raises(TurnError) as error:
        run_turn(WORKER, dict(request, state=second["state"]), key=key)
    assert error.value.status == 409
    replay = run_turn(WORKER, dict(request, state=original["state"]), key=key)
    replay["messages"].clear()
    assert replay["state"]["result"]["messages"]
    replay["state"].clear()
    assert original["state"]["memory"]
    with pytest.raises(TurnError) as mismatch:
        run_turn(WORKER, request, key=key, cache=cache, model_factory=WORKER)
    assert mismatch.value.status == 409


def test_caller_process_loss_concurrent_delivery_and_old_retries(tmp_path):
    # A separate caller interpreter for each attempt, including both duplicates.
    code = """
import json, os, sys
from durable_caller import submit
from livetxt.core import TurnError
try:
    result = submit(sys.argv[1], sys.argv[2], 'thread', sys.argv[3], sys.argv[4],
                    worker=sys.argv[5], key=os.environ['TEST_KEY'].encode())
    if sys.argv[6] == "drop":
        os._exit(75)
    print(json.dumps(result))
except TurnError as exc:
    print(json.dumps(exc.status))
"""
    env = dict(os.environ, TEST_KEY=secrets.token_hex(32))
    worker = tmp_path / "worker.py"
    worker.write_text(
        WORKER.read_text().replace(
            "context.userdata.count += amount",
            """with open("calls", "a") as log:
            log.write(str(amount) + "\\n")
        context.userdata.count += amount""",
        )
    )

    def start(user, rid, text, mode="send"):
        return subprocess.Popen(
            [
                sys.executable,
                "-c",
                code,
                str(tmp_path),
                user,
                rid,
                text,
                str(worker),
                mode,
            ],
            cwd=ROOT / "examples",
            env=env,
            stdout=subprocess.PIPE,
            text=True,
        )

    def result(proc):
        stdout, _ = proc.communicate(timeout=140)
        assert proc.returncode == 0
        return json.loads(stdout)

    a, duplicate, b = map(
        result,
        [
            start("a", "1", "add 2"),
            start("a", "1", "add 2"),
            start("b", "1", "add 9"),
        ],
    )
    assert a == duplicate
    assert a["messages"][-1] == "Result 2"
    assert b["messages"][-1] == "Result 9"
    assert result(start("a", "2", "fail")) == 500
    assert result(start("a", "2", "add 3"))["messages"] == ["Result 5"]
    assert result(start("a", "1", "add 2")) == a
    assert result(start("a", "1", "add 7")) == 409
    lost = start("a", "3", "add 4", "drop")
    assert lost.communicate(timeout=140)[0] == "" and lost.returncode == 75
    assert result(start("a", "3", "add 4"))["messages"] == ["Result 9"]
    assert sorted((tmp_path / "calls").read_text().splitlines()) == ["2", "3", "4", "9"]


def test_inflight_retries_share_failure_and_release_capacity(monkeypatch):
    import threading
    from concurrent.futures import Future, ThreadPoolExecutor
    from livetxt.core import api

    waiting = threading.Event()
    active = threading.Barrier(3)
    release = threading.Event()

    class ObservedFuture(Future):
        def result(self, *args, **kwargs):
            if not self.done():
                waiting.set()
            return super().result(*args, **kwargs)

    monkeypatch.setattr(api, "Future", ObservedFuture)
    cache = Responses(max_workers=2)

    def failing():
        active.wait(5)
        assert release.wait(5)
        return 500, {"error": "failed"}

    def success():
        return 200, {"messages": ["later"]}

    with ThreadPoolExecutor(4) as pool:
        # Both keys collided in the previous table of 32 striped locks.
        a, b = (pool.submit(cache.call, k, "same", failing) for k in (0, 32))
        active.wait(5)
        try:
            dup = pool.submit(cache.call, 0, "same", success)
            assert waiting.wait(5)
            assert cache.call(0, "changed", success)[0] == 409
            third = pool.submit(cache.call, 2, "other", success)
            assert not third.done()
        finally:
            release.set()
        assert a.result() == b.result() == dup.result() == (500, {"error": "failed"})
        assert third.result() == success()
    assert cache.call(0, "same", success) == success()


def test_asgi_configuration_and_invalid_requests(tmp_path):
    import asyncio
    import httpx
    from livetxt.core.http import application

    key = secrets.token_bytes(32)
    with pytest.raises(ValueError):
        application(WORKER, b"short")
    with pytest.raises(ValueError):
        application(WORKER, key, "")
    with pytest.raises(ValueError):
        application(WORKER, key, max_workers=0)

    async def exercise():
        app = application(tmp_path / "missing.py", key, "token")
        # An ASGI server can omit body on a final empty http.request.
        sent = []

        async def send(message):
            sent.append(message)

        async def receive():
            return {"type": "http.request"}

        await app(
            {
                "type": "http",
                "path": "/v1/run",
                "method": "POST",
                "headers": [(b"authorization", b"Bearer token")],
            },
            receive,
            send,
        )
        assert sent[0]["status"] == 400
        assert set(json.loads(sent[1]["body"])) == {"error"}
        auth = ("Authorization", "Bearer token")
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost"
        ) as client:
            for payload, headers, expected in (
                (b"{}", [auth, auth], 401),
                (b'{"metadata":{"v":NaN}}', [auth], 400),
                (b'{"state":{},"state":null}', [auth], 400),
                (b'{"metadata":{"a":1,"a":2}}', [auth], 400),
                (rb'{"conversation":"a","id":"1","input":"\ud800"}', [auth], 400),
                (b'{"conversation":"a","id":"1","input":"hi"}', [auth], 500),
            ):
                response = await client.post(
                    "/v1/run", content=payload, headers=headers
                )
                assert response.status_code == expected
                assert response.headers["cache-control"] == "no-store"
                assert set(response.json()) == {"error"}

    asyncio.run(exercise())


def test_numbers_survive_signed_state_across_javascript(tmp_path):
    import shutil
    from livetxt.core.runner import pack_memory, unpack_memory

    values = [0.0, -0.0, -1.0, True, 9.7, 1e20, 2**53 - 1, 2**53 + 1, -(2**90), "3.0"]
    memory = dict(chat_ctx={}, userdata={"nested": values})
    wire = pack_memory(memory)
    assert wire["userdata"]["nested"][:3] == [0, "-0.0", -1]
    assert wire["userdata"]["nested"][7] == str(2**53 + 1)
    if shutil.which("node"):
        raw = subprocess.check_output(
            [
                "node",
                "-e",
                "process.stdout.write(JSON.stringify(JSON.parse(require('fs').readFileSync(0,'utf8'))))",
            ],
            input=json.dumps(wire).encode(),
        )
        assert json.loads(raw) == wire
        wire = json.loads(raw)
    unpack_memory(wire)
    assert wire["chat_ctx"].pop("mapping_order") == []
    assert json.dumps(wire) == json.dumps(memory)
    unpack_memory(memory)  # pre-existing v1 state
    assert wire == memory

    worker = tmp_path / "worker.py"
    worker.write_text(
        (ROOT / "examples/local/worker.py")
        .read_text()
        .replace(
            "count: int = 0",
            "count: int = 0\n    price: float = 1.0\n    number: int = 9007199254740993",
        )
        .replace(
            "ctx.userdata.count += 1",
            """assert type(ctx.userdata.price) is float
        assert ctx.userdata.number == 9007199254740993
        ctx.userdata.count += 1""",
        )
    )
    secret = secrets.token_bytes(32)
    req = dict(conversation="a", id="1", input="hi")
    first = run_turn(worker, req, key=secret)
    state = first["state"]
    assert "number_paths" in state["memory"]["chat_ctx"]
    assert run_turn(worker, dict(req, state=state), key=secret) == first
    second = dict(req, id="2", state=state)
    assert run_turn(worker, second, key=secret)["messages"] == ["2. hi"]
    state["memory"]["chat_ctx"]["number_paths"].clear()
    with pytest.raises(TurnError) as err:
        run_turn(worker, second, key=secret)
    assert err.value.status == 409


@pytest.mark.parametrize("custom", [False, True])
def test_tool_sees_original_mapping_order_after_cold_turn(tmp_path, custom):
    worker = tmp_path / "worker.py"
    worker.write_text(
        WORKER.read_text()
        .replace(
            "from dataclasses import dataclass",
            "from dataclasses import dataclass, field",
        )
        .replace(
            "count: int = 0",
            "orders: list[dict[str, float]] = field(default_factory=list)",
        )
        .replace(
            "context.userdata.count += amount\n        return str(context.userdata.count)",
            """
        orders = context.userdata.orders
        if not orders:
            orders.append({"z": 1.0, "10": 2.0, "2": 3.0, "a": 4.0})
        return ",".join(orders[0])""",
        )
    )
    options = {"key": secrets.token_bytes(32)}
    if custom:
        codec = tmp_path / "codec.py"
        codec.write_text(
            "def dump(data): return vars(data)\n"
            "def restore(data, saved): vars(data).update(saved)\n"
        )
        options["userdata_codec"] = codec
    req = dict(conversation="order", id="1", input="add 1")
    first = run_turn(worker, req, **options)
    assert first["messages"][-1] == "Result z,10,2,a"
    state = json.loads(json.dumps(first["state"], sort_keys=True))
    second = dict(req, id="2", state=state)
    assert run_turn(worker, second, **options)["messages"] == ["Result z,10,2,a"]
    state["memory"]["chat_ctx"]["mapping_order"].clear()
    with pytest.raises(TurnError) as err:
        run_turn(worker, second, **options)
    assert err.value.status == 409


def test_serialized_agent_data_restores_order_after_js():
    import shutil
    from livetxt.core.api import encode
    from livetxt.core.runner import pack_memory, unpack_memory

    data = {"z": {"10": -0.0, "2": 1.0}, "a": 7}
    packed = pack_memory({"chat_ctx": {"current": {"data": data}}})
    raw = json.dumps(packed, sort_keys=True).encode()
    if shutil.which("node"):
        raw = subprocess.check_output(
            [
                "node",
                "-e",
                "process.stdout.write(JSON.stringify(JSON.parse(require('fs').readFileSync(0,'utf8'))))",
            ],
            input=raw,
        )
    memory = json.loads(encode(json.loads(raw)))  # parent to child
    unpack_memory(memory)
    assert json.dumps(memory["chat_ctx"]["current"]["data"]) == json.dumps(data)


def test_large_signed_state_fits_next_turn_and_cold_retry(tmp_path):
    import asyncio
    import httpx
    from livetxt.core.http import application

    worker = tmp_path / "worker.py"
    worker.write_text(
        (ROOT / "examples/local/worker.py")
        .read_text()
        .replace("count: int = 0", "count: int = 0\n    catalog: str = 'x' * 900_000")
    )
    key = secrets.token_bytes(32)
    request = dict(
        id="one", conversation="large", input="hi", metadata={"blob": "y" * 1_200_000}
    )

    async def send(data, status=200):
        # Recreate the HTTP host so a warm cache cannot hide retry failures.
        app = application(worker, key)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost"
        ) as client:
            response = await client.post("/v1/run", json=data)
            assert response.status_code == status, response.text[:100]
            if status != 200:
                assert set(response.json()) == {"error"}
            return response.json()

    async def exercise():
        first = await send(request)
        retry = dict(request, state=first["state"])
        assert len(json.dumps(retry)) > 2_000_000
        assert await send(retry) == first
        await send(dict(retry, input="different"), 409)
        second = await send(dict(retry, id="two"))
        assert second["messages"] == ["2. hi"]
        await send(dict(retry, state={"padding": "z" * 1_500_000}), 413)
        await send(dict(retry, input="z" * 900_000), 413)
        await send(dict(request, input="z" * 900_000), 413)
        await send(dict(retry, input="z" * 2_000_000), 413)

    asyncio.run(exercise())


@pytest.mark.parametrize("value", ["bad\0id", "bad\udc00id"])
def test_invalid_request_id_fails_before_loading_worker(value, tmp_path):
    worker = tmp_path / "worker.py"
    worker.write_text('raise AssertionError("should never run")')
    with pytest.raises(TurnError) as err:
        run_turn(
            worker,
            dict(conversation="a", id=value, input="hi"),
            key=secrets.token_bytes(32),
        )
    assert err.value.status == 400


def test_delayed_duplicate_preserves_newest_state(tmp_path):
    worker = tmp_path / "worker.py"
    worker.write_text(
        'with open("starts", "a") as f: f.write("x")\n' + WORKER.read_text()
    )
    key = secrets.token_bytes(32)
    cache = Responses()
    req = dict(conversation="Alice", id="one", input="add 5", metadata={"store": "A"})
    first = run_turn(worker, req, key=key, cache=cache)
    transfer = dict(req, id="two", input="account", state=first["state"])
    second = run_turn(worker, transfer, key=key, cache=cache)
    latest = run_turn(
        worker, dict(req, id="three", input="check", state=second["state"]), key=key
    )
    for original, result in [(req, first), (transfer, second)]:
        retry = dict(original, state=latest["state"])
        for host in (None, cache):
            assert run_turn(worker, retry, key=key, cache=host) == dict(
                result, state=latest["state"]
            )
            with pytest.raises(TurnError) as mismatch:
                run_turn(worker, dict(retry, metadata={}), key=key, cache=host)
            assert mismatch.value.status == 409
    # Modifying the signed turn index must not let an older ID run again.
    latest["state"]["memory"]["chat_ctx"]["turns"].clear()
    with pytest.raises(TurnError) as tampered:
        run_turn(worker, dict(req, state=latest["state"]), key=key)
    assert tampered.value.status == 409
    assert (tmp_path / "starts").read_text() == "xxx"


def test_state_change_guidance(tmp_path):
    from livetxt.core.api import run

    worker = tmp_path / "worker.py"
    worker.write_text("# initial")
    req = {"id": "1", "conversation": "test", "input": "hi"}
    key = b"k" * 32

    def fake(*args, **kw):
        return {
            "memory": {"chat_ctx": {"items": [], "session_items": []}},
            "item_ids": [],
            "messages": [],
            "events": [],
        }

    status, result = run(worker, key, req, invoke=fake)
    assert status == 200
    req["state"] = result["state"]
    worker.write_text("# changed")
    status, result = run(worker, key, req, invoke=fake)
    assert status == 409 and "worker" in result["error"]
    status, result = run(worker, b"z" * 32, req, invoke=fake)
    assert status == 409 and "signing key" in result["error"]


def test_backend_retry_after_commit_and_response_loss(tmp_path, monkeypatch):
    import sqlite3
    from concurrent.futures import ThreadPoolExecutor

    monkeypatch.syspath_prepend(str(ROOT / "examples"))
    from action_backend import check_status, customer_message, submit

    path = tmp_path / "orders.db"

    assert "could not verify" in check_status(path, "a", "1")

    def write(review):
        return submit(path, "a", "1", review, approved_review=review)

    with pytest.raises(ValueError):
        submit(path, "a", "1", "tea", approved_review=None)
    with ThreadPoolExecutor(2) as pool:
        assert list(pool.map(write, ["tea", "tea"])) == ["submitted"] * 2
    with pytest.raises(ValueError):
        write("coffee")
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT count(*) FROM orders").fetchone() == (1,)
        db.execute("UPDATE orders SET status='fulfilled'")
    assert write("tea") == "fulfilled"
    assert "fulfilled" in check_status(path, "a", "1")
    assert "could not verify" in check_status(path, "b", "1")
    assert submit(path, "b", "1", "tea", approved_review="tea") == "submitted"
    assert "pending" in customer_message("submitted")
    assert "fulfilled" in customer_message("fulfilled")
    assert "could not verify" in customer_message("unknown")


def test_durable_caller_remembers_factory_result(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "examples"))
    import durable_caller

    calls = []

    def invoke(worker, request, *, key, agent_factory):
        calls.append(agent_factory)
        return {"state": {"id": request["id"]}, "messages": ["done"], "events": []}

    monkeypatch.setattr(durable_caller, "run_turn", invoke)

    def send(factory):
        return durable_caller.submit(
            tmp_path,
            "owner",
            "c",
            "1",
            "hi",
            worker=WORKER,
            key=b"k" * 32,
            agent_factory=factory,
        )

    assert send("build") == send("build")
    with pytest.raises(TurnError) as exc:
        send("other")
    assert exc.value.status == 409
    assert calls == ["build"]
