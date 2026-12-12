"""Live protocol connections, scripted model decisions, unchanged application source."""

import json
import secrets
import socket
import sys
import threading
from contextlib import contextmanager
from pathlib import Path

import httpx
import pytest
import uvicorn
from mcp.server.mcpserver import MCPServer, Context

from livetxt.testing import serve

ROOT = Path(__file__).resolve().parents[1]
CLI = Path(sys.executable).parent / "livetxt"


@contextmanager
def endpoint(transport, key):
    service = MCPServer("departments")
    calls = []

    @service.tool()
    async def catalog(query: str, ctx: Context) -> str:
        """Find a product."""
        await ctx.report_progress(1, 2, "Looking up")
        calls.append(("catalog", query))
        return query.upper()

    @service.tool()
    def invoice(query: str) -> str:
        """Get a reference."""
        calls.append(("invoice", query))
        return query[::-1]

    @service.tool()
    def shared(query: str) -> str:
        """Shared lookup."""
        calls.append(("shared", query))
        return "status " + query

    legacy = transport == "sse"
    app = (
        service.sse_app()
        if legacy
        else service.streamable_http_app(
            json_response=False, stateless_http=transport == "stream"
        )
    )

    async def authenticated(scope, receive, send):
        if (
            scope["type"] == "http"
            and dict(scope["headers"]).get(b"authorization") != key.encode()
        ):
            await send({"type": "http.response.start", "status": 403, "headers": []})
            await send({"type": "http.response.body", "body": b""})
            return
        await app(scope, receive, send)

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        server = uvicorn.Server(uvicorn.Config(authenticated, log_level="error"))
        t = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        t.start()
        try:
            yield (
                f"http://127.0.0.1:{sock.getsockname()[1]}/"
                + ("sse" if legacy else "mcp"),
                calls,
            )
        finally:
            server.should_exit = True
            t.join(10)


SOURCE = """
import os
from livekit.agents import Agent,AgentSession,AgentServer,cli,function_tool
from livekit.agents.llm import mcp

def remote(name):
    return mcp.MCPServerHTTP(os.environ["APP_URL"],allowed_tools=[name],headers={"Authorization":os.getenv("APP_AUTH")},transport_type=TRANSPORT)

def department(name):
    return mcp.MCPToolset(id=name,mcp_server=remote(name))

class Billing(Agent):
    def __init__(self):
        super().__init__(instructions="Billing",mcp_servers=[remote("invoice")])

class Front(Agent):
    def __init__(self):
        super().__init__(instructions="Front",tools=[department("catalog")])
    @function_tool
    async def switch(self):
        return Billing()

server=AgentServer()
@server.rtc_session()
async def entry(ctx):
    session=AgentSession(llm="openai/gpt-4o-mini",tools=[department("shared")])
    await session.start(agent=Front(),room=ctx.room)

if __name__=="__main__":
    cli.run_app(server)
"""


@contextmanager
def runner(tmp_path, monkeypatch, source, target, env):
    entry = tmp_path / "worker.py"
    entry.write_text(source)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("LIVETXT_MCP_URL", raising=False)
    monkeypatch.setenv("WRANGLER_SEND_METRICS", "false")
    if target == "workers":
        (tmp_path / "node_modules").symlink_to(ROOT / "node_modules")
        path = tmp_path / ".livetxt/mcp-test-dev/.dev.vars"
        path.parent.mkdir(parents=True)
        path.write_text("".join(f"{k}={v}\n" for k, v in env.items()))
    cmd = [
        CLI,
        "dev",
        entry,
        "--name",
        "mcp-test",
        "--simulate",
        "--target",
        target,
        "--engine",
        "sdk" if target == "python" else "portable",
    ]
    with serve(cmd, tmp_path) as url:
        yield url + "/v1/run"
    assert entry.read_text() == source


def post(url, state, i, name, **args):
    frames = [{"name": name, "args": args}]
    if name != "switch":
        frames.append("done")
    data = {
        "id": str(i),
        "conversation": "a",
        "input": "request " + str(i),
        "model_frames": frames,
    }
    if state:
        data["state"] = state
    return httpx.post(url, json=data, timeout=100, trust_env=False)


