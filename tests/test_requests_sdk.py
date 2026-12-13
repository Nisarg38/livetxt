"""SDK replay for synchronous lookups and policy refusals."""

import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest
from agent_harness import run_agent

from livetxt.cli import main

SOURCE = """
from livekit.agents import AgentSession, Agent, AgentServer, cli, function_tool
import asyncio
import requests
from requests.exceptions import HTTPError
app = AgentServer()

@app.rtc_session()
async def entry(ctx):
    @function_tool
    async def load(q: str) -> str:
        try:
            resp = await asyncio.to_thread(requests.get, URL, params={"q":q})
            resp.raise_for_status()
            return resp.json()["value"] + resp.headers["X-Count"]
        except HTTPError as exc:
            return str(exc.response.status_code)
    await AgentSession(llm="openai/gpt-4o-mini").start(agent=Agent(instructions="go", tools=[load]))
if __name__ == "__main__":
    cli.run_app(app)
"""


def query(name):
    return {
        "input": name,
        "model_frames": [{"name": "load", "args": {"q": name}}, "done"],
    }


def test_cold_lookup_and_denials():
    hits = []

    class Store(BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(self.path)
            if self.path.endswith("absent"):
                self.send_error(404)
                return
            if self.path.endswith("redirect"):
                self.send_response(302)
                self.send_header("Location", "/target")
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("X-Count", str(len(hits)))
            self.end_headers()
            self.wfile.write(b'{"value":"book"}')

    with HTTPServer(("127.0.0.1", 0), Store) as service:
        thread = threading.Thread(target=service.serve_forever, daemon=True)
        thread.start()
        try:
            url = f"http://127.0.0.1:{service.server_port}/"
            rows = run_agent(
                f"URL={url!r}\n" + SOURCE,
                engine="sdk",
                turns=[query("a b"), query("absent"), query("redirect")],
            )
            assert [status for status, _ in rows] == [200, 200, 409], rows
            assert "state" not in rows[-1][1]
            assert [
                event["output"]
                for _, body in rows[:2]
                for event in body["events"]
                if event["type"] == "tool"
            ] == ["book1", "404"]
            assert hits == ["/?q=a+b", "/?q=absent", "/?q=redirect"]
        finally:
            service.shutdown()
            thread.join()


@pytest.mark.parametrize(
    "expr",
    ["requests.Session()", "requests.post('http://127.0.0.1:1/unbound',json={'id':1})"],
)
def test_unsupported_cannot_be_swallowed(expr):
    source = SOURCE.replace(
        'await asyncio.to_thread(requests.get, URL, params={"q":q})', expr
    ).replace(
        "except HTTPError as exc:",
        "except Exception as exc:\n            return 'caught'\n        except HTTPError as exc:",
    )
    [(code, body)] = run_agent(source, engine="sdk", turns=[query("test")])
    assert code == 409 and "state" not in body


def test_sdk_selection(tmp_path, monkeypatch, capsys):
    worker = tmp_path / "worker.py"
    worker.write_text(SOURCE)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", ["livetxt", "deploy", str(worker), "--plan"])
    main()
    assert "cloudflare / sdk" in capsys.readouterr().out
    monkeypatch.setattr(
        sys,
        "argv",
        ["livetxt", "build", str(worker), "--target", "cloudflare", "--engine", "sdk"],
    )
    main()
    [recipe] = Path(".livetxt").glob("*/Dockerfile")
    assert "requests==" in recipe.read_text()


def test_mixed_requests_and_httpx_refuse_overlap(tmp_path, monkeypatch):
    import asyncio
    import importlib.util

    from livetxt.cli import build

    worker = tmp_path / "worker.py"
    worker.write_text(SOURCE)
    monkeypatch.chdir(tmp_path)
    root = build(worker, "mixed", target="python", engine="sdk")
    spec = importlib.util.spec_from_file_location("mixed", root / "main.py")
    runtime = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(runtime)

    async def check():
        entered, release = asyncio.Event(), asyncio.Event()
        calls = []

        async def backend(url, **kw):
            calls.append((url, asyncio.get_running_loop()))
            entered.set()
            await release.wait()
            return runtime.NS(status=200, content=b"ok", headers={}, text=text)

        async def text():
            return "ok"

        runtime.fetch = backend
        turn = runtime.NS(
            env=runtime.NS(LIVETXT_ACTION_URL=None),
            setup=[],
            journal=runtime.NS(),
            setup_index=0,
            restore_setup=False,
            in_setup=lambda: True,
            fault=None,
        )
        turn.reject = lambda exc: runtime.Turn.reject(turn, exc)
        turn.fail = lambda exc: runtime.Turn.fail(turn, exc)
        http = runtime.http_adapter(turn)
        turn.modules = {"httpx": http}
        runtime.install_requests(turn)
        first = asyncio.create_task(
            asyncio.to_thread(turn.modules["requests"].get, "http://127.0.0.1/first")
        )
        await asyncio.wait_for(entered.wait(), 5)
        try:
            with pytest.raises(runtime.Failure, match="Overlapping"):
                await http.AsyncClient().get("http://127.0.0.1/second")
        finally:
            release.set()
            await first
        assert turn.fault.status == 409
        assert calls == [("http://127.0.0.1/first", asyncio.get_running_loop())]

    asyncio.run(check())


def test_aiohttp_lookup_context_and_cold_replay():
    source = (
        SOURCE.replace(
            "import requests\nfrom requests.exceptions import HTTPError",
            "import aiohttp\nfrom aiohttp import ClientError as HTTPError",
        )
        .replace(
            'resp = await asyncio.to_thread(requests.get, URL, params={"q":q})\n            resp.raise_for_status()\n            return resp.json()["value"] + resp.headers["X-Count"]',
            """async with aiohttp.ClientSession() as client:
                async with client.get(URL,params={"q":q}) as resp:
                    resp.raise_for_status()
                    return (await resp.json())["value"] + resp.headers["x-count"]""",
        )
        .replace("str(exc.response.status_code)", "str(exc.status)")
    )
    hits = []

    class Store(BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(self.path)
            if self.path.endswith("absent"):
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("X-Count", str(len(hits)))
            self.end_headers()
            self.wfile.write(b'{"value":"item"}')

    with HTTPServer(("127.0.0.1", 0), Store) as service:
        thread = threading.Thread(target=service.serve_forever, daemon=True)
        thread.start()
        try:
            url = f"http://127.0.0.1:{service.server_port}/"
            rows = run_agent(
                f"URL={url!r}\n" + source,
                engine="sdk",
                turns=[query("a b"), query("absent")],
            )
            assert [status for status, _ in rows] == [200, 200], rows
            assert [
                e["output"]
                for _, body in rows
                for e in body["events"]
                if e["type"] == "tool"
            ] == ["item1", "404"]
            assert hits == ["/?q=a+b", "/?q=absent"]
        finally:
            service.shutdown()
            thread.join()
