"""Cross-engine checks for replay, SDK failures, application bindings and tools."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import secrets
import subprocess
import sys
import threading
import urllib.parse
from pathlib import Path
from typing import Any

import pytest
import test_workflows as workflows
from livekit.agents import (
    NOT_GIVEN,
    Agent,
    AgentSession,
    ChatContext,
    NotGivenOr,
    RunContext,
    function_tool,
    llm,
)

pytestmark = pytest.mark.usefixtures("workspace")
workspace = workflows.workspace


def http_post(url, data, **kwargs):
    if "raw_body" in kwargs:
        kwargs["raw_bytes"] = kwargs.pop("raw_body")
    status, headers, body = workflows.http_post(url, data, **kwargs)
    return status, body, headers


def run_check(path, *, target, engine):
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "livetxt.cli",
            "check",
            str(path),
            "--target",
            target,
            "--engine",
            engine,
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    return result.returncode, json.loads(result.stdout), result.stderr


@contextlib.contextmanager
def run_server(app, *, target, engine, simulate=True, env_extra=None):
    with workflows.run_server(
        app,
        target=target,
        engine=engine,
        dev=True,
        simulate=simulate,
        env_extra=env_extra,
    ) as url:
        yield url, None


def MockAPIServer(handler):
    def respond(rec):
        status, headers, body = handler(rec)
        return (
            status,
            headers,
            (body if isinstance(body, str) else json.dumps(body)).encode(),
        )

    return workflows.LoopbackServer(respond)


def MockOpenAIServer(handler):
    return workflows.MockOpenAIServer(
        [
            lambda rec, idx=i: handler({"body": rec["json"]}, idx)["message"]
            for i in range(3)
        ]
    )


class ScriptedLLM(llm.LLM):
    """Offline deterministic LLM for the real LiveKit Agents 1.8.11 oracle."""

    def __init__(self, frames: list[Any]):
        super().__init__()
        self._frames = iter(frames)

    def chat(self, *, chat_ctx, tools=None, conn_options=None, **kwargs):
        parent = self

        class _Stream(llm.LLMStream):
            async def _run(self):
                frame = next(parent._frames)
                if isinstance(frame, str):
                    delta = llm.ChoiceDelta(content=frame)
                else:
                    delta = llm.ChoiceDelta(
                        tool_calls=[
                            llm.FunctionToolCall(
                                name=frame["name"],
                                arguments=json.dumps(frame["args"]),
                                call_id="oracle_call_0",
                            )
                        ]
                    )
                self._event_ch.send_nowait(llm.ChatChunk(id="oracle_ch", delta=delta))

        return _Stream(
            self, chat_ctx=chat_ctx, tools=tools or [], conn_options=conn_options
        )


def _write(tmp_path: Path, filename: str, code: str) -> Path:
    path = tmp_path / filename
    path.write_text(code)
    return path


def test_denied_voice(tmp_path: Path, monkeypatch):

    agent_file = _write(
        tmp_path,
        "hangup_agent.py",
        '''
from livekit import agents, api
from livekit.agents import Agent, AgentSession, function_tool, get_job_context

class HangupBot(Agent):
    def __init__(self):
        super().__init__(instructions="Hangup bot")

    @function_tool
    async def hangup(self) -> str:
        """Delete room."""
        ctx = get_job_context()
        await ctx.api.room.delete_room(api.DeleteRoomRequest(room=ctx.room.name))
        return "deleted"

async def entrypoint(ctx: agents.JobContext):
    session = AgentSession(llm="openai/gpt-4o-mini")
    await session.start(agent=HangupBot(), room=ctx.room)

if __name__ == "__main__":
    agents.cli.run_app(agents.WorkerOptions(entrypoint_fnc=entrypoint))
''',
    )
    req = {
        "conversation": "c1",
        "id": "1",
        "input": "hang up",
        "model_frames": [{"name": "hangup", "args": {}}, "Fallback reply"],
    }
    with run_server(agent_file, target="python", engine="portable") as (url, _):
        st_port, b_port, _ = http_post(url + "/v1/run", req)
    assert st_port == 409
    assert b_port["error"] == "Voice room deletion unavailable"

    with run_server(agent_file, target="python", engine="sdk") as (url, _):
        st_sdk, b_sdk, _ = http_post(url + "/v1/run", req)
    assert st_sdk == 409 and "state" not in b_sdk


def test_http_failure(tmp_path: Path, monkeypatch):

    timeout_release = threading.Event()

    def api_handler(req):
        if req["path"] == "/huge":
            return (200, {}, "X" * 105000)
        timeout_release.wait(5)
        return (200, {}, {"ok": True})

    with MockAPIServer(api_handler) as api:
        agent_file = _write(
            tmp_path,
            "httpx_limits_agent.py",
            f'''
import httpx
from livekit import agents
from livekit.agents import Agent, AgentSession, function_tool

class LimBot(Agent):
    def __init__(self):
        super().__init__(instructions="Limits")

    @function_tool
    async def get_huge(self) -> str:
        """Fetch >100KB."""
        async with httpx.AsyncClient(base_url="{api.base_url}") as c:
            return (await c.get("/huge")).text

    @function_tool
    async def get_slow(self) -> str:
        """Timeout."""
        async with httpx.AsyncClient(base_url="{api.base_url}", timeout=0.15) as c:
            return (await c.get("/slow")).text

async def entrypoint(ctx: agents.JobContext):
    session = AgentSession(llm="openai/gpt-4o-mini")
    await session.start(agent=LimBot(), room=ctx.room)

if __name__ == "__main__":
    agents.cli.run_app(agents.WorkerOptions(entrypoint_fnc=entrypoint))
''',
        )
        req_huge = {
            "conversation": "h1",
            "id": "1",
            "input": "huge",
            "model_frames": [{"name": "get_huge", "args": {}}, "Fallback"],
        }
        req_slow = {
            "conversation": "s1",
            "id": "1",
            "input": "slow",
            "model_frames": [{"name": "get_slow", "args": {}}, "Fallback"],
        }

        with run_server(agent_file, target="python", engine="portable") as (url, _):
            st_ph, _, _ = http_post(url + "/v1/run", req_huge)
            st_ps, _, _ = http_post(url + "/v1/run", req_slow)
        assert st_ph == 413
        assert st_ps == 504

        with run_server(agent_file, target="python", engine="sdk") as (url, _):
            st_sh, b_sh, _ = http_post(url + "/v1/run", req_huge)
            st_ss, b_ss, _ = http_post(url + "/v1/run", req_slow)
        timeout_release.set()
        assert (
            st_sh == 413
            and st_ss == 504
            and "state" not in b_sh
            and "state" not in b_ss
        )


def test_greeting_io(tmp_path: Path, monkeypatch):

    with MockAPIServer(lambda req: (200, {}, {"tier": "vip"})) as api:
        agent_file = _write(
            tmp_path,
            "post_start_greeting.py",
            f'''
import random,httpx
from livekit import agents
from livekit.agents import Agent, AgentSession, function_tool

class Greeter(Agent):
    def __init__(self):
        super().__init__(instructions="Greet after tier lookup")

    @function_tool
    async def fetch_tier(self) -> str:
        """Fetch tier."""
        async with httpx.AsyncClient() as c:
            r = await c.get("{api.base_url}/tier")
        return r.json()["tier"]+str(random.randint(0,1000))

async def entrypoint(ctx: agents.JobContext):
    session = AgentSession(llm="openai/gpt-4o-mini")
    await session.start(agent=Greeter(), room=ctx.room)
    await session.generate_reply(instructions="Check tier and greet")

if __name__ == "__main__":
    agents.cli.run_app(agents.WorkerOptions(entrypoint_fnc=entrypoint))
''',
        )
        for target in ("python", "workers"):
            with run_server(agent_file, target=target, engine="portable") as (url, _):
                st1, b1, _ = http_post(
                    url + "/v1/run",
                    {
                        "conversation": "c1",
                        "id": "1",
                        "input": "",
                        "model_frames": [
                            {"name": "fetch_tier", "args": {}},
                            "Welcome VIP",
                        ],
                    },
                )
                assert st1 == 200 and b1["state"]["mode"] == "snapshot"
                st2, b2, _ = http_post(
                    url + "/v1/run",
                    {
                        "conversation": "c1",
                        "id": "2",
                        "input": "hello",
                        "state": b1["state"],
                        "model_frames": ["Hi again"],
                    },
                )
                assert st2 == 200 and b2["messages"] == ["Hi again"], b2

        with run_server(agent_file, target="python", engine="sdk") as (url, _):
            st1, b1, _ = http_post(
                url + "/v1/run",
                {
                    "conversation": "c1",
                    "id": "1",
                    "input": "",
                    "model_frames": [{"name": "fetch_tier", "args": {}}, "Welcome VIP"],
                },
            )
            st2, b2, _ = http_post(
                url + "/v1/run",
                {
                    "conversation": "c1",
                    "id": "2",
                    "input": "hello",
                    "state": b1["state"],
                    "model_frames": ["Hi again"],
                },
            )
            assert st1 == 200 and st2 == 200 and b2["messages"] == ["Hi again"]


def test_not_given(tmp_path: Path, monkeypatch):

    async def oracle():
        class MyAgent(Agent):
            def __init__(self, chat_ctx: NotGivenOr[ChatContext] = NOT_GIVEN):
                super().__init__(
                    instructions="Be helpful", chat_ctx=chat_ctx, llm=NOT_GIVEN
                )

        async with AgentSession(llm=ScriptedLLM(["Oracle ok"])) as sess:
            await sess.start(MyAgent())
            res = await sess.run(user_input="hi")
            return [
                e.item.text_content
                for e in res.events
                if e.type == "message" and e.item.role == "assistant"
            ]

    assert asyncio.run(oracle()) == ["Oracle ok"]

    f_ctx = _write(
        tmp_path,
        "ng_chat_ctx.py",
        """
