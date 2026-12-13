"""Lost acknowledgements across unmodified agent styles and process boundaries."""

import json
import multiprocessing
import os
import secrets
import socket
import sqlite3
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import httpx
import pytest

from livetxt.action_protocol import action_headers
from livetxt.receipts import ActionConflict, ActionDenied, conversation_scope, transact
from livetxt.testing import serve

REQUEST = {
    "id": "r1",
    "input": "reserve",
    "channel": "http",
    "from": "customer",
    "to": "",
    "conversation": "customer",
}
BODY = b'{"quantity":3}'


def authorize(db, scope):
    if scope == conversation_scope("http", "customer", "customer", ""):
        return "account-1"


def reserve(db, principal, data):
    db.execute("CREATE TABLE IF NOT EXISTS bookings(owner,quantity)")
    row = db.execute("INSERT INTO bookings VALUES (?,?)", (principal, data["quantity"]))
    return {"booking": row.lastrowid}


def test_transaction(tmp_path):
    db = tmp_path / "db"
    key = secrets.token_hex(32)

    def attempt(
        request=REQUEST, body=BODY, grant=authorize, apply=reserve, modified=None
    ):
        headers = action_headers(key, request, body)
        return transact(
            db, key, headers, modified or body, authorize=grant, apply=apply
        )

    def crash(*args):
        reserve(*args)
        raise RuntimeError()

    with pytest.raises(RuntimeError):
        attempt(apply=crash)
    with pytest.raises(ActionDenied):
        attempt(modified=b"{}")
    with pytest.raises(ActionDenied):
        attempt({**REQUEST, "from": "other"})
    with ThreadPoolExecutor(8) as pool:
        assert list(pool.map(lambda _: attempt(), range(16))) == [{"booking": 1}] * 16
    with pytest.raises(ActionDenied):
        attempt(grant=lambda *_: None)
    with pytest.raises(ActionConflict):
        attempt(grant=lambda *_: "other")
    with pytest.raises(ActionConflict):
        attempt(body=b'{"quantity":2}')
    for field, value in [("input", "other"), ("metadata", {"store": "another"})]:
        with pytest.raises(ActionConflict):
            attempt({**REQUEST, field: value})
    assert attempt({**REQUEST, "id": "r2"}) == {"booking": 2}


def commit_then_exit(args):
    transact(*args, authorize=authorize, apply=reserve)
    os._exit(77)


COMMON = """
import httpx
from livekit.agents import Agent, AgentServer, AgentSession, WorkerOptions, cli, function_tool

async def book(quantity, lookup):
    async with httpx.AsyncClient() as client:
        if lookup:
            await client.get(URL + "/check")
        response = await client.post(URL, json={"quantity": quantity})
        return str(response.json()["booking"])
"""

CLASS = """
class Desk(Agent):
    @function_tool
    async def reserve(self, quantity: int, lookup: bool) -> str:
        return await book(quantity, lookup)

async def entrypoint(ctx):
    session = AgentSession(llm="openai/gpt-4o-mini")
    await session.start(agent=Desk(instructions="Bookings"), room=ctx.room)

if __name__ == "__main__":
    cli.run_app(WorkerOptions(entrypoint_fnc=entrypoint))
"""
SERVER = """
server = AgentServer()
@function_tool
async def reserve(quantity: int, lookup: bool) -> str:
    return await book(quantity, lookup)

@server.rtc_session()
async def serve_booking(ctx):
    session = AgentSession(llm="openai/gpt-4o-mini", tools=[reserve])
    await session.start(agent=Agent(instructions="Bookings"), room=ctx.room)

if __name__ == "__main__":
    cli.run_app(server)
"""


@pytest.mark.parametrize("target,engine", [("workers", "portable"), ("python", "sdk")])
@pytest.mark.parametrize(
    "agent", [SERVER, CLASS], ids=["session-tools", "agent-method"]
)
def test_lost_ack(tmp_path, monkeypatch, target, engine, agent):
    exercise_recovery(tmp_path, monkeypatch, target, engine, agent, COMMON)


def test_aiohttp_lost_ack(tmp_path, monkeypatch):
    helper = """
import aiohttp
from livekit.agents import Agent, AgentServer, AgentSession, cli, function_tool
async def book(quantity,lookup):
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as session:
        if lookup:
            response=await session.get(URL+"/check")
            response.raise_for_status()
        async with session.post(URL,json={"quantity":quantity}) as response:
            response.raise_for_status()
            return str((await response.json(content_type=None))["booking"])
"""
    exercise_recovery(tmp_path, monkeypatch, "python", "sdk", SERVER, helper)


