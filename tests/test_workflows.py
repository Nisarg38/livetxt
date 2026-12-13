"""End-to-end tests for state, handoffs, model requests and transport behavior."""

from __future__ import annotations

import contextlib
import itertools
import json
import os
import sys
import threading
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

import pytest
from agent_harness import CLEAN_REPO

from livetxt.testing import serve

LOCAL_OPENER = build_opener(ProxyHandler({}))


@pytest.fixture(autouse=True)
def workspace(tmp_path, monkeypatch):
    global APPS
    APPS = tmp_path
    (tmp_path / "node_modules").symlink_to(CLEAN_REPO / "node_modules")
    monkeypatch.setenv("WRANGLER_SEND_METRICS", "false")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("LIVETXT_BASE_URL", raising=False)


@contextlib.contextmanager
def run_server(app, *, target, engine, dev, simulate=False, env_extra=None):
    assert dev
    cmd = [
        str(Path(sys.executable).parent / "livetxt"),
        "dev",
        str(app),
        "--target",
        target,
        "--engine",
        engine,
    ]
    if simulate:
        cmd.append("--simulate")
    from unittest.mock import patch

    directory = APPS
    if target == "workers" and env_extra:
        from livetxt.cli import build

        with contextlib.chdir(APPS):
            directory = build(
                app,
                "support",
                dev=True,
                simulate=simulate,
                target=target,
                engine=engine,
            )
            with (directory / ".dev.vars").open("a") as bindings:
                for name, value in env_extra.items():
                    bindings.write(f"\n{name}={json.dumps(value)}\n")
        cmd = [
            str(CLEAN_REPO / "node_modules/.bin/wrangler"),
            "dev",
            "--local",
            "--ip",
            "127.0.0.1",
            "--show-interactive-dev-session=false",
        ]
    with patch.dict(os.environ, env_extra or {}), serve(cmd, directory) as url:
        yield url


class LoopbackServer:
    """Generic programmable loopback HTTP server recording every request."""

    def __init__(
        self, responder: Callable[[dict[str, Any]], tuple[int, dict[str, str], bytes]]
    ):
        self.responder = responder
        self.requests: list[dict[str, Any]] = []
        self._lock = threading.Lock()

        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                pass

            def handle_any(self):
                if (self.headers.get("Transfer-Encoding") or "").lower() == "chunked":
                    buf = bytearray()
                    while True:
                        line = self.rfile.readline()
                        size = int(line.strip().split(b";", 1)[0], 16)
                        if size == 0:
                            self.rfile.readline()
                            break
                        buf.extend(self.rfile.read(size))
                        self.rfile.read(2)
                    raw = bytes(buf)
                else:
                    length = int(self.headers.get("Content-Length", "0") or "0")
                    raw = self.rfile.read(length) if length else b""
                if (self.headers.get("Content-Encoding") or "").lower() == "gzip":
                    import gzip

                    raw = gzip.decompress(raw)
                rec = {
                    "method": self.command,
                    "path": self.path,
                    "headers": {k.lower(): v for k, v in self.headers.items()},
                    "raw": raw,
                    "json": None,
                }
                if raw:
                    try:
                        rec["json"] = json.loads(raw.decode("utf-8", errors="replace"))
                    except ValueError:
                        pass
                with outer._lock:
                    outer.requests.append(rec)
                    status, headers, body = outer.responder(rec)
                self.send_response(status)
                for k, v in headers.items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = do_HEAD = handle_any

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._server.server_port
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *args):
        self._server.shutdown()
        self._server.server_close()


class MockOpenAIServer(LoopbackServer):
    """Loopback OpenAI-compatible Chat Completions server (supports both JSON and SSE streaming)."""

    def __init__(
        self,
        responses: list[dict[str, Any] | Callable[[dict[str, Any]], dict[str, Any]]],
    ):
        self._queue = list(responses)
        self._idx = 0
        super().__init__(self._respond)

    @property
    def completion_requests(self) -> list[dict[str, Any]]:
        return [
            r
            for r in self.requests
            if r["method"] == "POST" and r["path"].endswith("/chat/completions")
        ]

    def _respond(self, rec: dict[str, Any]):
        if rec["method"] == "GET" and rec["path"].endswith("/models"):
            return (
                200,
                {"Content-Type": "application/json"},
                json.dumps({"data": []}).encode(),
            )
        if self._idx >= len(self._queue):
            body = json.dumps(
                {"error": {"message": "No more mock LLM responses"}}
            ).encode()
            return 500, {"Content-Type": "application/json"}, body
        spec = self._queue[self._idx]
        self._idx += 1
        if callable(spec):
            spec = spec(rec)
        if "http_status" in spec:
            return (
                spec["http_status"],
                {"Content-Type": "application/json"},
                json.dumps(spec.get("body", {"error": "forced"})).encode(),
            )
        req_json = rec["json"] or {}
        stream = bool(req_json.get("stream"))
        msg: dict[str, Any] = {"role": "assistant"}
        finish_reason = spec.get("finish_reason", "stop")
        if "tool_calls" in spec:
            msg["content"] = spec.get("content", None)
            msg["tool_calls"] = spec["tool_calls"]
            finish_reason = spec.get("finish_reason", "tool_calls")
        else:
            msg["content"] = spec.get("content", "")

        if not stream:
            payload = {
                "id": f"chatcmpl-{self._idx}",
                "object": "chat.completion",
                "created": 1700000000,
                "model": req_json.get("model", "mock-model"),
                "choices": [
                    {"index": 0, "message": msg, "finish_reason": finish_reason}
                ],
                "usage": {
                    "prompt_tokens": 10,
                    "completion_tokens": 5,
                    "total_tokens": 15,
                },
            }
            return (
                200,
                {"Content-Type": "application/json"},
                json.dumps(payload).encode(),
            )

        chunks = []
        delta: dict[str, Any] = {"role": "assistant"}
        if msg.get("content"):
            delta["content"] = msg["content"]
        if "tool_calls" in msg:
            delta["tool_calls"] = [
                {"index": i, **tc} for i, tc in enumerate(msg["tool_calls"])
            ]
        chunks.append(
            {
                "id": f"chatcmpl-{self._idx}",
                "object": "chat.completion.chunk",
                "created": 1700000000,
                "model": req_json.get("model", "mock-model"),
                "choices": [{"index": 0, "delta": delta, "finish_reason": None}],
            }
        )
        chunks.append(
            {
                "id": f"chatcmpl-{self._idx}",
                "object": "chat.completion.chunk",
                "created": 1700000000,
                "model": req_json.get("model", "mock-model"),
                "choices": [{"index": 0, "delta": {}, "finish_reason": finish_reason}],
            }
        )
        sse = "".join(f"data: {json.dumps(c)}\n\n" for c in chunks) + "data: [DONE]\n\n"
        return 200, {"Content-Type": "text/event-stream"}, sse.encode()