from livekit import agents
from livekit.agents import Agent, AgentSession, ChatContext, NOT_GIVEN, NotGivenOr

class MyAgent(Agent):
    def __init__(self, chat_ctx: NotGivenOr[ChatContext] = NOT_GIVEN):
        super().__init__(instructions="Be helpful", chat_ctx=chat_ctx)

async def entrypoint(ctx: agents.JobContext):
    session = AgentSession(llm="openai/gpt-4o-mini")
    await session.start(agent=MyAgent(), room=ctx.room)

if __name__ == "__main__":
    agents.cli.run_app(agents.WorkerOptions(entrypoint_fnc=entrypoint))
""",
    )
    rc, rep, _ = run_check(f_ctx, target="workers", engine="portable")
    assert rc == 0 and rep["errors"] == []

    for target in ("python", "workers"):
        with run_server(f_ctx, target=target, engine="portable") as (url, _):
            st, b, _ = http_post(
                url + "/v1/run",
                {
                    "conversation": "c1",
                    "id": "1",
                    "input": "hi",
                    "model_frames": ["Hello"],
                },
            )
            assert st == 200 and b["messages"] == ["Hello"]

    f_llm = _write(
        tmp_path,
        "ng_llm.py",
        """
from livekit import agents
from livekit.agents import Agent, AgentSession, NOT_GIVEN

