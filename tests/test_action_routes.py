"""A turn may choose one of several independently authorized HTTP actions."""

import json
import secrets
import sqlite3
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import httpx
import pytest

from livetxt.action_protocol import action_headers, session_headers
from livetxt.receipts import ActionConflict, ActionDenied, TextBinding, transact
from livetxt.testing import serve

SOURCE = """
from livekit.agents import Agent, AgentSession, AgentServer, cli, function_tool
import httpx
server=AgentServer()

@server.rtc_session()
async def job(ctx):
    @function_tool
    async def apply(operation:str) -> str:
        try:
            async with httpx.AsyncClient() as client:
                reply=await client.post(ROOT+"/"+operation, json={"item":"tea"})
                if operation=="reserve":
                    await client.post(ROOT+"/notify",json={"item":"tea"})
                return reply.json()["operation"]
        except Exception:
            return "ignored"
    await AgentSession(llm="openai/gpt-4o-mini").start(
        agent=Agent(instructions="shop",tools=[apply]),room=ctx.room)

if __name__=="__main__":
    cli.run_app(server)
"""


def test_route_binding(tmp_path):
    secret = secrets.token_hex(32)
    sid = secrets.token_hex(16)
    req = {
        "channel": "sms",
        "conversation": "c",
        "from": "1",
        "to": "2",
        "input": "tea",
        "id": "same",
        "_text_session": sid,
    }
    a, b = "https://example.org/reserve", "https://example.org/pay"

    def commit(signed, expected, sign_slot="default", verify_slot="default"):
        return transact(
            tmp_path / "db",
            secret,
            action_headers(secret, req, b"{}", endpoint=signed, slot=sign_slot),
            b"{}",
            endpoint=expected,
            slot=verify_slot,
            authorize_session=lambda *_: TextBinding("owner", sid),
            apply=lambda *_: {"route": expected},
        )

    assert commit(a, a) == commit(a, a) == {"route": a}
    for signed, expected in [(a, b), (a, None), (None, a)]:
        with pytest.raises(ActionDenied):
            commit(signed, expected)
    with pytest.raises(ActionConflict):
        commit(b, b)
    with pytest.raises(ActionDenied):
        commit(a, a, "notify")
    req["input"] = "altered"
    with pytest.raises(ActionConflict):
        commit(b, b, "notify", "notify")
    req["input"] = "tea"
    assert commit(b, b, "notify", "notify") == {"route": b}
    with pytest.raises(ActionConflict):
        commit(a, a, "notify", "notify")