def http_post(
    url: str,
    body: Any,
    *,
    headers: dict[str, str] | None = None,
    raw_bytes: bytes | None = None,
    timeout: float = 30,
) -> tuple[int, dict[str, str], Any]:
    hdrs = dict(headers or {})
    if raw_bytes is not None:
        data = raw_bytes
    else:
        hdrs.setdefault("Content-Type", "application/json")
        data = json.dumps(body).encode()
    req = Request(url, data=data, headers=hdrs, method="POST")
    try:
        resp = LOCAL_OPENER.open(req, timeout=timeout)
    except HTTPError as exc:
        resp = exc
    with resp:
        raw = resp.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(raw)
        except ValueError:
            parsed = raw
        return resp.status, {k.lower(): v for k, v in resp.headers.items()}, parsed


def write_app(name: str, files: dict[str, str]) -> Path:
    base = APPS / f"repro_{name}"
    base.mkdir(parents=True, exist_ok=True)
    for rel, content in files.items():
        p = base / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content)
    return base / "worker.py"


def test_post_start_state():
    app = write_app(
        "f1",
        {
            "worker.py": """
from dataclasses import dataclass
from livekit import agents
from livekit.agents import Agent, AgentSession, RunContext, function_tool

@dataclass
class State:
    tier: str = "free"

class Helper(Agent):
    def __init__(self):
        super().__init__(instructions="Helper")
    @function_tool
    async def upgrade(self, context: RunContext[State]) -> str:
        \"\"\"Upgrade tier.\"\"\"
        context.userdata.tier = "pro"
        await agents.get_job_context().room.local_participant.set_attributes({"tier": "pro"})
        return "upgraded"

async def entrypoint(ctx: agents.JobContext):
    await ctx.connect()
    session = AgentSession[State](userdata=State(), llm="openai/gpt-4o-mini")
    await session.start(agent=Helper(), room=ctx.room)
    await ctx.room.local_participant.set_attributes({"tier": "free", "booted": "yes"})
    session.userdata.tier = "free"

if __name__ == "__main__":
    agents.cli.run_app(agents.WorkerOptions(entrypoint_fnc=entrypoint))
"""
        },
    )
    with run_server(app, target="python", engine="sdk", dev=True, simulate=True) as url:
        st1, _, b1 = http_post(
            url + "/v1/run",
            {
                "conversation": "c1",
                "id": "1",
                "input": "up",
                "model_frames": [{"name": "upgrade", "args": {}}, "ok"],
            },
        )
        st2, _, b2 = http_post(
            url + "/v1/run",
            {
                "conversation": "c1",
                "id": "2",
                "input": "tier?",
                "state": b1["state"],
                "model_frames": ["pro"],
            },
        )
        assert st1 == 200 and st2 == 200
        assert b2["state"]["userdata"]["tier"] == "pro"
        assert [e for e in b2["events"] if e["type"] == "participant_attributes"] == []

    with run_server(
        app, target="python", engine="portable", dev=True, simulate=True
    ) as url:
        st1, _, b1 = http_post(
            url + "/v1/run",
            {
                "conversation": "c1",
                "id": "1",
                "input": "up",
                "model_frames": [{"name": "upgrade", "args": {}}, "ok"],
            },
        )
        st2, _, b2 = http_post(
            url + "/v1/run",
            {
                "conversation": "c1",
                "id": "2",
                "input": "tier?",
                "state": b1["state"],
                "model_frames": ["free"],
            },
        )
        assert st1 == 200 and st2 == 200
        assert b1["state"]["userdata"]["tier"] == "pro"
        assert b2["state"]["userdata"]["tier"] == "pro"
        assert not any(e["type"] == "participant_attributes" for e in b2["events"])


def test_update_agent_order():
    app = write_app(
        "f2",
        {
            "worker.py": """
from livekit import agents
from livekit.agents import Agent, AgentSession, RunContext, function_tool

class AgentB(Agent):
    def __init__(self):
        super().__init__(instructions="AGENT_B")
    async def on_enter(self):
        await self.session.say("B entered")

class AgentA(Agent):
    def __init__(self):
        super().__init__(instructions="AGENT_A")
    @function_tool
    async def switch_now(self, context: RunContext) -> str:
        \"\"\"Switch to Agent B.\"\"\"
        context.session.update_agent(AgentB())
        return "switched"

async def entrypoint(ctx: agents.JobContext):
    await ctx.connect()
    await AgentSession(llm="openai/gpt-4o-mini").start(agent=AgentA(), room=ctx.room)

if __name__ == "__main__":
    agents.cli.run_app(agents.WorkerOptions(entrypoint_fnc=entrypoint))
"""
        },
    )
    resps = [
        {
            "tool_calls": [
                {
                    "id": "c1",
                    "type": "function",
                    "function": {"name": "switch_now", "arguments": "{}"},
                }
            ]
        },
        {"content": "Reply after switch"},
    ]
    with (
        MockOpenAIServer(resps) as srv_sdk,
        run_server(
            app,
            target="python",
            engine="sdk",
            dev=True,
            env_extra={
                "LIVETXT_BASE_URL": srv_sdk.base_url + "/v1",
                "LIVETXT_MODEL": "mock",
            },
        ) as url,
    ):
        st, _, b = http_post(
            url + "/v1/run",
            {"conversation": "c1", "id": "1", "input": "switch please"},
        )
        assert st == 200
        assert b["messages"] == ["Reply after switch", "B entered"]
        assert (
            srv_sdk.completion_requests[1]["json"]["messages"][0]["content"]
            == "AGENT_A"
        )

    with (
        MockOpenAIServer(resps) as srv_port,
        run_server(
            app,
            target="python",
            engine="portable",
            dev=True,
            env_extra={
                "LIVETXT_BASE_URL": srv_port.base_url + "/v1",
                "LIVETXT_MODEL": "mock",
            },
        ) as url,
    ):
        st, _, b = http_post(
            url + "/v1/run",
            {"conversation": "c1", "id": "1", "input": "switch please"},
        )
        assert st == 200
        assert b["messages"] == ["Reply after switch", "B entered"]
        req2_msgs = srv_port.completion_requests[1]["json"]["messages"]
        assert req2_msgs[0]["content"] == "AGENT_A"
        assert any(m["role"] == "tool" for m in req2_msgs)


def test_recover_http_failure():
    with LoopbackServer(
        lambda r: (404, {"Content-Type": "application/json"}, b'{"detail":"missing"}')
    ) as api:
        app = write_app(
            "f3",
            {
                "worker.py": f"""
import httpx
from livekit import agents
from livekit.agents import Agent, AgentSession, function_tool

class ApiAgent(Agent):
    def __init__(self):
        super().__init__(instructions="API")
    @function_tool
    async def fetch_order(self, order_id: str) -> str:
        \"\"\"Fetch order.\"\"\"
        async with httpx.AsyncClient() as c:
            r = await c.get("{api.base_url}/orders/" + order_id)
            r.raise_for_status()
            return r.text

async def entrypoint(ctx: agents.JobContext):
    await ctx.connect()
    await AgentSession(llm="openai/gpt-4o-mini").start(agent=ApiAgent(), room=ctx.room)

if __name__ == "__main__":
    agents.cli.run_app(agents.WorkerOptions(entrypoint_fnc=entrypoint))
"""
            },
        )
        payload = {
            "conversation": "c1",
            "id": "1",
            "input": "check 999",
            "model_frames": [
                {"name": "fetch_order", "args": {"order_id": "999"}},
                "Not found",
            ],
        }
        with run_server(
            app, target="python", engine="sdk", dev=True, simulate=True
        ) as url:
            st, _, b = http_post(url + "/v1/run", payload)
            assert st == 200 and b["messages"] == ["Not found"]

        with run_server(
            app, target="python", engine="portable", dev=True, simulate=True
        ) as url:
            st, _, b = http_post(url + "/v1/run", payload)
            assert (
                st == 200
                and b["messages"] == ["Not found"]
                and any(e.get("is_error") for e in b["events"])
            )