class MyAgent(Agent):
    def __init__(self):
        super().__init__(instructions="Be helpful", llm=NOT_GIVEN)

async def entrypoint(ctx: agents.JobContext):
    session = AgentSession(llm="openai/gpt-4o-mini")
    await session.start(agent=MyAgent(), room=ctx.room)

if __name__ == "__main__":
    agents.cli.run_app(agents.WorkerOptions(entrypoint_fnc=entrypoint))
""",
    )
    from test_replay import bundle

    mod = bundle(tmp_path, monkeypatch, f_llm.read_text())
    mod.SIMULATION = False

    async def capture(url, method, headers, body):
        assert json.loads(body)["model"] == "gpt-4o-mini"
        return mod.Response(json.dumps({"choices": [{"message": {"content": "ok"}}]}))

    monkeypatch.setattr(mod, "fetch", capture)
    monkeypatch.setenv("OPENAI_API_KEY", "local")
    response = mod.dispatch(
        "/v1/run",
        "POST",
        {},
        json.dumps({"conversation": "test", "id": "1", "input": "hi"}),
    )
    assert response.status == 200, response.body


def test_raw_object(tmp_path: Path, monkeypatch):

    raw_schema = {
        "name": "lookup_sku",
        "description": "Look up SKU",
        "parameters": {
            "type": "object",
            "properties": {"sku": {"type": "string"}},
            "required": ["sku"],
        },
    }

    async def oracle():
        class Catalog(Agent):
            def __init__(self):
                super().__init__(instructions="Catalog")

            @function_tool(raw_schema=raw_schema)
            async def lookup_sku(
                self, raw_arguments: dict[str, object], context: RunContext
            ) -> str:
                return f"SKU={raw_arguments['sku']}"

        async with AgentSession(
            llm=ScriptedLLM([{"name": "lookup_sku", "args": {"sku": "ABC-1"}}, "Done"])
        ) as sess:
            await sess.start(Catalog())
            res = await sess.run(user_input="check ABC-1")
            return [
                (e.item.output, e.item.is_error)
                for e in res.events
                if e.type == "function_call_output"
            ]

    assert asyncio.run(oracle()) == [("SKU=ABC-1", False)]

    agent_file = _write(
        tmp_path,
        "raw_schema_agent.py",
        """