@pytest.mark.parametrize(
    "target,transport",
    [("workers", "stream"), ("python", "stateful"), ("python", "sse")],
)
def test_scope(tmp_path, monkeypatch, target, transport):
    key = secrets.token_hex(32)
    source = (
        "TRANSPORT="
        + repr("sse" if transport == "sse" else "streamable_http")
        + "\n"
        + SOURCE
    )
    with (
        endpoint(transport, key) as (remote, calls),
        runner(
            tmp_path, monkeypatch, source, target, {"APP_URL": remote, "APP_AUTH": key}
        ) as url,
    ):
        state = None
        for i, (name, value) in enumerate(
            [
                ("catalog", "ABC"),
                ("switch", None),
                ("invoice", "cba"),
                ("catalog", False),
                ("shared", "status abc"),
            ]
        ):
            args = {} if name == "switch" else {"query": "abc"}
            result = post(url, state, i, name, **args)
            assert key not in result.text
            assert result.status_code == 200, result.text[:320]
            data = result.json()
            state = data["state"]
            assert state["agent"] == ("Billing" if i else "Front")
            (event,) = [e for e in data["events"] if e["type"] == "tool"]
            assert event["is_error"] == (value is False), event
            if value:
                assert json.loads(event["output"])["text"] == value
            duplicate = post(url, state, i, name, **args).json()
            assert duplicate["duplicate"] and not duplicate["events"]
        assert calls == [("catalog", "abc"), ("invoice", "abc"), ("shared", "abc")]


def test_stdio(tmp_path, monkeypatch):
    service = tmp_path / "service.py"
    log = tmp_path / "calls"
    service.write_text("""
import os
from mcp.server.mcpserver import MCPServer, Context
server=MCPServer("local")
@server.tool()
def uppercase(query:str)->str:
    with open(os.environ["CALL_LOG"],"a") as f:
        f.write(query+"\\n")
    return query.upper()
if __name__=="__main__":
    server.run(transport="stdio")
""")
    source = """
from livekit.agents import Agent, AgentSession, WorkerOptions,cli,mcp
import os
async def entry(ctx):
    server=mcp.MCPServerStdio(command=os.environ["APP_PYTHON"],args=[os.environ["SERVICE"]],env={"CALL_LOG":os.environ["LOG_PATH"]})
    session=AgentSession(llm="openai/gpt-4o-mini",mcp_servers=[server])
    await session.start(agent=Agent(instructions="Help"),room=ctx.room)
if __name__=="__main__":
    cli.run_app(WorkerOptions(entrypoint_fnc=entry))
"""
    with runner(
        tmp_path,
        monkeypatch,
        source,
        "python",
        {"APP_PYTHON": sys.executable, "SERVICE": str(service), "LOG_PATH": str(log)},
    ) as url:
        state = None
        for i, text in enumerate(["hello", "again"]):
            result = post(url, state, i, "uppercase", query=text)
            assert result.status_code == 200, result.text[:360]
            data = result.json()
            state = data["state"]
            (tool,) = [e for e in data["events"] if e["type"] == "tool"]
            assert not tool["is_error"] and text.upper() in tool["output"]
            assert str(log) not in result.text
        assert log.read_text().splitlines() == ["hello", "again"]


TASK = (
    SOURCE.split("class Billing")[0]
    + """
from livekit.agents import AgentTask
class Review(AgentTask[str]):
    def __init__(self):
        super().__init__(instructions="Review",tools=[department("invoice")],mcp_servers=None)
    @function_tool
    async def accept(self):
        self.complete("approved")
    async def on_enter(self):
        await self.session.say("Reviewing")

class Desk(Agent):
    @function_tool
    async def start_review(self):
        return await Review()

server=AgentServer()
@server.rtc_session()
async def entry(ctx):
    session=AgentSession(llm="openai/gpt-4o-mini",mcp_servers=[remote("catalog")])
    await session.start(agent=Desk(instructions="Desk"),room=ctx.room)
if __name__=="__main__":
    cli.run_app(server)
"""
)


@pytest.mark.parametrize("target", ["workers", "python"])
def test_task_scope(tmp_path, monkeypatch, target):
    key = secrets.token_hex(32)
    source = "TRANSPORT='streamable_http'\n" + TASK
    with (
        endpoint("stream", key) as (remote, calls),
        runner(
            tmp_path, monkeypatch, source, target, {"APP_URL": remote, "APP_AUTH": key}
        ) as url,
    ):
        state = None
        for i, (name, agent) in enumerate(
            [
                ("start_review", "Review"),
                ("catalog", "Review"),
                ("invoice", "Review"),
                ("accept", "Desk"),
                ("invoice", "Desk"),
                ("catalog", "Desk"),
            ]
        ):
            args = {"query": "abc"} if name in ("catalog", "invoice") else {}
            result = post(url, state, i, name, **args)
            assert result.status_code == 200, (i, result.text[:250])
            data = result.json()
            state = data["state"]
            assert state["agent"] == agent, (i, data["messages"], state["agent"])
            assert state["waiting"] == (agent == "Review")
            if args:
                (tool,) = [
                    e
                    for e in data["events"]
                    if e["type"] == "tool" and e["name"] == name
                ]
                assert tool["is_error"] == (i in (1, 4))
        assert calls == [("invoice", "abc"), ("catalog", "abc")]