def test_task_follow_up():
    app = write_app(
        "f4",
        {
            "worker.py": """
from livekit import agents
from livekit.agents import Agent, AgentSession, AgentTask, function_tool

class ConfirmTask(AgentTask[bool]):
    def __init__(self):
        super().__init__(instructions="Confirm")
    async def on_enter(self):
        await self.session.say("Confirm?")
    @function_tool
    async def confirm(self, ok: bool) -> str:
        \"\"\"Confirm.\"\"\"
        self.complete(ok)
        return "ok"

class Mgr(Agent):
    def __init__(self):
        super().__init__(instructions="Manage")
    @function_tool
    async def do_it(self) -> str:
        \"\"\"Do it.\"\"\"
        ok = await ConfirmTask()
        return f"done:{ok}"

async def entrypoint(ctx: agents.JobContext):
    await ctx.connect()
    await AgentSession(llm="openai/gpt-4o-mini").start(agent=Mgr(), room=ctx.room)

if __name__ == "__main__":
    agents.cli.run_app(agents.WorkerOptions(entrypoint_fnc=entrypoint))
"""
        },
    )
    resps = [
        {
            "tool_calls": [
                {
                    "id": "c1",
                    "type": "function",
                    "function": {"name": "do_it", "arguments": "{}"},
                }
            ]
        },
        {
            "tool_calls": [
                {
                    "id": "c2",
                    "type": "function",
                    "function": {"name": "confirm", "arguments": '{"ok":true}'},
                }
            ]
        },
        {"content": "Reply 1"},
        {"content": "Reply 2"},
    ]
    with (
        MockOpenAIServer(resps) as srv_port,
        run_server(
            app,
            target="python",
            engine="portable",
            dev=True,
            env_extra={
                "LIVETXT_BASE_URL": srv_port.base_url + "/v1",
                "LIVETXT_MODEL": "mock",
            },
        ) as url,
    ):
        _, _, b1 = http_post(
            url + "/v1/run", {"conversation": "c1", "id": "1", "input": "go"}
        )
        st2, _, b2 = http_post(
            url + "/v1/run",
            {"conversation": "c1", "id": "2", "input": "yes", "state": b1["state"]},
        )
        assert st2 == 200
        port_calls = len(srv_port.completion_requests)
        port_msgs = b2["messages"]

    with (
        MockOpenAIServer(resps) as srv_sdk,
        run_server(
            app,
            target="python",
            engine="sdk",
            dev=True,
            env_extra={
                "LIVETXT_BASE_URL": srv_sdk.base_url + "/v1",
                "LIVETXT_MODEL": "mock",
            },
        ) as url,
    ):
        _, _, b1 = http_post(
            url + "/v1/run", {"conversation": "c1", "id": "1", "input": "go"}
        )
        st2, _, b2 = http_post(
            url + "/v1/run",
            {"conversation": "c1", "id": "2", "input": "yes", "state": b1["state"]},
        )
        assert st2 == 200
        sdk_calls = len(srv_sdk.completion_requests)
        sdk_msgs = b2["messages"]

    assert port_calls == 4 and port_msgs == ["Reply 1", "Reply 2"]
    assert sdk_calls == 4 and sdk_msgs == ["Reply 1", "Reply 2"]


def test_end_call_imports():
    app_sdk = write_app(
        "f5_sdk",
        {
            "worker.py": """
from livekit import agents
from livekit.agents import Agent, AgentSession
from livekit.agents.beta.tools import EndCallTool

class CallAgent(Agent):
    def __init__(self):
        super().__init__(instructions="Call", tools=[EndCallTool()])

async def entrypoint(ctx: agents.JobContext):
    await ctx.connect()
    await AgentSession(llm="openai/gpt-4o-mini").start(agent=CallAgent(), room=ctx.room)

if __name__ == "__main__":
    agents.cli.run_app(agents.WorkerOptions(entrypoint_fnc=entrypoint))
"""
        },
    )
    with run_server(
        app_sdk, target="python", engine="sdk", dev=True, simulate=True
    ) as url:
        st, _, b = http_post(
            url + "/v1/run",
            {
                "conversation": "c1",
                "id": "1",
                "input": "bye",
                "model_frames": [{"name": "end_call", "args": {}}, "Goodbye"],
            },
        )
        assert st == 409 and "unavailable" in b["error"]

    app_port = write_app(
        "f5_port",
        {
            "worker.py": """
from livekit import agents
from livekit.agents import Agent, AgentSession
from livekit.agents.beta import EndCallTool

class CallAgent(Agent):
    def __init__(self):
        super().__init__(instructions="Call", tools=[EndCallTool(end_instructions="Say goodbye", delete_room=True)])

async def entrypoint(ctx: agents.JobContext):
    await ctx.connect()
    await AgentSession(llm="openai/gpt-4o-mini").start(agent=CallAgent(), room=ctx.room)

if __name__ == "__main__":
    agents.cli.run_app(agents.WorkerOptions(entrypoint_fnc=entrypoint))
"""
        },
    )
    with run_server(
        app_port, target="python", engine="portable", dev=True, simulate=True
    ) as url:
        st, _, b = http_post(
            url + "/v1/run",
            {"conversation": "c1", "id": "1", "input": "hi", "model_frames": ["hello"]},
        )
        assert st == 200 and b["messages"] == ["hello"]