from livekit import agents
from livekit.agents import Agent, AgentSession, RunContext, function_tool

RAW_SCHEMA = {
    "name": "lookup_sku",
    "description": "Look up SKU",
    "parameters": {"type": "object", "properties": {"sku": {"type": "string"}}, "required": ["sku"]},
}

class Catalog(Agent):
    def __init__(self):
        super().__init__(instructions="Catalog")

    @function_tool(raw_schema=RAW_SCHEMA)
    async def lookup_sku(self, raw_arguments: dict[str, object], context: RunContext) -> str:
        return f"SKU={raw_arguments['sku']}"

async def entrypoint(ctx: agents.JobContext):
    session = AgentSession(llm="openai/gpt-4o-mini")
    await session.start(agent=Catalog(), room=ctx.room)

if __name__ == "__main__":
    agents.cli.run_app(agents.WorkerOptions(entrypoint_fnc=entrypoint))
""",
    )
    rc, rep, _ = run_check(agent_file, target="workers", engine="portable")
    assert rc == 0 and rep["errors"] == []

    req = {
        "conversation": "c1",
        "id": "1",
        "input": "check",
        "model_frames": [{"name": "lookup_sku", "args": {"sku": "ABC-1"}}, "Done"],
    }
    for target in ("python", "workers"):
        with run_server(agent_file, target=target, engine="portable") as (url, _):
            st, b, _ = http_post(url + "/v1/run", req)
            assert st == 200
            tool_ev = next(e for e in b["events"] if e["type"] == "tool")
            assert not tool_ev["is_error"] and tool_ev["output"] == "SKU=ABC-1"

    with run_server(agent_file, target="python", engine="sdk") as (url, _):
        st, b, _ = http_post(url + "/v1/run", req)
        tool_ev = next(e for e in b["events"] if e["type"] == "tool")
        assert tool_ev["is_error"] is False and tool_ev["output"] == "SKU=ABC-1"


def test_unrecorded_http(tmp_path: Path, monkeypatch):

    with MockAPIServer(lambda req: (200, {}, {"charged": True})) as api:
        agent_file = _write(
            tmp_path,
            "http_client_charge.py",
            f'''
import http.client
from livekit import agents
from livekit.agents import Agent, AgentSession, AgentTask, function_tool

class Confirm(AgentTask[bool]):
    def __init__(self):
        super().__init__(instructions="Confirm")

    async def on_enter(self):
        await self.session.say("Confirm?")

    @function_tool
    async def yes(self):
        """Confirm."""
        self.complete(True)

class Buyer(Agent):
    def __init__(self):
        super().__init__(instructions="Buy")

    @function_tool
    async def buy(self) -> str:
        """Charge via http.client then confirm."""
        conn = http.client.HTTPConnection("127.0.0.1", {api.port})
        conn.request("POST", "/charge", body='{{"amount":100}}')
        r = conn.getresponse()
        r.read()
        conn.close()
        await Confirm()
        return "charged"

async def entrypoint(ctx: agents.JobContext):
    session = AgentSession(llm="openai/gpt-4o-mini")
    await session.start(agent=Buyer(), room=ctx.room)

if __name__ == "__main__":
    agents.cli.run_app(agents.WorkerOptions(entrypoint_fnc=entrypoint))
''',
        )
        for engine in ("portable", "sdk"):
            rc, rep, _ = run_check(agent_file, target="python", engine=engine)
            assert rc != 0 and any("http.client" in e for e in rep["errors"]), rep
        assert not api.requests


def test_application_binding(tmp_path: Path, monkeypatch):

    agent_file = _write(
        tmp_path,
        "env_worker.py",
        """
