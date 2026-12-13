"""A signed first-turn initialization must survive loss of its HTTP reply."""

import json
import secrets
import sqlite3
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest
from agent_harness import run_agent

from livetxt.action_protocol import action_headers, session_headers
from livetxt.receipts import (
    ActionConflict,
    ActionDenied,
    TextBinding,
    transact,
    transact_setup,
)

SOURCE = """
from livekit import agents
import aiohttp

async def entry(ctx):
    try:
        async with aiohttp.ClientSession() as api:
            async with api.post(URL, json={"job": ctx.job.id}) as r:
                ticket = await r.json()
    except Exception:
        ticket = {"ticket": "fallback"}
    await agents.AgentSession(llm="openai/gpt-4o-mini",userdata=ticket).start(
        agent=agents.Agent(instructions="hello"),room=ctx.room
    )

if __name__ == "__main__":
    agents.cli.run_app(agents.WorkerOptions(entrypoint_fnc=entry))
"""


@pytest.mark.parametrize("client", ["aiohttp", "requests", "httpx"])
def test_bound_setup(tmp_path, client):
    exercise_setup(tmp_path, client, run_agent)


def exercise_setup(tmp_path, client, dispatch):
    database = tmp_path / "store.db"
    session = secrets.token_hex(16)
    key = secrets.token_hex(32)
    secret = secrets.token_hex(32)
    attempts = []
    grants = {session}

    def authorize(db, scope, sid):
        return TextBinding("account", sid) if sid in grants else None

    def save(db, owner, data):
        db.execute("CREATE TABLE IF NOT EXISTS tickets(job TEXT)")
        row = db.execute("INSERT INTO tickets VALUES(?)", (data["job"],))
        return {"ticket": row.lastrowid}

    class Receiver(BaseHTTPRequestHandler):
        def do_POST(self):
            attempts.append(self.headers["idempotency-key"])
            try:
                result = transact_setup(
                    database,
                    secret,
                    self.headers,
                    self.rfile.read(int(self.headers["content-length"])),
                    endpoint=url,
                    authorize=authorize,
                    apply=save,
                )
            except ActionDenied:
                return self.send_error(403)
            except ActionConflict:
                return self.send_error(409)
            if len(attempts) == 1:
                self.close_connection = True
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(result).encode())

    with HTTPServer(("127.0.0.1", 0), Receiver) as server:
        url = f"http://127.0.0.1:{server.server_port}/setup"
        env = {
            "LIVETXT_SESSION_KEY": key,
            "LIVETXT_SETUP_URL": url,
            "LIVETXT_ACTION_KEY": secret,
        }
        source = f"URL={url!r}\n" + SOURCE
        engine = "portable" if client == "httpx" else "sdk"
        if client != "aiohttp":
            start = source.index("        async with aiohttp")
            end = source.index("    except", start)
            call = (
                '        ticket = requests.post(URL, json={"job": ctx.job.id}).json()'
                if client == "requests"
                else '        async with httpx.AsyncClient() as api:\n            ticket = (await api.post(URL, json={"job": ctx.job.id})).json()'
            )
            source = (
                source[:start].replace("import aiohttp", f"import {client}")
                + call
                + "\n"
                + source[end:]
            )
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def run(expected, **changes):
            req = {
                "conversation": "test",
                "id": "one",
                "input": "hi",
                "model_frames": ["ok"],
            }
            req.update(changes)
            req["_headers"] = session_headers(key, "/v1/run", session, req)
            [(code, body)] = dispatch(source, engine=engine, env_extra=env, turns=[req])
            assert code == expected, body
            if code != 200:
                assert "state" not in body
                return
            assert body["state"]["userdata"] == {"ticket": 1}
            return body["state"]

        try:
            [(status, denied)] = dispatch(
                source,
                engine=engine,
                env_extra={**env, "LIVETXT_SESSION_KEY": None},
                turns=[
                    {
                        "input": "hello",
                        "conversation": "test",
                        "id": "fake",
                        "_text_session": session,
                        "model_frames": ["bad"],
                    }
                ],
            )
            assert status == 403 and "state" not in denied and not attempts, denied
            run(503)
            run(409, input="changed")
            state = run(200)
            env["LIVETXT_ACTION_KEY"] = None
            run(200, id="two", state=state)
            env["LIVETXT_ACTION_KEY"] = secret
            assert len(attempts) == 3 and len(set(attempts)) == 1
            grants.clear()
            run(403)
            with sqlite3.connect(database) as db:
                assert db.execute("SELECT count(*) FROM tickets").fetchone() == (1,)
        finally:
            server.shutdown()
            thread.join()


def test_setup_domain(tmp_path):
    secret = secrets.token_hex(32)
    req = {
        "_text_session": secrets.token_hex(16),
        "channel": "http",
        "conversation": "c",
        "from": "a",
        "to": "b",
        "id": "1",
        "input": "hi",
    }
    url = "https://example.invalid/start"
    args = (secret, req, b"{}")
    headers = action_headers(*args, setup_endpoint=url)
    ordinary = action_headers(*args)
    assert ordinary["idempotency-key"] != headers["idempotency-key"]

    def authorize(db, scope, sid):
        return TextBinding("account", sid)

    db = tmp_path / "store"
    with pytest.raises(ActionDenied):
        transact(db, secret, headers, b"{}", authorize_session=authorize, apply=None)
    for sent, endpoint in [(ordinary, url), (headers, url + "/other")]:
        with pytest.raises(ActionDenied):
            transact_setup(
                db,
                secret,
                sent,
                b"{}",
                endpoint=endpoint,
                authorize=authorize,
                apply=None,
            )