def test_reply_options():
    app = write_app(
        "f6",
        {
            "worker.py": """
from livekit import agents
from livekit.agents import Agent, AgentSession, function_tool, llm

class Greeter(Agent):
    def __init__(self):
        super().__init__(instructions="BASE_SYS")
    async def on_enter(self):
        custom = llm.ChatContext()
        custom.add_message(role="system", content="CUSTOM_CTX")
        await self.session.generate_reply(user_input="internal", instructions="EXTRA_INSTR", tool_choice="none", chat_ctx=custom)
    async def on_user_turn_completed(self,ctx,message):
        raise AssertionError("programmatic input must bypass inbound hook")
    @function_tool
    async def ping(self) -> str:
        \"\"\"Ping.\"\"\"
        return "pong"

async def entrypoint(ctx: agents.JobContext):
    await ctx.connect()
    await AgentSession(llm="openai/gpt-4o-mini").start(agent=Greeter(), room=ctx.room)

if __name__ == "__main__":
    agents.cli.run_app(agents.WorkerOptions(entrypoint_fnc=entrypoint))
"""
        },
    )
    with (
        MockOpenAIServer([{"content": "hi"}]) as srv_p,
        run_server(
            app,
            target="python",
            engine="portable",
            dev=True,
            env_extra={
                "LIVETXT_BASE_URL": srv_p.base_url + "/v1",
                "LIVETXT_MODEL": "mock",
            },
        ) as url,
    ):
        st, _, _ = http_post(
            url + "/v1/run", {"conversation": "c1", "id": "1", "input": ""}
        )
        assert st == 200
        req = srv_p.completion_requests[0]["json"]
        assert (
            req.get("tool_choice") == "none"
            and req["messages"][0]["content"] == "BASE_SYS"
        )
        assert any("CUSTOM_CTX" in str(m) for m in req["messages"])

    with (
        MockOpenAIServer([{"content": "hi"}]) as srv_s,
        run_server(
            app,
            target="python",
            engine="sdk",
            dev=True,
            env_extra={
                "LIVETXT_BASE_URL": srv_s.base_url + "/v1",
                "LIVETXT_MODEL": "mock",
            },
        ) as url,
    ):
        st, _, _ = http_post(
            url + "/v1/run", {"conversation": "c1", "id": "1", "input": ""}
        )
        assert st == 200
        req = srv_s.completion_requests[0]["json"]
        assert req.get("tool_choice") == "none"
        assert any("CUSTOM_CTX" in str(m) for m in req["messages"])


def test_provider_tool_messages():
    app = write_app(
        "f7",
        {
            "worker.py": """
from livekit import agents
from livekit.agents import Agent, AgentSession, function_tool

class ToolAgent(Agent):
    def __init__(self):
        super().__init__(instructions="Tools")
    @function_tool
    async def ping(self) -> str:
        \"\"\"Ping.\"\"\"
        return "pong"
    @function_tool
    async def echo(self, text: str) -> str:
        \"\"\"Echo.\"\"\"
        return text

async def entrypoint(ctx: agents.JobContext):
    await ctx.connect()
    await AgentSession(llm="openai/gpt-4o-mini").start(agent=ToolAgent(), room=ctx.room)

if __name__ == "__main__":
    agents.cli.run_app(agents.WorkerOptions(entrypoint_fnc=entrypoint))
"""
        },
    )
    with (
        MockOpenAIServer(
            [
                {
                    "tool_calls": [
                        {
                            "id": "c1",
                            "type": "function",
                            "function": {"name": "ping", "arguments": ""},
                        }
                    ]
                },
                {"content": "ok"},
            ]
        ) as srv,
        run_server(
            app,
            target="python",
            engine="portable",
            dev=True,
            env_extra={
                "LIVETXT_BASE_URL": srv.base_url + "/v1",
                "LIVETXT_MODEL": "mock",
            },
        ) as url,
    ):
        st, _, _ = http_post(
            url + "/v1/run", {"conversation": "c1", "id": "1", "input": "go"}
        )
        assert st == 200 and any(
            m.get("content") == "pong"
            for m in srv.completion_requests[1]["json"]["messages"]
        )

    with (
        MockOpenAIServer(
            [
                {
                    "tool_calls": [
                        {
                            "id": "c1",
                            "type": "function",
                            "function": {"name": "ping", "arguments": "{}"},
                        },
                        {
                            "id": "c2",
                            "type": "function",
                            "function": {"name": "echo", "arguments": '{"text":"a"}'},
                        },
                    ]
                },
                {"content": "ok"},
            ]
        ) as srv,
        run_server(
            app,
            target="python",
            engine="portable",
            dev=True,
            env_extra={
                "LIVETXT_BASE_URL": srv.base_url + "/v1",
                "LIVETXT_MODEL": "mock",
            },
        ) as url,
    ):
        st, _, _ = http_post(
            url + "/v1/run", {"conversation": "c1", "id": "1", "input": "go"}
        )
        assert st == 200 and [
            m["content"]
            for m in srv.completion_requests[1]["json"]["messages"]
            if m["role"] == "tool"
        ] == ["pong", "a"]

    with (
        MockOpenAIServer(
            [
                {
                    "content": "Checking.",
                    "tool_calls": [
                        {
                            "id": "c1",
                            "type": "function",
                            "function": {"name": "ping", "arguments": "{}"},
                        }
                    ],
                },
                {"content": "Pong."},
                {"content": "Next."},
            ]
        ) as srv,
        run_server(
            app,
            target="python",
            engine="portable",
            dev=True,
            env_extra={
                "LIVETXT_BASE_URL": srv.base_url + "/v1",
                "LIVETXT_MODEL": "mock",
            },
        ) as url,
    ):
        st1, _, b1 = http_post(
            url + "/v1/run", {"conversation": "c1", "id": "1", "input": "go"}
        )
        st2, _, _ = http_post(
            url + "/v1/run",
            {
                "conversation": "c1",
                "id": "2",
                "input": "next",
                "state": b1["state"],
            },
        )
        assert st1 == 200 and st2 == 200
        assert [e["text"] for e in b1["events"] if e["type"] == "delta"] == [
            "Checking.",
            "Pong.",
        ]
        roles = [m["role"] for m in srv.completion_requests[-1]["json"]["messages"]]
        assert not any(a == b == "assistant" for a, b in itertools.pairwise(roles))

    with (
        MockOpenAIServer(
            [
                {
                    "tool_calls": [
                        {
                            "id": "bad",
                            "type": "function",
                            "function": {"name": "ping", "arguments": "{broken"},
                        }
                    ]
                },
                {"content": "Recovered"},
            ]
        ) as srv,
        run_server(
            app,
            target="python",
            engine="portable",
            dev=True,
            env_extra={
                "LIVETXT_BASE_URL": srv.base_url + "/v1",
                "LIVETXT_MODEL": "mock",
            },
        ) as url,
    ):
        status, _, result = http_post(
            url + "/v1/run", {"conversation": "bad-args", "id": "one", "input": "go"}
        )
        assert status == 200 and result["messages"] == ["Recovered"]
        assert [
            event["is_error"] for event in result["events"] if event["type"] == "tool"
        ] == [True]

    app_node = write_app(
        "f7_node",
        {
            "worker.py": """
from livekit import agents
from livekit.agents import Agent, AgentSession, function_tool, llm

class BadNode(Agent):
    def __init__(self):
        super().__init__(instructions="T")
    @function_tool
    async def ping(self) -> str:
        \"\"\"Ping.\"\"\"
        return "pong"
    async def llm_node(self, chat_ctx, tools, model_settings):
        yield llm.ChatChunk(id="1", delta=llm.ChoiceDelta(tool_calls=[llm.FunctionToolCall(name="ping", arguments="{bad", call_id="c1")]))

async def entrypoint(ctx: agents.JobContext):
    await ctx.connect()
    await AgentSession(llm="openai/gpt-4o-mini").start(agent=BadNode(), room=ctx.room)

if __name__ == "__main__":
    agents.cli.run_app(agents.WorkerOptions(entrypoint_fnc=entrypoint))
"""
        },
    )
    with run_server(
        app_node, target="python", engine="portable", dev=True, simulate=True
    ) as url:
        st, _, b = http_post(
            url + "/v1/run", {"conversation": "c1", "id": "1", "input": "hi"}
        )
        assert st == 502 and "tool_choice" in b["error"]


