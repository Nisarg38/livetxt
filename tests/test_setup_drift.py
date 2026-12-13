"""An app's fallback should never turn a mismatched setup tape into success."""

import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest
from agent_harness import run_agent

WORKER = """
import os
import httpx
from livekit import agents

async def entry(ctx):
    try:
        async with httpx.AsyncClient() as client:
            await client.get(os.getenv("CATALOG_URL"))
    except Exception:
        pass
    await agents.AgentSession(llm="openai/gpt-4o-mini").start(
        agent=agents.Agent(instructions="test"), room=ctx.room
    )

if __name__=="__main__":
    agents.cli.run_app(agents.WorkerOptions(entrypoint_fnc=entry))
"""


@pytest.mark.parametrize("engine", ["portable", "sdk"])
def test_changed_setup_url_cannot_be_swallowed(monkeypatch, engine):
    hits = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(self.path)
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"ok")

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:

            def turns():
                for path in ("original", "changed"):
                    monkeypatch.setenv(
                        "CATALOG_URL", f"http://127.0.0.1:{server.server_port}/{path}"
                    )
                    yield {"input": "hello", "model_frames": ["ok"]}

            rows = run_agent(WORKER, engine=engine, turns=turns())
        finally:
            server.shutdown()
            thread.join()

    assert hits == ["/original"]
    assert [status for status, _ in rows] == [200, 409]
    assert "state" not in rows[1][1]


@pytest.mark.parametrize("phase", ["setup", "replay"])
def test_caught_random_mismatch_rejects_turn(monkeypatch, phase):
    source = """
import os
import random
from collections import deque
from livekit import agents

def draw():
    try:
        if os.getenv("DRAW_MODE") == "changed":
            random.randint(2, 2)
    except Exception:
        pass
    random.randint(1, 1)

class App(agents.Agent):
    def __init__(self):
        super().__init__(instructions="test")
        self.pending = deque([1])

    async def llm_node(self, chat_ctx, tools, model_settings):
        if PHASE == "replay":
            draw()
        yield "ok"

async def entry(ctx):
    if PHASE == "setup":
        try:
            random.randint(1, int(os.getenv("DRAW_LIMIT")))
        except Exception:
            pass
    await agents.AgentSession(llm="openai/gpt-4o-mini").start(agent=App())

if __name__=="__main__":
    agents.cli.run_app(agents.WorkerOptions(entrypoint_fnc=entry))
"""

    def turns():
        for limit, mode in (("1", "normal"), ("2", "changed")):
            monkeypatch.setenv("DRAW_MODE", mode)
            monkeypatch.setenv("DRAW_LIMIT", limit)
            yield {"input": "hello"}

    first, second = run_agent(f"PHASE={phase!r}\n" + source, turns=turns())
    assert first[0] == 200 and first[1]["state"]["mode"] == "replay", first
    assert second[0] == 409 and "state" not in second[1], second
