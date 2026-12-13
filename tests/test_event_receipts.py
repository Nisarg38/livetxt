"""Signed session events across cold SDK turns."""

import json
import secrets
import sqlite3
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest
from agent_harness import run_agent

from livetxt.action_protocol import event_headers, session_headers
from livetxt.receipts import (
    ActionConflict,
    ActionDenied,
    TextBinding,
    transact_event,
    transact_setup,
)

SOURCE = """
import aiohttp,asyncio,time
from livekit import agents

async def playout_timer():
    await asyncio.sleep(600)

async def entry(ctx):
    session=agents.AgentSession(llm="openai/gpt-4o-mini")
    @agents.function_tool
    async def clock():
        "Read local time."
        return "done"
    @session.on("tool_execution_updated")
    def updated(event):
        if event.update.type=="tool_call_started":
            asyncio.create_task(publish(str((event.created_at,time.perf_counter()))))
    async def publish(message):
        try:
            async with aiohttp.ClientSession() as api:
                async with api.post(URL,json={"message":message}) as r:
                    await r.json()
                    time.time()
        except Exception:
            pass
    @session.on("conversation_item_added")
    def added(event):
        if event.item.type=="message":
            asyncio.create_task(publish(event.item.text_content))
    await session.start(agent=agents.Agent(instructions="hello",tools=[clock]),room=ctx.room)
    asyncio.create_task(playout_timer())

if __name__=="__main__":
    agents.cli.run_app(agents.WorkerOptions(entrypoint_fnc=entry))
"""
TIMER = "__main__:playout_timer"


def test_event_receiver(tmp_path):
    db = tmp_path / "test.db"
    key = secrets.token_hex(32)
    sid = secrets.token_hex(16)
    req = {
        "channel": "sms",
        "conversation": "c",
        "from": "1",
        "to": "2",
        "id": "a",
        "input": "ok",
        "_text_session": sid,
    }
    url = "https://example.org/events"

    def insert(conn, owner, data):
        conn.execute("create table if not exists events(body text)")
        return {
            "id": conn.execute(
                "insert into events values(?)", (data["message"],)
            ).lastrowid
        }

    def send(stamp, ordinal=0, endpoint=url, receiver=transact_event, **fields):
        body = json.dumps(
            dict({"message": "a"}, **fields, **({"ts": stamp} if stamp else {}))
        ).encode()
        headers = event_headers(key, req, body, endpoint=url, ordinal=ordinal)
        return receiver(
            db,
            key,
            headers,
            body,
            endpoint=endpoint,
            authorize=lambda conn, scope, s: TextBinding("account", sid),
            apply=insert,
            **({"timestamp_field": "ts"} if receiver is transact_event else {}),
        )

    t = "2026-12-10T10:00:00Z"
    assert send(t) == send("2026-12-11T10:00:00Z") == {"id": 1}
    assert send(t, 1) == {"id": 2}
    with pytest.raises(ActionDenied):
        send(t, receiver=transact_setup)
    with pytest.raises(ActionDenied):
        send(t, endpoint=url + "2")
    with pytest.raises(ActionDenied):
        send("bad")
    with pytest.raises(ActionConflict):
        send(None)
    with pytest.raises(ActionConflict):
        send(t, message="b")
    with pytest.raises(ValueError):
        send(t, 128)