def test_raw_context_property():
    app = write_app(
        "f8",
        {
            "worker.py": """
from livekit import agents
from livekit.agents import Agent, AgentSession, RunContext, function_tool

RAW = {"name": "search", "description": "Search", "parameters": {"type": "object", "properties": {"context": {"type": "string"}}, "required": ["context"]}}

class Docs(Agent):
    def __init__(self):
        super().__init__(instructions="Docs")
    @function_tool(raw_schema=RAW)
    async def search(self, raw_arguments: dict, context: RunContext) -> str:
        return "ok:" + raw_arguments["context"]

async def entrypoint(ctx: agents.JobContext):
    await ctx.connect()
    await AgentSession(llm="openai/gpt-4o-mini").start(agent=Docs(), room=ctx.room)

if __name__ == "__main__":
    agents.cli.run_app(agents.WorkerOptions(entrypoint_fnc=entrypoint))
"""
        },
    )
    payload = {
        "conversation": "c1",
        "id": "1",
        "input": "s",
        "model_frames": [{"name": "search", "args": {"context": "billing"}}, "done"],
    }
    with run_server(app, target="python", engine="sdk", dev=True, simulate=True) as url:
        _, _, b = http_post(url + "/v1/run", payload)
        t = next(e for e in b["events"] if e["type"] == "tool")
        assert t["is_error"] is False and t["output"] == "ok:billing"

    with run_server(
        app, target="python", engine="portable", dev=True, simulate=True
    ) as url:
        _, _, b = http_post(url + "/v1/run", payload)
        t = next(e for e in b["events"] if e["type"] == "tool")
        assert not t["is_error"] and t["output"] == "ok:billing"


def test_list_and_agent_model(tmp_path, monkeypatch):
    app_list = write_app(
        "f9_list",
        {
            "worker.py": """
from typing import List
from livekit import agents
from livekit.agents import Agent, AgentSession, function_tool

class A(Agent):
    def __init__(self):
        super().__init__(instructions="A")
    @function_tool
    async def tag(self, items: List) -> str:
        \"\"\"Tag.\"\"\"
        return str(len(items))

async def entrypoint(ctx: agents.JobContext):
    await ctx.connect()
    await AgentSession(llm="openai/gpt-4o-mini").start(agent=A(), room=ctx.room)

if __name__ == "__main__":
    agents.cli.run_app(agents.WorkerOptions(entrypoint_fnc=entrypoint))
"""
        },
    )
    with (
        MockOpenAIServer([{"content": "ok"}]) as srv,
        run_server(
            app_list,
            target="python",
            engine="portable",
            dev=True,
            env_extra={
                "LIVETXT_BASE_URL": srv.base_url + "/v1",
                "LIVETXT_MODEL": "mock",
            },
        ) as url,
    ):
        st, _, b = http_post(
            url + "/v1/run", {"conversation": "c1", "id": "1", "input": "hi"}
        )
        assert st == 200 and b["messages"] == ["ok"]

    app_llm = write_app(
        "f9_llm",
        {
            "worker.py": """
from livekit import agents
from livekit.agents import Agent, AgentSession

class A(Agent):
    def __init__(self):
        super().__init__(instructions="A", llm="openai/gpt-4o")

async def entrypoint(ctx: agents.JobContext):
    await ctx.connect()
    await AgentSession().start(agent=A(), room=ctx.room)

if __name__ == "__main__":
    agents.cli.run_app(agents.WorkerOptions(entrypoint_fnc=entrypoint))
"""
        },
    )
    from test_replay import bundle

    mod = bundle(tmp_path, monkeypatch, app_llm.read_text())
    mod.SIMULATION = False

    async def fake(url, method, headers, body):
        assert json.loads(body)["model"] == "gpt-4o"
        return mod.Response(
            json.dumps({"choices": [{"message": {"content": "success"}}]})
        )

    monkeypatch.setattr(mod, "fetch", fake)
    monkeypatch.setenv("OPENAI_API_KEY", "local")
    monkeypatch.delenv("LIVETXT_MODEL", raising=False)
    resp = mod.dispatch(
        "/v1/run",
        "POST",
        {},
        json.dumps({"conversation": "c1", "id": "1", "input": "hi"}),
    )
    assert resp.status == 200 and json.loads(resp.body)["messages"] == ["success"]


def test_workflow_status():
    app = write_app(
        "f10",
        {
            "worker.py": """
from dataclasses import dataclass
from livekit import agents
from livekit.agents import Agent, AgentSession

@dataclass
class Ticket:
    password_reset_status: str = "requested"

class A(Agent):
    def __init__(self):
        super().__init__(instructions="A")

async def entrypoint(ctx: agents.JobContext):
    await ctx.connect()
    await AgentSession[Ticket](userdata=Ticket(), llm="openai/gpt-4o-mini").start(agent=A(), room=ctx.room)

if __name__ == "__main__":
    agents.cli.run_app(agents.WorkerOptions(entrypoint_fnc=entrypoint))
"""
        },
    )
    with run_server(
        app, target="python", engine="portable", dev=True, simulate=True
    ) as url:
        st, _, b = http_post(
            url + "/v1/run",
            {"conversation": "c1", "id": "1", "input": "hi", "model_frames": ["ok"]},
        )
        assert st == 200, b


def test_replay_risks():
    from livetxt.project import Project

    app_fp = write_app(
        "f11_fp",
        {
            "worker.py": """
from livekit import agents
from livekit.agents import Agent, AgentSession, AgentTask

class Ticket:
    def open(self): return "open"

class T(AgentTask[str]):
    def __init__(self): super().__init__(instructions="T")

class A(Agent):
    def __init__(self):
        super().__init__(instructions="A")
        self.x = Ticket().open()

async def entrypoint(ctx: agents.JobContext):
    await ctx.connect()
    await AgentSession().start(agent=A(), room=ctx.room)

if __name__ == "__main__":
    agents.cli.run_app(agents.WorkerOptions(entrypoint_fnc=entrypoint))
"""
        },
    )
    assert not Project(app_fp, target="python", engine="portable").errors

    app_fn = write_app(
        "f11_fn",
        {
            "worker.py": """
import os, time, uuid
from urllib import request
from livekit import agents
from livekit.agents import Agent, AgentSession

class A(Agent):
    def __init__(self):
        super().__init__(instructions="A")
        self.r = (request, uuid.uuid1(), time.monotonic(), os.urandom(4))

async def entrypoint(ctx: agents.JobContext):
    await ctx.connect()
    await AgentSession().start(agent=A(), room=ctx.room)

if __name__ == "__main__":
    agents.cli.run_app(agents.WorkerOptions(entrypoint_fnc=entrypoint))
"""
        },
    )
    p = Project(app_fn, target="python", engine="sdk")
    assert all(
        any(tag in warning for warning in p.replay_risks)
        for tag in ("urllib.request", "uuid.uuid1", "os.urandom")
    )
    assert any("time.monotonic" in w for w in p.warnings)
    portable = Project(app_fn, target="python", engine="portable")
    assert any("time.monotonic" in w for w in portable.replay_risks)