import os
from livekit import agents
from livekit.agents import Agent, AgentSession

class EnvBot(Agent):
    def __init__(self):
        super().__init__(instructions="Env")

    async def llm_node(self, chat_ctx, tools, model_settings):
        import hashlib
        assert "LIVETXT_KEY" not in os.environ
        assert os.getenv(key="REGION", default="none") == "local"
        assert "CATALOG" in os.environ and "OTHER" not in os.environ
        assert os.getenv("MISSING", default="fallback") == "fallback"
        assert os.getenv("MY_API_TOKEN")==os.environ["MY_API_TOKEN"]
        yield hashlib.sha256(os.environ.get("MY_API_TOKEN","").encode()).hexdigest()

async def entrypoint(ctx: agents.JobContext):
    session = AgentSession()
    await session.start(agent=EnvBot(), room=ctx.room)

if __name__ == "__main__":
    agents.cli.run_app(agents.WorkerOptions(entrypoint_fnc=entrypoint))
""",
    )
    token = secrets.token_hex(16)
    with run_server(
        agent_file,
        target="workers",
        engine="portable",
        simulate=False,
        env_extra={"MY_API_TOKEN": token, "REGION": "local", "CATALOG": "book"},
    ) as (url, _):
        st, b, _ = http_post(
            url + "/v1/run", {"conversation": "test", "id": "1", "input": "hi"}
        )
        assert st == 200 and b["messages"] == [
            hashlib.sha256(token.encode()).hexdigest()
        ], b
        assert token not in json.dumps(b)
        assert all(
            token not in p.read_text() for p in (tmp_path / ".livetxt").rglob("main.py")
        )


def test_private_context(tmp_path: Path, monkeypatch):

    agent_file = _write(
        tmp_path,
        "rag_task_leak.py",
        '''
from livekit import agents
from livekit.agents import Agent, AgentSession, AgentTask, function_tool

class SecretTask(AgentTask[str]):
    def __init__(self):
        super().__init__(instructions="Collect code")

    async def on_enter(self):
        await self.session.say("Enter code?")

    @function_tool
    async def submit_code(self, code: str) -> None:
        """Private task tool."""
        self.complete(code)

class ParentAgent(Agent):
    def __init__(self):
        super().__init__(instructions="Parent")

    async def on_user_turn_completed(self, turn_ctx, new_message):
        turn_ctx.add_message(role="system", content="EPHEMERAL_RAG")

    @function_tool
    async def run_verify(self) -> str:
        """Verify user."""
        code = await SecretTask()
        return f"verified:{code}"

async def entrypoint(ctx: agents.JobContext):
    session = AgentSession(llm="openai/gpt-4o-mini")
    await session.start(agent=ParentAgent(), room=ctx.room)

if __name__ == "__main__":
    agents.cli.run_app(agents.WorkerOptions(entrypoint_fnc=entrypoint))
''',
    )

    def run_for(engine: str) -> list[dict[str, Any]]:
        seen: list[list[dict[str, Any]]] = []

        def responder(rec, idx):
            seen.append(rec["body"]["messages"])
            if idx == 0:
                return {
                    "message": {
                        "role": "assistant",
                        "tool_calls": [
                            {
                                "id": "c1",
                                "type": "function",
                                "function": {"name": "run_verify", "arguments": "{}"},
                            }
                        ],
                    }
                }
            if idx == 1:
                return {
                    "message": {
                        "role": "assistant",
                        "tool_calls": [
                            {
                                "id": "c2",
                                "type": "function",
                                "function": {
                                    "name": "submit_code",
                                    "arguments": '{"code":"9999"}',
                                },
                            }
                        ],
                    }
                }
            return {"message": {"role": "assistant", "content": "Verified!"}}

        with MockOpenAIServer(responder) as oai:
            env = {
                "LIVETXT_BASE_URL": oai.base_url,
                "LIVETXT_MODEL": "mock",
                "LIVETXT_PROVIDER_KEY": "k",
            }
            with run_server(
                agent_file,
                target="python",
                engine=engine,
                simulate=False,
                env_extra=env,
            ) as (url, _):
                st1, b1, _ = http_post(
                    url + "/v1/run",
                    {"conversation": "c1", "id": "1", "input": "verify"},
                )
                st2, _b2, _ = http_post(
                    url + "/v1/run",
                    {
                        "conversation": "c1",
                        "id": "2",
                        "input": "9999",
                        "state": b1["state"],
                    },
                )
                assert st1 == 200 and st2 == 200
        return seen[-1]

    sdk_final = run_for("sdk")
    port_final = run_for("portable")
    assert "submit_code" not in json.dumps(sdk_final)
    assert "submit_code" not in json.dumps(port_final)


def test_registration(tmp_path: Path, monkeypatch):

    f_sess_tools = _write(
        tmp_path,
        "session_tools.py",
        '''
from livekit import agents
from livekit.agents import Agent, AgentSession, function_tool

@function_tool
async def get_hours() -> str:
    """Hours."""
    return "9am-5pm"

class Desk(Agent):
    def __init__(self):
        super().__init__(instructions="Help")

async def entrypoint(ctx: agents.JobContext):
    session = AgentSession(llm="openai/gpt-4o-mini", tools=[get_hours])
    await session.start(agent=Desk(), room=ctx.room)

if __name__ == "__main__":
    agents.cli.run_app(agents.WorkerOptions(entrypoint_fnc=entrypoint))
''',
    )
    assert run_check(f_sess_tools, target="workers", engine="portable")[0] == 0
    with run_server(f_sess_tools, target="python", engine="portable") as (url, _):
        _, b, _ = http_post(
            url + "/v1/run",
            {
                "conversation": "c1",
                "id": "1",
                "input": "hours",
                "model_frames": [{"name": "get_hours", "args": {}}, "ok"],
            },
        )
        assert any(e.get("output") == "9am-5pm" for e in b["events"]), b

    f_reuse = _write(
        tmp_path,
        "tool_reuse.py",
        '''
from livekit import agents
from livekit.agents import Agent, AgentSession, function_tool

async def ping() -> str:
    """Ping."""
    return "pong"

t1 = function_tool(ping, name="ping_one")
t2 = function_tool(ping, name="ping_two")

class Bot(Agent):
    def __init__(self):
        super().__init__(instructions="Bot", tools=[t1, t2])

async def entrypoint(ctx: agents.JobContext):
    session = AgentSession(llm="openai/gpt-4o-mini")
    await session.start(agent=Bot(), room=ctx.room)

if __name__ == "__main__":
    agents.cli.run_app(agents.WorkerOptions(entrypoint_fnc=entrypoint))
''',
    )
    with run_server(f_reuse, target="python", engine="portable") as (url, _):
        _, b, _ = http_post(
            url + "/v1/run",
            {
                "conversation": "c1",
                "id": "1",
                "input": "hi",
                "model_frames": [{"name": "ping_one", "args": {}}, "ok"],
            },
        )
        assert any(e.get("output") == "pong" for e in b["events"]), b

    f_bound = _write(
        tmp_path,
        "tool_bound.py",
        '''
from livekit import agents
from livekit.agents import Agent, AgentSession, function_tool

class Bot(Agent):
    def __init__(self):
        super().__init__(instructions="Bot", tools=[function_tool(self.work, name="work")])

    async def work(self) -> str:
        """Work."""
        return "done"

async def entrypoint(ctx: agents.JobContext):
    session = AgentSession(llm="openai/gpt-4o-mini")
    await session.start(agent=Bot(), room=ctx.room)

if __name__ == "__main__":
    agents.cli.run_app(agents.WorkerOptions(entrypoint_fnc=entrypoint))
''',
    )
    with run_server(f_bound, target="python", engine="portable") as (url, _):
        st, b, _ = http_post(
            url + "/v1/run",
            {
                "conversation": "c1",
                "id": "1",
                "input": "hi",
                "model_frames": [{"name": "work", "args": {}}, "ok"],
            },
        )
        assert st == 200 and any(e.get("output") == "done" for e in b["events"]), b

    f_msgid = _write(
        tmp_path,
        "msgid.py",
        """