def test_requests_lost_ack(tmp_path, monkeypatch):
    helper = """
import asyncio, requests
from livekit.agents import Agent, AgentServer, AgentSession, cli, function_tool

async def book(quantity, lookup):
    if lookup:
        response = requests.get(URL + "/check", timeout=10)
        response.raise_for_status()
    response = await asyncio.to_thread(requests.post, URL, json={"quantity": quantity})
    response.raise_for_status()
    return str(response.json()["booking"])
"""
    exercise_recovery(tmp_path, monkeypatch, "python", "sdk", SERVER, helper)


def exercise_recovery(tmp_path, monkeypatch, target, engine, agent, common):
    db = tmp_path / "store.sqlite"
    secret = secrets.token_hex(32)
    attempts = []
    checks = []

    class Backend(BaseHTTPRequestHandler):
        def do_GET(self):
            checks.append(self.path)
            self.send_response(204)
            self.end_headers()

        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            args = (db, secret, dict(self.headers), body)
            attempts.append(self.headers["Idempotency-Key"])
            if len(attempts) == 1:
                child = multiprocessing.get_context("spawn").Process(
                    target=commit_then_exit, args=(args,)
                )
                child.start()
                child.join(15)
                assert child.exitcode == 77
                self.close_connection = True
                self.connection.shutdown(socket.SHUT_RDWR)
                return
            try:
                result = transact(*args, authorize=authorize, apply=reserve)
            except ActionConflict:
                self.send_error(409)
                return
            self.send_response(200)
            self.end_headers()
            self.wfile.write(
                b"broken" if len(attempts) == 3 else json.dumps(result).encode()
            )

    with HTTPServer(("127.0.0.1", 0), Backend) as server:
        endpoint = f"http://127.0.0.1:{server.server_port}/reserve"
        settings = {"LIVETXT_ACTION_URL": endpoint, "LIVETXT_ACTION_KEY": secret}
        for name, value in settings.items():
            monkeypatch.setenv(name, value)
        monkeypatch.setenv("WRANGLER_SEND_METRICS", "false")
        if target == "workers":
            (tmp_path / "node_modules").symlink_to(
                Path(__file__).resolve().parents[1] / "node_modules"
            )
            bindings = tmp_path / ".livetxt/action-test-dev/.dev.vars"
            bindings.parent.mkdir(parents=True)
            bindings.write_text("".join(f"{k}={v}\n" for k, v in settings.items()))
        source = f"URL={endpoint!r}\n" + common + agent
        entry = tmp_path / "worker.py"
        entry.write_text(source)
        cmd = [
            str(Path(sys.executable).parent / "livetxt"),
            "dev",
            str(entry),
            "--simulate",
            "--target",
            target,
            "--engine",
            engine,
            "--name",
            "action-test",
        ]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with serve(cmd, tmp_path) as url:

                def run(quantity, lookup):
                    frames = [
                        {
                            "name": "reserve",
                            "args": {"quantity": quantity, "lookup": lookup},
                        },
                        "Done",
                    ]
                    response = httpx.post(
                        url + "/v1/run",
                        json={**REQUEST, "model_frames": frames},
                        timeout=90,
                    )
                    assert secret not in response.text
                    return response

                lost = run(3, False)
                assert lost.status_code == 503 and "state" not in lost.json(), (
                    lost.text[:500]
                )
                conflict = run(4, True)
                assert conflict.status_code == 409 and "state" not in conflict.json(), (
                    conflict.text[:500]
                )
                invalid = run(3, True)
                assert invalid.status_code == 502 and "state" not in invalid.json(), (
                    invalid.text[:500]
                )
                retry = run(3, True)
                assert retry.status_code == 200 and retry.json()["messages"] == [
                    "Done"
                ], retry.text[:500]
                assert [
                    (e["name"], e["is_error"], e["output"])
                    for e in retry.json()["events"]
                    if e["type"] == "tool"
                ] == [("reserve", False, "1")]
                assert len(attempts) == 4 and len(set(attempts)) == 1
                assert checks == ["/reserve/check"] * 3
                assert entry.read_text() == source
                with sqlite3.connect(db) as conn:
                    assert conn.execute("SELECT * FROM bookings").fetchall() == [
                        ("account-1", 3)
                    ]
        finally:
            server.shutdown()
            thread.join()


def test_channel_isolation_and_invalid_result(tmp_path):
    key = secrets.token_hex(32)
    db = tmp_path / "channels"
    scopes = {
        conversation_scope("sms", "same", "sender", line): line
        for line in ("store-1", "store-2")
    }

    def write(line, apply):
        headers = action_headers(
            key,
            {
                **REQUEST,
                "channel": "sms",
                "conversation": "same",
                "from": "sender",
                "to": line,
            },
            BODY,
        )
        return transact(
            db,
            key,
            headers,
            BODY,
            authorize=lambda _, scope: scopes.get(scope),
            apply=apply,
        )

    def invalid_result(*args):
        reserve(*args)
        return {"message": "a" * 100000}

    with pytest.raises(ValueError):
        write("store-1", invalid_result)
    with ThreadPoolExecutor(2) as pool:
        results = list(
            pool.map(lambda line: write(line, reserve), ["store-1", "store-2"])
        )
    assert sorted(item["booking"] for item in results) == [1, 2]
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT owner FROM bookings ORDER BY owner").fetchall() == [
            ("store-1",),
            ("store-2",),
        ]