def test_streamed_speech():
    app = write_app(
        "f12",
        {
            "worker.py": """
from livekit import agents
from livekit.agents import Agent, AgentSession

async def chunks():
    yield "Hello "
    yield "world!"

class A(Agent):
    def __init__(self):
        super().__init__(instructions="A")
    async def on_enter(self):
        await self.session.say(chunks(), add_to_chat_ctx=False)

async def entrypoint(ctx: agents.JobContext):
    await ctx.connect()
    await AgentSession(llm="openai/gpt-4o-mini").start(agent=A(), room=ctx.room)

if __name__ == "__main__":
    agents.cli.run_app(agents.WorkerOptions(entrypoint_fnc=entrypoint))
"""
        },
    )
    with run_server(app, target="python", engine="sdk", dev=True, simulate=True) as url:
        st, _, b = http_post(
            url + "/v1/run",
            {"conversation": "c1", "id": "1", "input": "", "model_frames": []},
        )
        assert st == 200 and b["messages"] == ["Hello world!"], b

    with run_server(
        app, target="python", engine="portable", dev=True, simulate=True
    ) as url:
        st, _, b = http_post(
            url + "/v1/run",
            {"conversation": "c1", "id": "1", "input": "", "model_frames": []},
        )
        assert st == 200 and b["messages"] == ["Hello world!"], b


def test_channel_fields():
    from livetxt.project import Project

    app_imp = write_app(
        "f13_imp",
        {
            "worker.py": """
from livekit import agents
from livekit.agents import Agent, AgentSession
from livekit.agents.voice import ModelSettings
from livekit.agents.beta.tools import EndCallTool

class A(Agent):
    def __init__(self): super().__init__(instructions="A")

async def entrypoint(ctx: agents.JobContext):
    await ctx.connect()
    await AgentSession().start(agent=A(), room=ctx.room)
"""
        },
    )
    p = Project(app_imp, target="workers", engine="portable")
    assert not p.errors, p.errors
    assert not p.warnings, p.warnings

    app_ch = write_app(
        "f14_ch",
        {
            "worker.py": """
from livekit import agents
from livekit.agents import Agent, AgentSession

class A(Agent):
    def __init__(self): super().__init__(instructions="A")

async def entrypoint(ctx: agents.JobContext):
    await ctx.connect()
    await AgentSession(llm="openai/gpt-4o-mini").start(agent=A(), room=ctx.room)

if __name__ == "__main__":
    agents.cli.run_app(agents.WorkerOptions(entrypoint_fnc=entrypoint))
"""
        },
    )
    with run_server(
        app_ch, target="python", engine="sdk", dev=True, simulate=True
    ) as url:
        st_ws, _, _ = http_post(
            url + "/v1/run",
            {"conversation": "   ", "id": "   ", "input": "hi", "model_frames": ["ok"]},
        )
        assert st_ws == 422
        assert (
            http_post(
                url + "/v1/sms",
                {"From": "test", "To": "  ", "MessageSid": "M", "Body": "hi"},
            )[0]
            == 422
        )
        st_tw, _, b_tw = http_post(
            url + "/v1/sms",
            {
                "From": "+15551110000",
                "To": "+15552220000",
                "Body": "hi",
                "MessageSid": "SM1",
                "AccountSid": "AC_LEAK_TEST",
                "model_frames": ["ok"],
            },
        )
        assert st_tw == 200 and "AC_LEAK_TEST" not in json.dumps(b_tw["state"])


def test_positive_workerd_e2e_support_workflow():
    """Baseline positive verification: full multi-module app with httpx, AgentTask, SSE on real local workerd."""
    seen = []

    def api_handler(rec):
        seen.append((rec["method"], rec["path"]))
        if rec["path"] == "/config":
            return 200, {"Content-Type": "application/json"}, b'{"brand":"Acme"}'
        return 201, {"Content-Type": "application/json"}, b'{"refund_id":"RF-1"}'

    with LoopbackServer(api_handler) as api:
        app = write_app(
            "e2e_workerd",
            {
                "worker.py": f"""
import httpx
from dataclasses import dataclass
from livekit import agents
from livekit.agents import Agent, AgentSession, AgentTask, RunContext, function_tool

@dataclass
class Ctx:
    brand: str
    refund: str = ""

class Confirm(AgentTask[bool]):
    def __init__(self): super().__init__(instructions="Confirm")
    async def on_enter(self): await self.session.say("Confirm refund?")
    @function_tool
    async def ok(self, yes: bool) -> None:
        \"\"\"Confirm.\"\"\"
        self.complete(yes)

class Support(Agent):
    def __init__(self): super().__init__(instructions="Support")
    async def on_enter(self): await self.session.say("Hi from " + self.session.userdata.brand)
    @function_tool
    async def refund(self, context: RunContext[Ctx]) -> str:
        \"\"\"Refund.\"\"\"
        if not await Confirm():
            return "no"
        async with httpx.AsyncClient(base_url="{api.base_url}") as c:
            r = (await c.post("/refunds", json={{"ok": True}})).json()
        context.userdata.refund = r["refund_id"]
        return r["refund_id"]

async def entrypoint(ctx: agents.JobContext):
    await ctx.connect()
    async with httpx.AsyncClient(base_url="{api.base_url}") as c:
        brand = (await c.get("/config")).json()["brand"]
    await AgentSession[Ctx](userdata=Ctx(brand=brand), llm="openai/gpt-4o-mini").start(agent=Support(), room=ctx.room)

if __name__ == "__main__":
    agents.cli.run_app(agents.WorkerOptions(entrypoint_fnc=entrypoint))
"""
            },
        )
        with run_server(
            app, target="workers", engine="portable", dev=True, simulate=True
        ) as url:
            s1, _, r1 = http_post(
                url + "/v1/run",
                {
                    "conversation": "w",
                    "id": "1",
                    "input": "refund",
                    "model_frames": [{"name": "refund", "args": {}}],
                },
            )
            assert (
                s1 == 200
                and r1["messages"] == ["Hi from Acme", "Confirm refund?"]
                and r1["state"]["mode"] == "replay"
            )
            s2, _, r2 = http_post(
                url + "/v1/run",
                {
                    "conversation": "w",
                    "id": "2",
                    "input": "yes",
                    "state": r1["state"],
                    "model_frames": [
                        {"name": "ok", "args": {"yes": True}},
                        "Refunded RF-1",
                    ],
                },
            )
            assert (
                s2 == 200
                and r2["messages"] == ["Refunded RF-1"]
                and r2["state"]["mode"] == "snapshot"
                and r2["state"]["userdata"]["refund"] == "RF-1"
            )
            s2d, _, r2d = http_post(
                url + "/v1/run",
                {
                    "conversation": "w",
                    "id": "2",
                    "input": "yes",
                    "state": r2["state"],
                    "model_frames": [
                        {"name": "ok", "args": {"yes": True}},
                        "Refunded RF-1",
                    ],
                },
            )
            assert s2d == 200 and r2d["duplicate"] is True and r2d["messages"] == []
            assert seen == [("GET", "/config"), ("POST", "/refunds")]
            ss, hdrs, body = http_post(
                url + "/v1/stream",
                {
                    "conversation": "w",
                    "id": "3",
                    "input": "thanks",
                    "state": r2["state"],
                    "model_frames": ["Welcome!"],
                },
            )
            assert (
                ss == 200
                and "text/event-stream" in hdrs["content-type"]
                and '"Welcome!"' in str(body)
            )