@pytest.mark.parametrize("target", ["workers", "python"])
def test_collision(tmp_path, monkeypatch, target):
    key = secrets.token_hex(32)
    source = "TRANSPORT='streamable_http'\n" + SOURCE.replace(
        'department("catalog")', 'department("shared")'
    )
    with (
        endpoint("stream", key) as (remote, calls),
        runner(
            tmp_path, monkeypatch, source, target, {"APP_URL": remote, "APP_AUTH": key}
        ) as url,
    ):
        result = post(url, None, 0, "shared", query="abc")
        assert result.status_code == 409 and "state" not in result.json(), result.text[
            :250
        ]
        assert not calls


@contextmanager
def paged():
    """Protocol double permits removal between turns and a cursor cycle."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    state = {"calls": [], "revoke": False, "cycle": False}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-length"])))
            method = body["method"]
            if method == "initialize":
                value = {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "local", "version": "1"},
                }
            elif method == "notifications/initialized":
                self.send_response(202)
                self.end_headers()
                return
            elif method == "tools/list":
                second = body.get("params", {}).get("cursor") == "more"
                name = "invoice" if second else "shared"
                value = {
                    "tools": [
                        {
                            "name": name,
                            "description": "changed"
                            if state["revoke"] and second
                            else "approved",
                            "inputSchema": {
                                "type": "object",
                                "properties": {"query": {"type": "string"}},
                            },
                        }
                    ]
                }
                if not second or state["cycle"]:
                    value["nextCursor"] = "more"
            else:
                assert method == "tools/call"
                state["calls"].append(body["params"]["name"])
                value = {"content": [{"type": "text", "text": "recorded"}]}
            raw = json.dumps(
                {"jsonrpc": "2.0", "id": body["id"], "result": value}
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/mcp", state
        finally:
            server.shutdown()
            thread.join()


@pytest.mark.parametrize("target", ["workers", "python"])
def test_catalog_change(tmp_path, monkeypatch, target):
    source = "TRANSPORT='streamable_http'\n" + SOURCE.replace(
        'department("catalog")', 'department("invoice")'
    )
    with (
        paged() as (remote, api),
        runner(
            tmp_path,
            monkeypatch,
            source,
            target,
            {"APP_URL": remote, "APP_AUTH": "local"},
        ) as url,
    ):
        first = post(url, None, 1, "invoice", query="abc")
        assert first.status_code == 200, first.text[:200]
        api["revoke"] = True
        changed = post(url, first.json()["state"], 2, "invoice", query="abc")
        assert changed.status_code == 409 and "state" not in changed.json(), (
            changed.text[:200]
        )
        api["cycle"] = True
        invalid = post(url, None, 3, "invoice", query="abc")
        assert invalid.status_code == 502 and "state" not in invalid.json(), (
            invalid.text[:200]
        )
        assert api["calls"] == ["invoice"]


def test_custom_resolver(tmp_path, monkeypatch):
    source = (
        ("TRANSPORT='streamable_http'\n" + SOURCE)
        .replace(
            "def remote(name):",
            """
async def resolve(ctx:mcp.MCPToolResultContext):
    return ctx.tool_name + ":" + ctx.result.content[0].text