def test_business_intent_across_distinct_messages(tmp_path):
    db = tmp_path / "bookings"
    key = secrets.token_hex(32)

    def attempt(
        idx,
        body=BODY,
        principal="A",
        intent="shop:reservation:slot-1",
        message="reserve",
    ):
        req = dict(REQUEST, id=str(idx), input=message)
        return transact(
            db,
            key,
            action_headers(key, req, body),
            body,
            authorize=lambda *_: principal,
            intent_key=lambda *_: intent,
            apply=reserve,
        )

    with ThreadPoolExecutor(8) as pool:
        assert list(pool.map(attempt, range(16))) == [{"booking": 1}] * 16
    assert attempt(16, message="once more") == {"booking": 1}
    # All message IDs are fenced even when they returned the original receipt.
    with pytest.raises(ActionConflict):
        attempt(16, message="changed", intent="elsewhere")
    with pytest.raises(ActionConflict):
        attempt(17, b'{"quantity":2}')
    with pytest.raises(ActionDenied):
        attempt(18, principal=None)
    assert attempt(19, principal="B") == {"booking": 2}
    assert attempt(20, intent="shop:reservation:slot-2") == {"booking": 3}
    assert attempt(21, intent=None) == {"booking": 4}
    with pytest.raises(ValueError, match="business key"):
        attempt(22, intent="   ")
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT count(*) FROM bookings").fetchone() == (4,)
        assert conn.execute("SELECT count(*) FROM livetxt_receipts").fetchone() == (20,)


def test_mcp_business_intent_ignores_transport_id(tmp_path):
    from livetxt.action_protocol import _mcp_body
    from livetxt.receipts import TextBinding, transact_mcp

    db = tmp_path / "mcp.db"
    key = secrets.token_hex(32)
    sid = secrets.token_hex(16)

    def attempt(idx, q):
        body = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": idx,
                "method": "tools/call",
                "params": {"name": "reserve", "arguments": {"quantity": q}},
            }
        ).encode()
        request = dict(REQUEST, id=str(idx), _text_session=sid)
        return transact_mcp(
            db,
            key,
            action_headers(key, request, _mcp_body(body)),
            body,
            authorize=lambda *_: TextBinding("A", sid),
            intent_key=lambda *_: "shop:reservation:slot-1",
            apply=lambda conn, owner, data: reserve(conn, owner, data["arguments"]),
        )

    assert attempt(1, 3) == attempt(2, 3) == {"booking": 1}
    with pytest.raises(ActionConflict):
        attempt(3, 4)


def test_mcp_query_has_no_write_privileges(tmp_path):
    from livetxt.action_protocol import _mcp_body
    from livetxt.receipts import TextBinding, query_mcp

    db = tmp_path / "customer #1.db"
    key, sid = secrets.token_hex(32), secrets.token_hex(16)
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE inventory(sku)")
    body = json.dumps(
        {
            "jsonrpc": "2.0",
            "method": "tools/call",
            "params": {"name": "stock", "arguments": {}},
        }
    ).encode()
    headers = action_headers(key, dict(REQUEST, _text_session=sid), _mcp_body(body))

    def attempt(tool, sql):
        return query_mcp(
            db,
            key,
            headers,
            body,
            tool=tool,
            authorize=lambda *_: TextBinding("A", sid),
            read=lambda con, *_: con.execute(sql).fetchall(),
        )

    assert attempt("stock", "SELECT name FROM sqlite_master") == [("inventory",)]
    with pytest.raises(ActionDenied):
        attempt("orders", "SELECT 1")
    with pytest.raises(sqlite3.OperationalError, match="readonly"):
        attempt("stock", "INSERT INTO inventory VALUES(1)")


def test_oversized_mcp_result_rolls_back_business_effect(tmp_path):
    from livetxt.action_protocol import _mcp_body
    from livetxt.receipts import TextBinding, transact_mcp

    db = tmp_path / "calls.db"
    key, sid = secrets.token_hex(32), secrets.token_hex(16)
    request = dict(REQUEST, _text_session=sid)
    body = b'{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"save"}}'
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE calls(n)")

    def mutate(conn, *args):
        conn.execute("INSERT INTO calls VALUES(1)")
        return {"content": [{"type": "text", "text": "x" * 99920}]}

    with pytest.raises(ValueError, match="replay limit"):
        transact_mcp(
            db,
            key,
            action_headers(key, request, _mcp_body(body)),
            body,
            authorize=lambda *_: TextBinding("A", sid),
            apply=mutate,
        )
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT * FROM calls").fetchall() == []