def test_sdk_event_delivery(tmp_path):
    db = tmp_path / "events.db"
    key, secret = secrets.token_hex(32), secrets.token_hex(32)
    sid = secrets.token_hex(16)
    grants = {sid}
    attempts = []

    def save(conn, owner, data):
        conn.execute("create table if not exists events(message text)")
        return {
            "id": conn.execute(
                "insert into events values(?)", (data["message"],)
            ).lastrowid
        }

    class Receiver(BaseHTTPRequestHandler):
        def do_POST(self):
            op = self.headers["idempotency-key"]
            attempts.append(op)
            try:
                result = transact_event(
                    db,
                    secret,
                    self.headers,
                    self.rfile.read(int(self.headers["content-length"])),
                    endpoint=url,
                    authorize=lambda conn, scope, s: (
                        TextBinding("account", s) if s in grants else None
                    ),
                    apply=save,
                )
            except ActionDenied:
                return self.send_error(403)
            except ActionConflict:
                return self.send_error(409)
            if len(attempts) == 2:
                self.close_connection = True
                return
            self.send_response(200)
            self.send_header("Idempotency-Key", op)
            self.end_headers()
            self.wfile.write(json.dumps(result).encode())

    with HTTPServer(("127.0.0.1", 0), Receiver) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        url = f"http://127.0.0.1:{server.server_port}/events"
        env = {
            "LIVETXT_SESSION_KEY": key,
            "LIVETXT_ACTION_KEY": secret,
            "LIVETXT_EVENT_URL": url,
        }

        def run(expected, **changes):
            req = {
                "conversation": "c",
                "id": "one",
                "input": "hi",
                "model_frames": ["hello"],
            }
            req.update(changes)
            req["_headers"] = session_headers(key, "/v1/run", sid, req)
            [(code, body)] = run_agent(
                f"URL={url!r}\n" + SOURCE,
                engine="sdk",
                omit_voice_timers=[TIMER],
                env_extra=env,
                turns=[req],
            )
            assert code == expected, body
            if expected != 200:
                assert "state" not in body
            return body

        run(503)
        run(409, model_frames=["other"])
        first = run(200)["state"]
        assert attempts == attempts[:2] * 3
        assert run(200, state=first)["duplicate"]
        run(200, state=first, id="two", input="bye", model_frames=["later"])
        assert len(attempts) == 8
        second = run(
            200,
            state=first,
            id="tool",
            input="now",
            model_frames=[{"name": "clock", "args": {}}, "done"],
        )["state"]
        assert len(attempts) == 11
        run(200, state=second, id="final", input="ok", model_frames=["bye"])
        assert len(attempts) == 13
        grants.clear()
        run(403)
        server.shutdown()
    with sqlite3.connect(db) as conn:
        records = conn.execute("select * from events order by rowid").fetchall()
        assert records[:5] == [
            ("hi",),
            ("hello",),
            ("bye",),
            ("later",),
            ("now",),
        ]

    assert records[6:] == [("done",), ("ok",), ("bye",)]


def test_voice_timer_selection():
    with pytest.raises(ValueError, match="async voice timer"):
        run_agent(SOURCE, engine="sdk", omit_voice_timers=["__main__:entry"])
    with pytest.raises(ValueError, match="SDK"):
        run_agent(SOURCE.replace("aiohttp,", ""), omit_voice_timers=[TIMER])


@pytest.mark.parametrize(
    "endpoint",
    [
        "https://{participant}/events",
        "http://example.org/events",
        "https://example.org/{user}/events",
        "https://example.org/events?query",
        "https://example.org/setup",
    ],
)
def test_reject_invalid_endpoint_before_agent_start(endpoint):
    [(status, result)] = run_agent(
        "URL='https://example.invalid/events'\n" + SOURCE,
        engine="sdk",
        omit_voice_timers=[TIMER],
        env_extra={
            "LIVETXT_EVENT_URL": endpoint,
            "LIVETXT_SETUP_URL": "https://example.org/setup",
        },
        turns=[{"conversation": "c", "id": "1", "input": "hi", "model_frames": ["hi"]}],
    )
    assert status == 503 and "state" not in result, result
    assert "LIVETXT_EVENT_URL" in result["error"]


def test_unselected_timer_identifies_bundled_coroutine():
    source = """
import asyncio
from livekit import agents
from timers import Media

async def entry(ctx):
    session = agents.AgentSession(llm="openai/gpt-4o-mini")
    await session.start(agent=agents.Agent(instructions="hello"), room=ctx.room)
    asyncio.create_task(Media().watch("private value"), name="private task")

if __name__ == "__main__":
    agents.cli.run_app(agents.WorkerOptions(entrypoint_fnc=entry))
"""
    timers = """
import asyncio
class Media:
    async def watch(self, value):
        await asyncio.sleep(600)
    async def another(self):
        await asyncio.sleep(600)
"""
    [(code, result)] = run_agent(
        source,
        engine="sdk",
        extra_files={"timers.py": timers},
        omit_voice_timers=["timers:Media.another"],
        turns=[
            {"conversation": "c", "id": "one", "input": "hi", "model_frames": ["ok"]}
        ],
    )
    assert code == 409 and "state" not in result, result
    assert result["detail"] == "Still running after 5 seconds: timers:Media.watch"