def remote(name):""",
        )
        .replace(
            "transport_type=TRANSPORT",
            "transport_type=TRANSPORT,tool_result_resolver=resolve",
        )
    )
    key = secrets.token_hex(32)
    with (
        endpoint("stateful", key) as (remote, calls),
        runner(
            tmp_path,
            monkeypatch,
            source,
            "python",
            {"APP_URL": remote, "APP_AUTH": key},
        ) as url,
    ):
        result = post(url, None, 1, "catalog", query="abc")
        assert result.status_code == 200, result.text[:230]
        (tool,) = [e for e in result.json()["events"] if e["type"] == "tool"]
        assert tool["output"] == "catalog:ABC", tool
        assert calls == [("catalog", "abc")]


def test_automatic_routing(tmp_path):
    import subprocess

    entry = tmp_path / "worker.py"
    for call, expected in [
        ("mcp.MCPServerHTTP('https://example.invalid/mcp')", "workers / portable"),
        ("mcp.MCPServerHTTP('https://example.invalid/sse')", "cloudflare / sdk"),
        (
            "mcp.MCPServerHTTP('https://example.invalid/api',transport_type='sse')",
            "cloudflare / sdk",
        ),
        ("mcp.MCPServerStdio('demo',[])", "cloudflare / sdk"),
    ]:
        entry.write_text("from livekit.agents import mcp\nserver=" + call + "\n")
        plan = subprocess.run(
            [CLI, "deploy", entry, "--plan"],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            check=True,
        )
        assert expected in plan.stdout
    subprocess.run(
        [CLI, "build", entry, "--target", "cloudflare", "--engine", "sdk"],
        cwd=tmp_path,
        check=True,
    )
    (dockerfile,) = (tmp_path / ".livetxt").glob("*/Dockerfile")
    assert "mcp==2.3.0" in dockerfile.read_text()


def test_installed_sdk_scope_oracle(tmp_path, monkeypatch):
    """Direct roomless SDK baseline, without LiveTxt's generated runner."""
    import asyncio

    from livekit.agents import AgentSession, llm

    class Offline(llm.LLM):
        def chat(self, **kwargs):
            raise AssertionError("No inference is required for the catalog oracle")

    async def check():
        import runpy

        worker = tmp_path / "voice_worker.py"
        worker.write_text(SOURCE)
        ns = runpy.run_path(str(worker), init_globals={"TRANSPORT": "streamable_http"})
        async with AgentSession(
            llm=Offline(), tools=[ns["department"]("shared")]
        ) as session:
            await session.start(agent=ns["Front"]())

            def active():
                return {
                    t.info.name: t
                    for t in llm.ToolContext(session._activity.tools).flatten()
                }

            assert set(active()) == {"catalog", "switch", "shared"}
            assert (
                json.loads(await active()["catalog"](raw_arguments={"query": "abc"}))[
                    "text"
                ]
                == "ABC"
            )
            session.update_agent(ns["Billing"]())
            await session._update_activity_atask
            assert set(active()) == {"invoice", "shared"}
            for name, expected in (("invoice", "cba"), ("shared", "status abc")):
                assert (
                    json.loads(await active()[name](raw_arguments={"query": "abc"}))[
                        "text"
                    ]
                    == expected
                )

    key = secrets.token_hex(32)
    with endpoint("stateful", key) as (remote, calls):
        monkeypatch.setenv("APP_URL", remote)
        monkeypatch.setenv("APP_AUTH", key)
        asyncio.run(asyncio.wait_for(check(), 30))
        assert calls == [("catalog", "abc"), ("invoice", "abc"), ("shared", "abc")]


@pytest.mark.parametrize("target", ["workers", "python"])
def test_live_update_and_empty_filter(tmp_path, monkeypatch, target):
    source = "TRANSPORT='streamable_http'\n" + SOURCE.replace(
        "    @function_tool\n    async def switch(self):",
        """
    async def on_enter(self):
        empty = mcp.MCPServerHTTP(os.environ["APP_URL"],allowed_tools=[],headers={"Authorization":os.getenv("APP_AUTH")})
        await self.update_tools([department("invoice"),mcp.MCPToolset(id="empty",mcp_server=empty)])
    @function_tool
    async def switch(self):""",
    )
    key = secrets.token_hex(32)
    with (
        endpoint("stream", key) as (remote, calls),
        runner(
            tmp_path, monkeypatch, source, target, {"APP_URL": remote, "APP_AUTH": key}
        ) as url,
    ):
        first = post(url, None, 1, "invoice", query="abc")
        assert first.status_code == 200, first.text[:200]
        denied = post(url, first.json()["state"], 2, "catalog", query="abc")
        assert denied.status_code == 200, denied.text[:200]
        (item,) = [e for e in denied.json()["events"] if e["type"] == "tool"]
        assert item["is_error"]
        assert calls == [("invoice", "abc")]


@pytest.mark.parametrize(
    "target,transport", [("workers", "stream"), ("python", "stateful")]
)
def test_bounded_progress(tmp_path, monkeypatch, target, transport):
    key = secrets.token_hex(32)
    source = "TRANSPORT='streamable_http'\n" + SOURCE.replace(
        "mcp_server=remote(name)",
        'mcp_server=remote(name),tool_options={"catalog":mcp.MCPToolOptions(report_progress=True)}',
    )
    with (
        endpoint(transport, key) as (remote, calls),
        runner(
            tmp_path,
            monkeypatch,
            source,
            target,
            {"APP_URL": remote, "APP_AUTH": key, "LIVETXT_MCP_PROGRESS": "events"},
        ) as url,
    ):
        result = post(url, None, 0, "catalog", query="abc")
        assert result.status_code == 200, result.text[:300]
        data = result.json()
        assert [e for e in data["events"] if e["type"] == "mcp_progress"] == [
            dict(
                type="mcp_progress",
                name="catalog",
                toolset="catalog",
                progress=1,
                total=2,
                message="Looking up",
            )
        ], data["events"]
        duplicate = post(url, data["state"], 0, "catalog", query="abc").json()
        assert duplicate["duplicate"] and not duplicate["events"]
        second = post(url, data["state"], 1, "shared", query="xyz").json()
        assert second["messages"] == ["done"] and not any(
            e["type"] == "mcp_progress" for e in second["events"]
        )
        assert calls == [("catalog", "abc"), ("shared", "xyz")]
