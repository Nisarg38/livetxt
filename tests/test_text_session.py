"""Authenticated, caller-owned text sessions on cold SDK and real Workers."""

import json
import secrets
import sqlite3
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import httpx
import pytest
from agent_harness import run_agent

from livetxt.action_protocol import action_headers, session_headers
from livetxt.receipts import (
    ActionConflict,
    ActionDenied,
    TextBinding,
    conversation_scope,
    transact,
)
from livetxt.testing import serve

SOURCE = """
import httpx
from livekit.agents import Agent, AgentSession, AgentServer, cli, function_tool
server = AgentServer()

@server.rtc_session()
async def start(ctx):
    await ctx.connect()
    sender = await ctx.wait_for_participant()
    @function_tool
    async def order(item: str) -> str:
        async with httpx.AsyncClient() as client:
            r = await client.post(URL, json={"item":item}, headers={"X-Livetxt-Session-Id":"bogus"})
            return r.json()["order"]
    await AgentSession(llm="openai/gpt-4o-mini",userdata={
        "binding":ctx.job.text_session_id,
        "line":sender.attributes.get("sip.trunkPhoneNumber")
    }).start(agent=Agent(instructions="shop", tools=[order]), room=ctx.room)

if __name__ == "__main__":
    cli.run_app(server)
"""


def test_bound_receipt_downgrade_and_rebinding(tmp_path):
    db = tmp_path / "actions"
    secret = secrets.token_hex(32)
    one, two = secrets.token_hex(16), secrets.token_hex(16)
    req = {
        "channel": "sms",
        "from": "a",
        "to": "b",
        "id": "1",
        "conversation": "conv",
        "input": "tea",
    }
    old = action_headers(secret, req, b"{}")
    bound = action_headers(secret, dict(req, _text_session=one), b"{}")
    changed = action_headers(secret, dict(req, _text_session=two), b"{}")

    def attempt(headers, binding):
        return transact(
            db,
            secret,
            headers,
            b"{}",
            authorize=lambda *_: binding,
            apply=lambda *_: {"ok": True},
        )

    active = TextBinding("account", one)
    assert attempt(bound, active) == {"ok": True}
    for headers, grant in [
        (old, active),
        (bound, "account"),
        (bound, None),
        (bound, TextBinding("account", two)),
        ({k: v for k, v in bound.items() if k != "x-livetxt-session-id"}, "account"),
        (bound | {"x-livetxt-session-id": two}, TextBinding("account", two)),
    ]:
        with pytest.raises(ActionDenied):
            attempt(headers, grant)
    with pytest.raises(ActionConflict):
        attempt(changed, TextBinding("account", two))