@pytest.mark.parametrize(
    ("target", "engine"), [("workers", "portable"), ("python", "sdk")]
)
def test_routed_actions(tmp_path, monkeypatch, target, engine):
    key, secret = secrets.token_hex(32), secrets.token_hex(32)
    sid = secrets.token_hex(16)
    db = tmp_path / "receipts.db"
    attempts = []

    class Receiver(BaseHTTPRequestHandler):
        def do_POST(self):
            attempts.append(self.path)
            assert self.path in ("/reserve", "/pay", "/notify")

            def save(conn, account, data):
                assert account == "owner" and data == {"item": "tea"}
                conn.execute("create table if not exists actions(operation text)")
                conn.execute("insert into actions values(?)", (self.path,))
                return {"operation": self.path}

            try:
                reply = transact(
                    db,
                    secret,
                    self.headers,
                    self.rfile.read(int(self.headers["Content-Length"])),
                    endpoint=root + self.path,
                    slot="notify" if self.path == "/notify" else "default",
                    authorize_session=lambda *_: TextBinding("owner", sid),
                    apply=save,
                )
            except ActionDenied:
                return self.send_error(403)
            except ActionConflict:
                return self.send_error(409)
            if len(attempts) in (1, 4):
                self.close_connection = True
                return
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps(reply).encode())

    with HTTPServer(("127.0.0.1", 0), Receiver) as server:
        root = f"http://127.0.0.1:{server.server_port}"
        worker = tmp_path / "worker.py"
        worker.write_text(f"ROOT={root!r}\n" + SOURCE)
        settings = {
            "LIVETXT_SESSION_KEY": key,
            "LIVETXT_ACTION_KEY": secret,
            "LIVETXT_ACTION_URLS": json.dumps(
                [
                    root + "/reserve",
                    root + "/pay",
                    {"url": root + "/notify", "slot": "notify"},
                ]
            ),
        }
        for k, v in settings.items():
            monkeypatch.setenv(k, v)
        if target == "workers":
            (tmp_path / "node_modules").symlink_to(
                Path(__file__).resolve().parents[1] / "node_modules"
            )
            env = tmp_path / ".livetxt/routed-dev/.dev.vars"
            env.parent.mkdir(parents=True)
            env.write_text("".join(f"{k}='{v}'\n" for k, v in settings.items()))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        cmd = [
            str(Path(sys.executable).parent / "livetxt"),
            "dev",
            str(worker),
            "--target",
            target,
            "--engine",
            engine,
            "--name",
            "routed",
            "--simulate",
        ]
        try:
            with serve(cmd, tmp_path) as host:

                def send(op, code, state=None):
                    req = {
                        "conversation": "cart",
                        "id": "one" if not state else "two",
                        "input": "tea",
                        "model_frames": [
                            {"name": "apply", "args": {"operation": op}},
                            "ok",
                        ],
                    }
                    if state:
                        req["state"] = state
                    path = "/v1/run"
                    response = httpx.post(
                        host + path,
                        json=req,
                        headers=session_headers(key, path, sid, req),
                        timeout=60,
                        trust_env=False,
                    )
                    body = response.json()
                    assert response.status_code == code, body
                    if code != 200:
                        assert "state" not in body
                        return None
                    assert [
                        e["output"] for e in body["events"] if e["type"] == "tool"
                    ] == ["/" + op]
                    return body["state"]

                send("other", 409)
                send("reserve", 503)
                send("pay", 409)
                send("reserve", 503)
                first = send("reserve", 200)
                send("pay", 200, first)
        finally:
            server.shutdown()
    assert attempts == [
        "/reserve",
        "/pay",
        "/reserve",
        "/notify",
        "/reserve",
        "/notify",
        "/pay",
    ]
    with sqlite3.connect(db) as conn:
        assert conn.execute(
            "select operation from actions order by rowid"
        ).fetchall() == [("/reserve",), ("/notify",), ("/pay",)]


@pytest.mark.parametrize(
    "entry",
    [
        "http://example.invalid/pay",
        "https://example.invalid/pay?shop=1",
        "https://user@example.invalid/pay",
        "https://example.invalid/pay/../hold",
        "https://example.invalid/pay%2fhold",
        {"url": "https://example.invalid/pay", "slot": "invalid label"},
        {"url": "https://example.invalid/pay", "slot": "valid", "extra": 1},
    ],
)
def test_invalid_routes_fail_before_entrypoint(entry):
    from agent_harness import run_agent

    [(code, body)] = run_agent(
        "raise AssertionError('should not execute')\n" + SOURCE,
        env_extra={"LIVETXT_ACTION_URLS": json.dumps([entry])},
        turns=[
            {"conversation": "one", "id": "1", "input": "hi", "model_frames": ["hello"]}
        ],
    )
    assert code == 503 and "state" not in body, body
    assert "LIVETXT_ACTION_URLS" in body["error"]


@pytest.mark.parametrize("mcp_first", [False, True])
def test_named_slot_and_mcp_bind_one_input(tmp_path, mcp_first):
    from livetxt.action_protocol import _mcp_body
    from livetxt.receipts import transact_mcp

    database = tmp_path / "mixed.db"
    secret, sid = secrets.token_hex(32), secrets.token_hex(16)
    request = dict(
        channel="sms", conversation="c", id="1", input="tea", _text_session=sid
    )
    request.update({"from": "1", "to": "2"})
    writes = []

    def invoke(mcp):
        raw = (
            b'{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"pay","arguments":{}}}'
            if mcp
            else b"{}"
        )
        route = {} if mcp else dict(endpoint="https://example.org/ship", slot="ship")
        headers = action_headers(
            secret, request, _mcp_body(raw) if mcp else raw, **route
        )
        auth = {
            "authorize" if mcp else "authorize_session": lambda *_: TextBinding(
                "owner", sid
            )
        }
        handler = transact_mcp if mcp else transact
        return handler(
            database,
            secret,
            headers,
            raw,
            **auth,
            **route,
            apply=lambda *_: writes.append(mcp) or {"ok": True},
        )

    invoke(mcp_first)
    request["input"] = "coffee"
    with pytest.raises(ActionConflict):
        invoke(not mcp_first)
    assert writes == [mcp_first]
    request["input"] = "tea"
    assert invoke(not mcp_first) == {"ok": True}
    assert writes == [mcp_first, not mcp_first]