def test_package_identity_and_history():
    from agent_harness import run_agent

    from livetxt.project import Project

    write_app(
        "package",
        {
            "support/__init__.py": "from .worker import Customer, Support\n",
            "support/check.py": "from support.worker import Customer\ndef known(user): return isinstance(user,Customer)\n",
            "support/prompt.md": "Help customers.",
            "support/worker.py": """
from dataclasses import dataclass
from pathlib import Path
from livekit.agents import Agent,AgentSession,RunContext,WorkerOptions,cli,function_tool,llm
from livekit.agents.llm import FunctionCall,FunctionCallOutput,ChatRole
from livekit.agents import SpeechCreatedEvent,CloseEvent,ErrorEvent
from livekit.agents.voice import ModelSettings

PROMPT=(Path(__file__).parent/"prompt.md").read_text()
@dataclass
class Customer:
    name: str = "Casey"

class Support(Agent):
    @function_tool
    async def check(self,context:RunContext[Customer])->str:
        from support.check import known
        assert known(context.userdata)
        history=llm.ChatContext()
        history.add_message(role="system",content=PROMPT)
        history.add_message(role="user",content="old")
        last=history.add_message(role="user",content=["first","second"])
        history.truncate(max_items=1)
        assert len(history.items)==2 and history.get_by_id(last.id) is last
        return last.text_content

async def entrypoint(ctx):
    await AgentSession(userdata=Customer()).start(agent=Support(instructions=PROMPT))

if __name__=="__main__":
    cli.run_app(WorkerOptions(entrypoint_fnc=entrypoint))
""",
        },
    )
    entry = APPS / "repro_package/support/worker.py"
    project = Project(entry)
    assert not project.errors and not any(
        "read_text" in note for note in project.warnings
    )
    result = run_agent(
        entry,
        turns=[
            {"input": "check", "model_frames": [{"name": "check", "args": {}}, "ok"]}
        ]
        * 2,
    )
    assert len(result) == 2, result
    for status, body in result:
        assert status == 200 and any(
            e.get("output") == "first\nsecond" for e in body["events"]
        ), body


def test_form_tool():
    from agent_harness import run_agent

    with LoopbackServer(lambda rec: (200, {}, b"accepted")) as api:
        src = f"""
import httpx
from livekit.agents import Agent,AgentSession,WorkerOptions,cli,function_tool
class Form(Agent):
    @function_tool
    async def submit(self)->str:
        async with httpx.AsyncClient(timeout=httpx.Timeout(8,connect=4)) as client:
            return (await client.post("{api.base_url}/save",data={{"user":"sample user"}})).text

async def entrypoint(ctx):
    await AgentSession().start(agent=Form(instructions="form"))
if __name__=="__main__":
    cli.run_app(WorkerOptions(entrypoint_fnc=entrypoint))
"""
        for engine in ("portable", "sdk"):
            result = run_agent(
                src,
                engine=engine,
                turns=[
                    {
                        "input": "submit",
                        "model_frames": [{"name": "submit", "args": {}}, "ok"],
                    }
                ],
            )
            assert any(e.get("output") == "accepted" for e in result[0][1]["events"]), (
                result
            )
        assert len(api.requests) == 2
        for request in api.requests:
            assert request["raw"] == b"user=sample+user"
            assert (
                request["headers"]["content-type"]
                == "application/x-www-form-urlencoded"
            )