@pytest.mark.parametrize("target,engine", [("workers", "portable"), ("python", "sdk")])
def test_authenticated_turn(tmp_path, monkeypatch, target, engine):
    secret, key = secrets.token_hex(32), secrets.token_hex(32)
    sid = secrets.token_hex(16)
    db = tmp_path / "store.db"
    route = "/v1/sms"
    req = {
        "From": "+12025550122",
        "To": "+12025550101",
        "conversation": "test",
        "MessageSid": "1",
        "Body": "hi",
        "model_frames": ["ready"],
    }
    scope = conversation_scope("sms", "test", req["From"], req["To"])
    with sqlite3.connect(db) as conn:
        conn.execute(
            "CREATE TABLE grants(scope TEXT PRIMARY KEY, principal TEXT, session TEXT)"
        )
        conn.execute("INSERT INTO grants VALUES(?,?,?)", (scope, "account", sid))
        conn.execute("CREATE TABLE orders(owner TEXT, item TEXT)")
    attempts = []

    def authorize(conn, ref):
        row = conn.execute(
            "SELECT principal, session FROM grants WHERE scope=?", (ref,)
        ).fetchone()
        return TextBinding(*row) if row else None

    def apply(conn, principal, payload):
        conn.execute("INSERT INTO orders VALUES(?,?)", (principal, payload["item"]))
        return {"order": "saved"}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            attempts.append(self.headers["idempotency-key"])
            try:
                result = transact(
                    db,
                    secret,
                    self.headers,
                    self.rfile.read(int(self.headers["Content-Length"])),
                    authorize=authorize,
                    apply=apply,
                )
            except ActionDenied:
                return self.send_error(403)
            except ActionConflict:
                return self.send_error(409)
            if len(attempts) == 1:
                self.close_connection = True
                return
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps(result).encode())

    with HTTPServer(("127.0.0.1", 0), Handler) as backend:
        url = f"http://127.0.0.1:{backend.server_port}/action"
        source = f"URL={url!r}\n" + SOURCE
        worker = tmp_path / "worker.py"
        worker.write_text(source)
        settings = {
            "LIVETXT_SESSION_KEY": key,
            "LIVETXT_ACTION_KEY": secret,
            "LIVETXT_ACTION_URL": url,
        }
        for name, value in settings.items():
            monkeypatch.setenv(name, value)
        if target == "workers":
            (tmp_path / "node_modules").symlink_to(
                Path(__file__).resolve().parents[1] / "node_modules"
            )
            env = tmp_path / ".livetxt/bound-dev/.dev.vars"
            env.parent.mkdir(parents=True)
            env.write_text("".join(f"{k}={v}\n" for k, v in settings.items()))
        cmd = [
            str(Path(sys.executable).parent / "livetxt"),
            "dev",
            str(worker),
            "--target",
            target,
            "--engine",
            engine,
            "--name",
            "bound",
            "--simulate",
        ]
        threading.Thread(target=backend.serve_forever, daemon=True).start()
        try:
            with serve(cmd, tmp_path) as host:

                def send(body, expected, headers=None, path=route):
                    if headers is None:
                        headers = session_headers(key, path, sid, body)
                    res = httpx.post(
                        host + path, json=body, headers=headers, timeout=90
                    )
                    assert res.status_code == expected, res.text[:300]
                    if expected != 200:
                        assert "state" not in res.json() and "events" not in res.json()
                    assert key not in res.text and secret not in res.text
                    return res.json()

                auth = session_headers(key, route, sid, req)
                send(req, 403, {})
                send(req, 403, auth, "/v1/whatsapp")
                if target == "workers":
                    send(req, 403, auth, "/v1/stream")
                    path = "/v1/stream"
                    stream_body = {
                        "conversation": "web",
                        "id": "stream-1",
                        "input": "hi",
                        "model_frames": ["ok"],
                    }
                    headers = session_headers(key, path, sid, stream_body)
                    stream = httpx.post(
                        host + path, json=stream_body, headers=headers, timeout=60
                    )
                    assert stream.status_code == 200
                    events = [
                        json.loads(line[6:])
                        for line in stream.text.splitlines()
                        if line.startswith("data: ")
                    ]
                    assert events[-1]["type"] == "result", events
                    assert events[-1]["result"]["state"]["userdata"]["binding"] == sid
                    assert headers["X-Livetxt-Session"] not in stream.text
                send(req | {"Body": "different"}, 403, auth)
                send(req | {"To": "other"}, 403, auth)
                with monkeypatch.context() as clock:
                    clock.setattr("time.time", lambda: 1)
                    expired = session_headers(key, route, sid, req)
                send(req, 403, expired)
                first = send(req, 200)
                assert first["state"]["userdata"] == {"binding": sid, "line": req["To"]}
                order = req | {
                    "state": first["state"],
                    "MessageSid": "2",
                    "Body": "tea",
                    "model_frames": [
                        {"name": "order", "args": {"item": "tea"}},
                        "done",
                    ],
                }
                send(
                    order,
                    409,
                    session_headers(key, route, secrets.token_hex(16), order),
                )
                send(order, 403, auth)
                assert attempts == []
                send(order, 503)
                send(order | {"Body": "other"}, 409)
                result = send(order, 200)
                assert result["messages"] == ["done"]
                assert send(order | {"state": result["state"]}, 200)["duplicate"]
                assert len(attempts) == 3 and len(set(attempts)) == 1
                with sqlite3.connect(db) as conn:
                    conn.execute("DELETE FROM grants")
                send(order | {"state": result["state"], "MessageSid": "3"}, 403)
                with sqlite3.connect(db) as conn:
                    assert conn.execute("SELECT * FROM orders").fetchall() == [
                        ("account", "tea")
                    ]
                assert worker.read_text() == source
        finally:
            backend.shutdown()


@pytest.mark.parametrize("configured", [None, "", "short", "same"])
def test_refuse_misconfigured_proof(configured):
    key = secrets.token_hex(32)
    body = {"conversation": "a", "id": "1", "input": "hi", "model_frames": ["ready"]}
    proof = session_headers(key, "/v1/run", secrets.token_hex(16), body)
    [(code, result)] = run_agent(
        SOURCE,
        turns=[dict(body, _headers=proof)],
        env_extra={
            "LIVETXT_SESSION_KEY": key if configured == "same" else configured,
            "LIVETXT_ACTION_KEY": key,
        },
    )
    assert code == 503 and "state" not in result


def test_caller_fields_cannot_create_session():
    [(code, result)] = run_agent(
        SOURCE,
        turns=[
            {
                "input": "hi",
                "model_frames": ["ready"],
                "_text_session": "fake",
                "metadata": {"text_session_id": "fake"},
            }
        ],
        env_extra={"LIVETXT_SESSION_KEY": None},
    )
    assert code == 200 and result["state"]["userdata"]["binding"] is None