def test_worker_setup(tmp_path):
    """Run the HTTPX case on actual workerd with a fresh runtime each time."""
    import sys
    from pathlib import Path

    import httpx

    from livetxt.testing import serve

    (tmp_path / "node_modules").symlink_to(
        Path(__file__).resolve().parents[1] / "node_modules"
    )
    envfile = tmp_path / ".livetxt/setup-dev/.dev.vars"
    envfile.parent.mkdir(parents=True)
    worker = tmp_path / "worker.py"
    cli = Path(sys.executable).parent / "livetxt"
    dev_key = secrets.token_hex(32)

    def dispatch(source, *, engine, env_extra, turns):
        worker.write_text(source)
        envfile.write_text(
            "".join(
                f"{k}={v}\n"
                for k, v in {**env_extra, "LIVETXT_KEY": dev_key}.items()
                if v
            )
        )
        with serve(
            [cli, "dev", worker, "--name", "setup", "--simulate"], tmp_path
        ) as host:
            [req] = turns
            r = httpx.post(
                host + "/v1/run",
                headers=req.pop("_headers", {}),
                json=req,
                trust_env=False,
                timeout=30,
            )
            return [(r.status_code, r.json())]

    exercise_setup(tmp_path, "httpx", dispatch)


@pytest.mark.parametrize(
    "phase, expected", [("overlap", 503), ("after", 409), ("redirect", 422)]
)
def test_setup_refuses_incompatible_binding(phase, expected):
    key = secrets.token_hex(32)
    endpoint = "http://127.0.0.1:1/start"
    settings = {
        "LIVETXT_SESSION_KEY": key,
        "LIVETXT_ACTION_KEY": secrets.token_hex(32),
        "LIVETXT_SETUP_URL": endpoint,
        "LIVETXT_ACTION_URL": endpoint if phase == "overlap" else None,
    }
    worker = """
import httpx
from livekit import agents
async def entry(ctx):
    session = agents.AgentSession(llm="openai/gpt-4o-mini")
    agent = agents.Agent(instructions="hello")
    if PHASE=="after":
        await session.start(agent=agent)
    try:
        async with httpx.AsyncClient(follow_redirects=PHASE=="redirect") as client:
            await client.post(URL, json={})
    except Exception:
        pass
    if PHASE!="after":
        await session.start(agent=agent)
if __name__ == "__main__":
    agents.cli.run_app(agents.WorkerOptions(entrypoint_fnc=entry))
"""
    request = {"conversation": "c", "id": "1", "input": "hello", "model_frames": ["ok"]}
    request["_headers"] = session_headers(
        key, "/v1/run", secrets.token_hex(16), request
    )
    [(code, result)] = run_agent(
        f"PHASE={phase!r}\nURL={endpoint!r}\n" + worker,
        env_extra=settings,
        turns=[request],
    )
    assert code == expected and "state" not in result, result


@pytest.mark.parametrize("change", ["endpoint", "message_id"])
def test_initializer_cannot_reuse_unrelated_receipt(tmp_path, change):
    secret = secrets.token_hex(32)
    req = {
        "_text_session": secrets.token_hex(16),
        "channel": "http",
        "from": "a",
        "to": "b",
        "conversation": "c",
        "input": "hi",
        "id": "1",
    }
    url = "https://example.invalid/a"
    applied = []

    def submit(endpoint, message):
        payload = b'{"type":"start"}'
        headers = action_headers(secret, message, payload, setup_endpoint=endpoint)

        def create(db, principal, data):
            applied.append(endpoint)
            return {"ticket": len(applied)}

        return transact_setup(
            tmp_path / "shared",
            secret,
            headers,
            payload,
            endpoint=endpoint,
            authorize=lambda db, scope, sid: TextBinding("account", sid),
            apply=create,
        )

    assert submit(url, req) == {"ticket": 1}
    with pytest.raises(ActionConflict):
        submit(
            url + "/other" if change == "endpoint" else url,
            req if change == "endpoint" else {**req, "id": "2"},
        )
    assert applied == [url]


def test_read_then_duplicate_initializer():
    hits = []

    class Service(BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(("GET", self.headers.get("x-livetxt-signature") is not None))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"{}")

        def do_POST(self):
            hits.append(("POST", self.headers.get("x-livetxt-signature") is not None))
            self.rfile.read(int(self.headers["content-length"]))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"{}")

    worker = """
import httpx
from livekit import agents
async def entry(ctx):
    async with httpx.AsyncClient() as api:
        await api.get(URL)
        await api.post(URL,json={})
        try:
            await api.post(URL,json={})
        except Exception:
            pass
    await agents.AgentSession(llm="openai/gpt-4o-mini").start(agent=agents.Agent(instructions="hello"))
if __name__=="__main__":
    agents.cli.run_app(agents.WorkerOptions(entrypoint_fnc=entry))
"""
    with HTTPServer(("127.0.0.1", 0), Service) as server:
        url = f"http://127.0.0.1:{server.server_port}/setup"
        key = secrets.token_hex(32)
        env = {
            "LIVETXT_SESSION_KEY": key,
            "LIVETXT_SETUP_URL": url,
            "LIVETXT_ACTION_KEY": secrets.token_hex(32),
        }
        request = {
            "conversation": "test",
            "id": "one",
            "input": "hi",
            "model_frames": ["ok"],
        }
        request["_headers"] = session_headers(
            key, "/v1/run", secrets.token_hex(16), request
        )
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            [(code, result)] = run_agent(
                f"URL={url!r}\n" + worker, env_extra=env, turns=[request]
            )
        finally:
            server.shutdown()
            thread.join()
    assert code == 409 and "state" not in result, result
    assert hits == [("GET", False), ("POST", True)]