def test_support_refund_transcript():
    api_log = []

    def backend_api(rec):
        api_log.append(
            (rec["method"], rec["path"], rec["headers"].get("idempotency-key"))
        )
        if rec["path"] == "/config":
            return (
                200,
                {"Content-Type": "application/json"},
                json.dumps({"brand": "Acme Wireless"}).encode(),
            )
        if rec["path"].startswith("/orders/"):
            oid = rec["path"].split("/")[-1]
            return (
                200,
                {"Content-Type": "application/json"},
                json.dumps({"id": oid, "total": 49, "status": "shipped"}).encode(),
            )
        if rec["path"] == "/refunds":
            return (
                201,
                {"Content-Type": "application/json"},
                json.dumps({"refund_id": "RF-77", "ok": True}).encode(),
            )
        return 404, {"Content-Type": "application/json"}, b'{"error":"not found"}'

    with LoopbackServer(backend_api) as api:
        app = write_app(
            "acme_support",
            {
                "prompt.md": "You are the Acme Wireless customer support agent.",
                "models.py": """
from dataclasses import dataclass, field

@dataclass
class CustomerCtx:
    brand: str
    phone: str
    order_id: str = ""
    refund_id: str = ""
    notes: list[str] = field(default_factory=list)
""",
                "refunds.py": f"""
import httpx
import random
from livekit.agents import Agent, AgentTask, RunContext, function_tool
from models import CustomerCtx

class ApproveRefundTask(AgentTask[bool]):
    def __init__(self, order_id: str):
        super().__init__(instructions="Confirm refund with customer.")
        self.order_id = order_id

    async def on_enter(self):
        await self.session.say(f"Confirm refund for order {{self.order_id}}?")

    @function_tool
    async def confirm_refund(self, approved: bool) -> None:
        \"\"\"Confirm or decline refund.\"\"\"
        self.complete(approved)

class RefundSpecialist(Agent):
    def __init__(self, parent: Agent, chat_ctx=None):
        super().__init__(instructions="Handle refunds.", chat_ctx=chat_ctx)
        self.parent = parent

    async def on_enter(self):
        await self.session.say("Connected to Refund Specialist.")

    @function_tool
    async def issue_refund(self, context: RunContext[CustomerCtx], order_id: str) -> str:
        \"\"\"Issue a refund after explicit customer confirmation.\"\"\"
        ok = await ApproveRefundTask(order_id)
        if not ok:
            return "refund_declined"
        code = random.randint(1000, 9999)
        async with httpx.AsyncClient(base_url="{api.base_url}") as client:
            resp = await client.post("/refunds", json={{"order_id": order_id, "code": code}})
            data = resp.json()
        context.userdata.refund_id = data["refund_id"]
        context.userdata.notes.append(f"refund:{{code}}")
        return f"{{data['refund_id']}}:{{code}}"

    @function_tool
    async def back_to_triage(self) -> Agent:
        \"\"\"Return to triage.\"\"\"
        return self.parent
""",
                "worker.py": f"""
import httpx
from pathlib import Path
from livekit import agents
from livekit.agents import Agent, AgentServer, AgentSession, RunContext, StopResponse, function_tool
from models import CustomerCtx

PROMPT = (Path(__file__).parent / "prompt.md").read_text()
server = AgentServer()

class TriageAgent(Agent):
    def __init__(self):
        super().__init__(instructions=PROMPT)

    async def on_enter(self):
        await self.session.say("Welcome to " + self.session.userdata.brand)

    async def on_user_turn_completed(self, turn_ctx, new_message):
        if "abuse" in (new_message.text_content or "").lower():
            self.session.say("Please keep it respectful.", add_to_chat_ctx=False)
            raise StopResponse()
        turn_ctx.add_message(role="system", content="POLICY: refunds require confirmation.")

    @function_tool
    async def check_order(self, context: RunContext[CustomerCtx], order_id: str) -> str:
        \"\"\"Check order status.\"\"\"
        async with httpx.AsyncClient(base_url="{api.base_url}") as client:
            resp = await client.get(f"/orders/{{order_id}}")
            data = resp.json()
        context.userdata.order_id = order_id
        return f"Order {{data['id']}} is {{data['status']}} (${{data['total']}})"

    @function_tool
    async def transfer_refunds(self) -> tuple[Agent, str]:
        \"\"\"Transfer customer to refund specialist.\"\"\"
        from refunds import RefundSpecialist
        return RefundSpecialist(self, chat_ctx=self.chat_ctx), "Transferring to refunds."

@server.rtc_session()
async def entrypoint(ctx: agents.JobContext):
    await ctx.connect()
    p = await ctx.wait_for_participant()
    async with httpx.AsyncClient(base_url="{api.base_url}") as client:
        cfg = (await client.get("/config")).json()
    session = AgentSession[CustomerCtx](
        userdata=CustomerCtx(brand=cfg["brand"], phone=p.attributes.get("sip.phoneNumber", p.identity)),
        llm="openai/gpt-4o-mini",
    )
    await session.start(agent=TriageAgent(), room=ctx.room)

if __name__ == "__main__":
    agents.cli.run_app(server)
""",
            },
        )

        from livetxt.project import Project

        for target, engine in [
            ("workers", "portable"),
            ("python", "portable"),
            ("python", "sdk"),
        ]:
            p = Project(app, target=target, engine=engine)
            assert not p.errors and p.assets == ["prompt.md"], p.errors

        for target, engine in [
            ("python", "portable"),
            ("workers", "portable"),
            ("python", "sdk"),
        ]:
            api_log.clear()
            responses = [
                # Turn 1: check_order("ORD-9")
                {
                    "tool_calls": [
                        {
                            "id": "t1",
                            "type": "function",
                            "function": {
                                "name": "check_order",
                                "arguments": '{"order_id":"ORD-9"}',
                            },
                        }
                    ]
                },
                {"content": "Order ORD-9 is shipped ($49)."},
                # Turn 2: moderated -> no LLM call!
                # Turn 3: transfer_refunds -> tuple handoff follow-up
                {
                    "tool_calls": [
                        {
                            "id": "t2",
                            "type": "function",
                            "function": {"name": "transfer_refunds", "arguments": "{}"},
                        }
                    ]
                },
                {"content": "Handing you over now."},
                # Turn 4: issue_refund("ORD-9") -> suspends on ApproveRefundTask
                {
                    "tool_calls": [
                        {
                            "id": "t3",
                            "type": "function",
                            "function": {
                                "name": "issue_refund",
                                "arguments": '{"order_id":"ORD-9"}',
                            },
                        }
                    ]
                },
                # Turn 5: confirm_refund(True) -> POST /refunds -> final reply
                {
                    "tool_calls": [
                        {
                            "id": "t4",
                            "type": "function",
                            "function": {
                                "name": "confirm_refund",
                                "arguments": '{"approved":true}',
                            },
                        }
                    ]
                },
                {"content": "Refund RF-77 issued!"},
                # Turn 6: back_to_triage + end
                {
                    "tool_calls": [
                        {
                            "id": "t5",
                            "type": "function",
                            "function": {"name": "back_to_triage", "arguments": "{}"},
                        }
                    ]
                },
            ]
            with (
                MockOpenAIServer(responses) as llm_srv,
                run_server(
                    app,
                    target=target,
                    engine=engine,
                    dev=True,
                    env_extra={
                        "LIVETXT_BASE_URL": llm_srv.base_url + "/v1",
                        "LIVETXT_MODEL": "mock",
                    },
                ) as url,
            ):

                def send_sms(sid, body_text, state=None, **extra):
                    payload = {
                        "From": "+15551110000",
                        "To": "+15559990000",
                        "Body": body_text,
                        "MessageSid": sid,
                        **extra,
                    }
                    if state is not None:
                        payload["state"] = state
                    return http_post(url + "/v1/sms", payload)

                s1, _, r1 = send_sms("SM1", "Where is ORD-9?")
                s2, _, r2 = send_sms("SM2", "this is abuse", r1["state"])
                s3, _, r3 = send_sms("SM3", "I want a refund", r2["state"])
                s4, _, r4 = send_sms("SM4", "Refund ORD-9", r3["state"])
                s5, _, r5 = send_sms("SM5", "Yes confirm", r4["state"])
                # Duplicate retry of SM5 must not re-POST /refunds
                s5d, _, r5d = send_sms("SM5", "Yes confirm", r5["state"])
                # Return to triage and close
                s6, _, r6 = send_sms("SM6", "Go back", r5["state"], end=True)

                refund_posts = [x for x in api_log if x[1] == "/refunds"]
                config_gets = [x for x in api_log if x[1] == "/config"]
                assert [s1, s2, s3, s4, s5, s5d, s6] == [200] * 7
                assert r1["messages"] == [
                    "Welcome to Acme Wireless",
                    "Order ORD-9 is shipped ($49).",
                ]
                assert r2["messages"] == ["Please keep it respectful."]
                assert r3["messages"] == [
                    "Handing you over now.",
                    "Connected to Refund Specialist.",
                ]
                assert r4["messages"] == ["Confirm refund for order ORD-9?"]
                assert r5["messages"] == ["Refund RF-77 issued!"]
                assert (
                    r5d["duplicate"]
                    and not r5d["events"]
                    and r5d["state"] == r5["state"]
                )
                assert r6["state"]["closed"]
                user = r6["state"]["userdata"]
                assert user["refund_id"] == "RF-77" and user["phone"] == "+15551110000"
                assert len(user["notes"]) == 1
                assert len(config_gets) == len(refund_posts) == 1 and refund_posts[0][2]
                assert len(llm_srv.completion_requests) == 8