from livekit import agents
from livekit.agents import Agent, AgentSession

class Bot(Agent):
    def __init__(self):
        super().__init__(instructions="Bot")
        self.ids = []

    async def on_user_turn_completed(self, turn_ctx, new_message):
        self.ids.append(new_message.id)

async def entrypoint(ctx: agents.JobContext):
    session = AgentSession(llm="openai/gpt-4o-mini")
    await session.start(agent=Bot(), room=ctx.room)

if __name__ == "__main__":
    agents.cli.run_app(agents.WorkerOptions(entrypoint_fnc=entrypoint))
""",
    )
    with run_server(f_msgid, target="python", engine="portable") as (url, _):
        st, b, _ = http_post(
            url + "/v1/run",
            {"conversation": "c1", "id": "1", "input": "hi", "model_frames": ["ok"]},
        )
        assert st == 200 and b["messages"] == ["ok"]


def test_batch_switch(tmp_path: Path, monkeypatch):

    f_batch = _write(
        tmp_path,
        "batch_handoff.py",
        '''
from dataclasses import dataclass
from livekit import agents
from livekit.agents import Agent, AgentSession, RunContext, function_tool

@dataclass
class State:
    second_ran: bool = False

class NextAgent(Agent):
    def __init__(self):
        super().__init__(instructions="Next")

class FirstAgent(Agent):
    def __init__(self):
        super().__init__(instructions="First")

    @function_tool
    async def switch_now(self, ctx: RunContext[State]) -> str:
        """Switch."""
        ctx.session.update_agent(NextAgent())
        return "switching"

    @function_tool
    async def dangerous_second(self, ctx: RunContext[State]) -> str:
        """Should not run after handoff."""
        ctx.userdata.second_ran = True
        return "ran"

async def entrypoint(ctx: agents.JobContext):
    session = AgentSession(userdata=State(), llm="openai/gpt-4o-mini")
    await session.start(agent=FirstAgent(), room=ctx.room)

if __name__ == "__main__":
    agents.cli.run_app(agents.WorkerOptions(entrypoint_fnc=entrypoint))
''',
    )
    with run_server(f_batch, target="python", engine="portable") as (url, _):
        st, b, _ = http_post(
            url + "/v1/run",
            {
                "conversation": "c1",
                "id": "1",
                "input": "go",
                "model_frames": [
                    {
                        "calls": [
                            {"name": "switch_now", "args": {}},
                            {"name": "dangerous_second", "args": {}},
                        ]
                    },
                    "Switching",
                ],
            },
        )
        assert st == 200
        assert not b["state"]["userdata"]["second_ran"]
        assert [e["name"] for e in b["events"] if e["type"] == "tool"] == ["switch_now"]

    f_order = _write(
        tmp_path,
        "handoff_order.py",
        '''
from livekit import agents
from livekit.agents import Agent, AgentSession, function_tool

class Spec(Agent):
    def __init__(self):
        super().__init__(instructions="Spec")

    async def on_enter(self):
        await self.session.say("Spec ready")

class Router(Agent):
    def __init__(self):
        super().__init__(instructions="Router")

    @function_tool
    async def escalate(self):
        """Escalate."""
        self.session.say("One moment please")
        return Spec(), "Escalated"

async def entrypoint(ctx: agents.JobContext):
    session = AgentSession(llm="openai/gpt-4o-mini")
    await session.start(agent=Router(), room=ctx.room)

if __name__ == "__main__":
    agents.cli.run_app(agents.WorkerOptions(entrypoint_fnc=entrypoint))
''',
    )
    req = {
        "conversation": "c1",
        "id": "1",
        "input": "escalate",
        "model_frames": [{"name": "escalate", "args": {}}, "Passing you over"],
    }
    with run_server(f_order, target="python", engine="sdk") as (url, _):
        _, b_sdk, _ = http_post(url + "/v1/run", req)
    with run_server(f_order, target="python", engine="portable") as (url, _):
        _, b_port, _ = http_post(url + "/v1/run", req)
    assert b_sdk["messages"] == ["One moment please", "Passing you over", "Spec ready"]
    assert b_port["messages"] == b_sdk["messages"]


def test_state_and_protocol(tmp_path: Path, monkeypatch):

    f_pyd = _write(
        tmp_path,
        "pyd_and_form.py",
        """
from pydantic import BaseModel
from livekit import agents
from livekit.agents import Agent, AgentSession

class Account(BaseModel):
    credits: int = 42

class Bot(Agent):
    def __init__(self):
        super().__init__(instructions="Bot")

    async def llm_node(self, chat_ctx, tools, model_settings):
        yield "Hello"

async def entrypoint(ctx: agents.JobContext):
    session = AgentSession(userdata=Account(), llm="openai/gpt-4o-mini")
    await session.start(agent=Bot(), room=ctx.room)

if __name__ == "__main__":
    agents.cli.run_app(agents.WorkerOptions(entrypoint_fnc=entrypoint))
""",
    )
    with run_server(f_pyd, target="python", engine="sdk") as (url, _):
        st, b, _ = http_post(
            url + "/v1/run",
            {
                "conversation": "sdk",
                "id": "1",
                "input": "hi",
                "model_frames": ["Hello"],
            },
        )
        assert st == 200 and b["state"]["userdata"] == {"credits": 42}

    with run_server(f_pyd, target="python", engine="portable", simulate=False) as (
        url,
        _,
    ):
        st, b, _ = http_post(
            url + "/v1/run", {"conversation": "c1", "id": "1", "input": "hi"}
        )
        assert st == 200 and b["state"]["userdata"] == {"credits": 42}

        form = urllib.parse.urlencode(
            {
                "From": "+15551112222",
                "To": "+15553334444",
                "Body": "hi",
                "MessageSid": "SM1",
            }
        ).encode()
        st_lc, _, _ = http_post(
            url + "/v1/sms",
            None,
            raw_body=form,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        st_uc, b_uc, _ = http_post(
            url + "/v1/sms",
            None,
            raw_body=form,
            headers={"Content-Type": "APPLICATION/X-WWW-FORM-URLENCODED"},
        )
        assert st_uc == 200 and b_uc["messages"] == ["Hello"]
        assert st_lc == 200

    f_auth = _write(
        tmp_path,
        "benign_auth_field.py",
        """
from dataclasses import dataclass
from livekit import agents
from livekit.agents import Agent, AgentSession, ChatContext

@dataclass
class UserState:
    authorization_code: str = "AUTH-42"
    authorization_number: str = "1234"
    secret_santa_group: str = ""

class Bot(Agent):
    def __init__(self):
        super().__init__(instructions="Bot")

        self.memory = ChatContext.empty()
        self.first = self.memory.add_message(role="user", content="first")

    async def llm_node(self, chat_ctx, tools, model_settings):
        assert self.first is self.memory.items[0]
        self.memory.add_message(role="user", content="next")
        yield self.first.text_content + str(len(self.memory.items))

async def entrypoint(ctx: agents.JobContext):
    session = AgentSession(userdata=UserState(), llm="openai/gpt-4o-mini")
    await session.start(agent=Bot(), room=ctx.room)

if __name__ == "__main__":
    agents.cli.run_app(agents.WorkerOptions(entrypoint_fnc=entrypoint))
""",
    )
    with run_server(f_auth, target="python", engine="portable", simulate=False) as (
        url,
        _,
    ):
        st, b, _ = http_post(
            url + "/v1/run",
            {"conversation": "c1", "id": "1", "input": "hi"},
        )
        assert st == 200 and b["state"]["userdata"]["authorization_code"] == "AUTH-42"
        assert b["state"]["mode"] == "snapshot" and b["messages"] == ["first2"]
        st, b, _ = http_post(
            url + "/v1/run",
            {"conversation": "c1", "id": "2", "input": "hi", "state": b["state"]},
        )
        assert st == 200 and b["messages"] == ["first3"]


def test_container_binding_names_only(tmp_path, monkeypatch):
    monkeypatch.setenv("SHOP_KEY", "synthetic-value-123")
    app = Path(__file__).resolve().parents[1] / "examples/shop/worker.py"
    cmd = [
        sys.executable,
        "-m",
        "livetxt.cli",
        "build",
        str(app),
        "--target",
        "cloudflare",
        "--env",
    ]
    bad = subprocess.run(
        cmd + ["SHOP_KEY=value"], cwd=tmp_path, capture_output=True, check=False
    )
    assert bad.returncode == 2 and b"never a value" in bad.stderr
    subprocess.run(cmd + ["SHOP_KEY", "--env", "CATALOG"], cwd=tmp_path, check=True)
    (edge,) = (tmp_path / ".livetxt").rglob("edge.js")
    assert all(name in edge.read_text() for name in ("SHOP_KEY", "CATALOG"))
    assert b"synthetic-value-123" not in edge.read_bytes()
