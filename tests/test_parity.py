"""Cross-engine regression tests for multi-module agents, state and transports."""

import base64
import http.client
import http.server
import importlib.util
import json
import os
import socket
import socketserver
import subprocess
import sys
import tempfile
import threading
from email.message import Message
from http.server import ThreadingHTTPServer
from io import BytesIO
from pathlib import Path

from agent_harness import CLEAN_REPO as REPO
from agent_harness import MockOpenAI, run_agent

from livetxt import playground
from livetxt.cli import build
from livetxt.project import Project


def _tool_outputs(turn_body):
    return [e["output"] for e in turn_body.get("events", []) if e.get("type") == "tool"]


def test_module_tool_identity():
    main_src = """
import mod_a
import mod_b
from livekit.agents import Agent, AgentSession, JobContext, WorkerOptions, cli, function_tool

class AgentB(Agent):
    def __init__(self):
        super().__init__(instructions="B", tools=[mod_b.lookup])

class AgentA(Agent):
    def __init__(self):
        super().__init__(instructions="A", tools=[mod_a.lookup])
    @function_tool
    async def to_b(self) -> AgentB:
        return AgentB()

async def entrypoint(ctx: JobContext):
    await AgentSession(llm="openai/gpt-4o-mini").start(agent=AgentA(), room=ctx.room)

if __name__ == "__main__":
    cli.run_app(WorkerOptions(entrypoint_fnc=entrypoint))
"""
    extra = {
        "mod_a.py": 'from livekit.agents import function_tool\n@function_tool\nasync def lookup(key: str) -> str:\n    return "FROM_MOD_A:" + key\n',
        "mod_b.py": 'from livekit.agents import function_tool\n@function_tool\nasync def lookup(key: str) -> str:\n    return "FROM_MOD_B:" + key\n',
    }
    turns = [
        {
            "input": "1",
            "model_frames": [{"name": "lookup", "args": {"key": "k1"}}, "d1"],
        },
        {"input": "2", "model_frames": [{"name": "to_b", "args": {}}]},
        {
            "input": "3",
            "model_frames": [{"name": "lookup", "args": {"key": "k2"}}, "d3"],
        },
    ]
    p = run_agent(main_src, engine="portable", extra_files=extra, turns=turns)
    s = run_agent(main_src, engine="sdk", extra_files=extra, turns=turns)

    assert [st for st, _ in s] == [200, 200, 200]
    assert _tool_outputs(s[2][1]) == ["FROM_MOD_B:k2"]

    assert [st for st, _ in p] == [200, 200, 200]
    assert p[1][1]["state"]["mode"] == "snapshot"
    assert _tool_outputs(p[2][1]) == ["FROM_MOD_B:k2"]


def test_context_pairing():
    src = """
from livekit.agents import Agent, AgentSession, AgentTask, JobContext, WorkerOptions, cli, function_tool

class SubTask(AgentTask[str]):
    def __init__(self, chat_ctx):
        super().__init__(instructions="Sub", chat_ctx=chat_ctx)
    async def on_enter(self):
        await self.session.say("Sub prompt")
    @function_tool
    async def finish(self, v: str):
        self.complete(v)

class Parent(Agent):
    def __init__(self):
        super().__init__(instructions="Parent")
    @function_tool
    async def launch(self) -> str:
        return await SubTask(chat_ctx=self.chat_ctx)

async def entrypoint(ctx: JobContext):
    await AgentSession(llm="openai/gpt-4o-mini").start(agent=Parent(), room=ctx.room)

if __name__ == "__main__":
    cli.run_app(WorkerOptions(entrypoint_fnc=entrypoint))
"""

    def mock_fn(body, idx):
        if idx == 0:
            return {
                "id": "1",
                "object": "chat.completion",
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": None,
                            "tool_calls": [
                                {
                                    "id": "c1",
                                    "type": "function",
                                    "function": {"name": "launch", "arguments": "{}"},
                                }
                            ],
                        },
                        "finish_reason": "tool_calls",
                    }
                ],
            }
        if idx == 1:
            return {
                "id": "2",
                "object": "chat.completion",
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": None,
                            "tool_calls": [
                                {
                                    "id": "c2",
                                    "type": "function",
                                    "function": {
                                        "name": "finish",
                                        "arguments": '{"v":"done"}',
                                    },
                                }
                            ],
                        },
                        "finish_reason": "tool_calls",
                    }
                ],
            }
        return {
            "id": "3",
            "object": "chat.completion",
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": "Parent final"},
                    "finish_reason": "stop",
                }
            ],
        }

    with MockOpenAI(mock_fn) as p_mock:
        env = {
            "LIVETXT_BASE_URL": f"http://127.0.0.1:{p_mock.port}/v1",
            "LIVETXT_MODEL": "mock",
        }
        p = run_agent(
            src,
            engine="portable",
            simulate=False,
            env_extra=env,
            turns=[{"input": "go"}, {"input": "finish it"}],
        )
        assert [st for st, _ in p] == [200, 200]
        sub_msgs = p_mock.received[1][2]["messages"]
        parent_msgs = p_mock.received[2][2]["messages"]

    with MockOpenAI(mock_fn) as s_mock:
        env = {
            "LIVETXT_BASE_URL": f"http://127.0.0.1:{s_mock.port}/v1",
            "LIVETXT_MODEL": "mock",
        }
        s = run_agent(
            src,
            engine="sdk",
            simulate=False,
            env_extra=env,
            turns=[{"input": "go"}, {"input": "finish it"}],
        )
        assert [st for st, _ in s] == [200, 200]
        sdk_sub_msgs = s_mock.received[1][2]["messages"]
        sdk_parent_msgs = s_mock.received[2][2]["messages"]

    tc_idx_sdk = next(i for i, m in enumerate(sdk_sub_msgs) if "tool_calls" in m)
    assert sdk_sub_msgs[tc_idx_sdk + 1]["role"] == "tool"
    assert not any(
        tc["function"]["name"] == "finish"
        for m in sdk_parent_msgs
        for tc in m.get("tool_calls", [])
    )

    for messages in (sub_msgs, parent_msgs):
        for i, m in enumerate(messages):
            if "tool_calls" in m:
                assert messages[i + 1]["role"] == "tool"
                assert messages[i + 1]["tool_call_id"] == m["tool_calls"][0]["id"]
    assert not any(
        tc["function"]["name"] == "finish"
        for m in parent_msgs
        for tc in m.get("tool_calls", [])
    )


def test_sdk_task_options():
    src_llm = """
from livekit.agents import inference, Agent, AgentSession, AgentTask, JobContext, WorkerOptions, cli, function_tool

class SubTask(AgentTask[str]):
    def __init__(self):
        super().__init__(instructions="Sub", tts=inference.TTS("test"), stt=inference.STT("test"), llm="openai/gpt-4o-mini")
    async def on_enter(self):
        await self.session.say("Ask?")
    @function_tool
    async def submit(self, val: str):
        self.complete(val)

class Main(Agent):
    def __init__(self):
        super().__init__(instructions="Main")
    @function_tool
    async def go(self) -> str:
        return await SubTask()

async def entrypoint(ctx: JobContext):
    await AgentSession(llm="openai/gpt-4o-mini").start(agent=Main(), room=ctx.room)

if __name__ == "__main__":
    cli.run_app(WorkerOptions(entrypoint_fnc=entrypoint))
"""
    p = run_agent(
        src_llm,
        engine="portable",
        turns=[
            {"input": "start", "model_frames": [{"name": "go", "args": {}}]},
            {
                "input": "ok",
                "model_frames": [{"name": "submit", "args": {"val": "yes"}}, "Done"],
            },
        ],
    )
    assert [st for st, _ in p] == [200, 200]
    assert p[0][1]["messages"] == ["Ask?"]
    assert p[1][1]["messages"] == ["Done"]

    s = run_agent(
        src_llm,
        engine="sdk",
        turns=[
            {"input": "start", "model_frames": [{"name": "go", "args": {}}]},
            {
                "input": "ok",
                "model_frames": [{"name": "submit", "args": {"val": "yes"}}, "Done"],
            },
        ],
    )
    assert [st for st, _ in s] == [200, 200]
    assert s[0][1]["messages"] == ["Ask?"]
    assert s[1][1]["messages"] == ["Done"]


def test_dynamic_binding():
    src = """
import functools
from livekit.agents import Agent, AgentSession, JobContext, WorkerOptions, cli, function_tool

async def base_calc(multiplier: int, x: int) -> str:
    return str(multiplier * x)

class B(Agent):
    def __init__(self, mult: int):
        tool = function_tool(functools.partial(base_calc, mult), name="scale", description="Scale x")
        super().__init__(instructions="B", tools=[tool])

class A(Agent):
    def __init__(self):
        super().__init__(instructions="A")
    @function_tool
    async def go_b(self) -> B:
        return B(10)

async def entrypoint(ctx: JobContext):
    await AgentSession(llm="openai/gpt-4o-mini").start(agent=A(), room=ctx.room)

if __name__ == "__main__":
    cli.run_app(WorkerOptions(entrypoint_fnc=entrypoint))
"""
    turns = [
        {"input": "go", "model_frames": [{"name": "go_b", "args": {}}]},
        {
            "input": "scale 3",
            "model_frames": [{"name": "scale", "args": {"x": 3}}, "30"],
        },
    ]
    s = run_agent(src, engine="sdk", turns=turns)
    assert [st for st, _ in s] == [200, 200] and s[1][1]["messages"] == ["30"]

    p = run_agent(src, engine="portable", turns=turns)
    assert p[0][1]["state"]["mode"] == "replay"
    assert p[1][0] == 200 and _tool_outputs(p[1][1]) == ["30"]


def test_tool_recovery():
    src = """
from livekit.agents import Agent, AgentSession, JobContext, WorkerOptions, cli, function_tool

class A(Agent):
    def __init__(self): super().__init__(instructions="A")
    @function_tool
    async def add(self, x: int) -> str: return str(x + 1)

async def entrypoint(ctx: JobContext):
    await AgentSession(llm="openai/gpt-4o-mini", max_tool_steps=1).start(agent=A(), room=ctx.room)

if __name__ == "__main__":
    cli.run_app(WorkerOptions(entrypoint_fnc=entrypoint))
"""
    cases = [
        [{"name": "nonexistent", "args": {}}, "Recovered"],
        [{"name": "add", "args": {"x": "bad"}}, "Recovered"],
        [{"name": "add", "args": {"x": 1}}, {"name": "add", "args": {"x": 2}}, "Final"],
    ]
    for frames in cases:
        s = run_agent(
            src, engine="sdk", turns=[{"input": "go", "model_frames": frames}]
        )
        p = run_agent(
            src, engine="portable", turns=[{"input": "go", "model_frames": frames}]
        )
        assert s[0][0] == 200
        if isinstance(frames[1], dict):
            assert p[0][0] == 502 and "tool_choice" in p[0][1]["error"]
        else:
            assert p[0][0] == 200
            assert len(_tool_outputs(p[0][1])) == 1


def test_setup_draw():
    requests = []

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append(self.path)
            raw = json.dumps({"path": self.path}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, *a):
            pass

    srv = socketserver.TCPServer(("127.0.0.1", 0), H)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        src = f"""
import random, httpx
from livekit.agents import Agent, AgentSession, JobContext, WorkerOptions, cli

class A(Agent):
    def __init__(self, p): super().__init__(instructions=p)

async def entrypoint(ctx: JobContext):
    bucket = random.randint(1, 1000000000)
    async with httpx.AsyncClient() as c:
        r = await c.get(f"http://127.0.0.1:{port}/{{bucket}}")
    await AgentSession(llm="openai/gpt-4o-mini").start(agent=A(r.json()["path"]), room=ctx.room)
    async with httpx.AsyncClient() as c:
        assert (await c.get("http://127.0.0.1:{port}/after")).json()["path"] == "/after"

if __name__ == "__main__":
    cli.run_app(WorkerOptions(entrypoint_fnc=entrypoint))
"""
        turns = [
            {"input": "t1", "model_frames": ["r1"]},
            {"input": "t2", "model_frames": ["r2"]},
        ]
        s = run_agent(src, engine="sdk", turns=turns)
        p = run_agent(src, engine="portable", turns=turns)
        assert [st for st, _ in s] == [200, 200]
        assert p[0][0] == 200 and p[0][1]["state"]["mode"] == "snapshot"
        assert p[1][0] == 200
        assert requests.count("/after") == 2 and len(requests) == 4
    finally:
        srv.shutdown()
        srv.server_close()


def test_import_aliases():
    src_uuid = """
from uuid import uuid4
from random import choice
from time import time
from os import system
from livekit.agents import Agent, AgentSession, AgentTask as TaskBase, JobContext, WorkerOptions, cli, function_tool

class Sub(TaskBase[str]):
    def __init__(self): super().__init__(instructions="Sub")
    @function_tool
    async def submit(self): self.complete(str(uuid4()))

class A(Agent):
    def __init__(self): super().__init__(instructions="A")
    @function_tool
    async def make_id(self) -> str:
        _ = (choice, time, system)
        return str(uuid4())

async def entrypoint(ctx: JobContext):
    await AgentSession(llm="openai/gpt-4o-mini").start(agent=A(), room=ctx.room)

if __name__ == "__main__":
    cli.run_app(WorkerOptions(entrypoint_fnc=entrypoint))
"""
    with tempfile.TemporaryDirectory() as td:
        fp = Path(td) / "a.py"
        fp.write_text(src_uuid)
        proj = Project(fp, "python", "sdk")
        assert proj.tasks and any("uuid.uuid4" in r for r in proj.warnings)
        portable = Project(fp)
        assert any("uuid.uuid4" in r for r in portable.replay_risks)


def test_ephemeral_order():
    src = """
from livekit.agents import Agent, AgentSession, JobContext, WorkerOptions, cli

class A(Agent):
    def __init__(self): super().__init__(instructions="A")
    async def on_enter(self):
        await self.session.say("First normal")
        await self.session.say("Second ephemeral", add_to_chat_ctx=False)
        await self.session.say("Third normal")

async def entrypoint(ctx: JobContext):
    await AgentSession(llm="openai/gpt-4o-mini").start(agent=A(), room=ctx.room)

if __name__ == "__main__":
    cli.run_app(WorkerOptions(entrypoint_fnc=entrypoint))
"""
    p = run_agent(
        src, engine="portable", turns=[{"input": "hi", "model_frames": ["Reply"]}]
    )
    s = run_agent(src, engine="sdk", turns=[{"input": "hi", "model_frames": ["Reply"]}])
    assert p[0][1]["messages"] == [
        "First normal",
        "Second ephemeral",
        "Third normal",
        "Reply",
    ]
    assert s[0][1]["messages"] == p[0][1]["messages"]


def test_custom_fields():
    src = """
from dataclasses import dataclass
from livekit.agents import Agent, AgentSession, JobContext, RunContext, WorkerOptions, cli, function_tool, get_job_context

@dataclass
class Cart:
    items: int = 0
    def __post_init__(self):
        self._tag = "INIT"

class A(Agent):
    def __init__(self): super().__init__(instructions="A")
    @function_tool
    async def mutate(self, ctx: RunContext[Cart]) -> str:
        ctx.userdata._tag = "MUTATED"
        await get_job_context().room.local_participant.set_attributes({"verified": "true"})
        return "ok"
    @function_tool
    async def read(self, ctx: RunContext[Cart]) -> str:
        tag = getattr(ctx.userdata, "_tag", "MISSING")
        ver = get_job_context().room.local_participant.attributes.get("verified", "NO")
        return f"{tag}|{ver}"

async def entrypoint(ctx: JobContext):
    await AgentSession(userdata=Cart(), llm="openai/gpt-4o-mini").start(agent=A(), room=ctx.room)

if __name__ == "__main__":
    cli.run_app(WorkerOptions(entrypoint_fnc=entrypoint))
"""
    turns = [
        {"input": "1", "model_frames": [{"name": "mutate", "args": {}}, "d1"]},
        {"input": "2", "model_frames": [{"name": "read", "args": {}}, "d2"]},
    ]
    s = run_agent(src, engine="sdk", turns=turns)
    p = run_agent(src, engine="portable", turns=turns)
    assert _tool_outputs(s[1][1]) == ["MUTATED|true"]
    assert _tool_outputs(p[1][1]) == ["MUTATED|true"]


def test_stop_context():
    src = """
from livekit.agents import Agent, AgentSession, JobContext, StopResponse, WorkerOptions, cli

class A(Agent):
    def __init__(self): super().__init__(instructions="A")
    async def on_user_turn_completed(self, turn_ctx, new_message):
        if new_message.text_content == "stop":
            turn_ctx.add_message(role="system", content="LEAKED_ON_STOP")
            raise StopResponse()

async def entrypoint(ctx: JobContext):
    await AgentSession(llm="openai/gpt-4o-mini").start(agent=A(), room=ctx.room)

if __name__ == "__main__":
    cli.run_app(WorkerOptions(entrypoint_fnc=entrypoint))
"""
    reply = lambda b, i: {
        "id": "1",
        "object": "chat.completion",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": "ok"},
                "finish_reason": "stop",
            }
        ],
    }
    with MockOpenAI(reply) as pm:
        env = {
            "LIVETXT_BASE_URL": f"http://127.0.0.1:{pm.port}/v1",
            "LIVETXT_MODEL": "mock",
        }
        run_agent(
            src,
            engine="portable",
            simulate=False,
            env_extra=env,
            turns=[{"input": "stop"}, {"input": "hi"}],
        )
        assert not any(
            "LEAKED_ON_STOP" in str(m) for m in pm.received[0][2]["messages"]
        )
    with MockOpenAI(reply) as sm:
        env = {
            "LIVETXT_BASE_URL": f"http://127.0.0.1:{sm.port}/v1",
            "LIVETXT_MODEL": "mock",
        }
        run_agent(
            src,
            engine="sdk",
            simulate=False,
            env_extra=env,
            turns=[{"input": "stop"}, {"input": "hi"}],
        )
        assert not any(
            "LEAKED_ON_STOP" in str(m) for m in sm.received[0][2]["messages"]
        )


def test_provider_guard():
    src = """
from livekit.agents import Agent, AgentSession, JobContext, WorkerOptions, cli
from livekit.plugins import openai

class A(Agent):
    def __init__(self): super().__init__(instructions="A")

async def entrypoint(ctx: JobContext):
    await AgentSession(llm=openai.LLM.with_groq(model="llama-3.3-70b-versatile")).start(agent=A(), room=ctx.room)

if __name__ == "__main__":
    cli.run_app(WorkerOptions(entrypoint_fnc=entrypoint))
"""
    orig = os.getcwd()
    old_key = os.environ.get("OPENAI_API_KEY")
    try:
        with tempfile.TemporaryDirectory() as td:
            os.chdir(td)
            p = Path(td) / "groq.py"
            p.write_text(src)
            root = build(
                p, "groq", dev=True, simulate=False, target="python", engine="portable"
            )
            spec = importlib.util.spec_from_file_location("main", root / "main.py")
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            mod.LOCAL_KEY = "k"
            captured = []

            async def fake_fetch(url, method, headers, body, **kw):
                captured.append(
                    (url, headers.get("Authorization"), json.loads(body).get("model"))
                )
                return mod.Response(
                    json.dumps(
                        {
                            "choices": [
                                {"message": {"content": "ok"}, "finish_reason": "stop"}
                            ]
                        }
                    )
                )

            mod.fetch = fake_fetch
            os.environ["OPENAI_API_KEY"] = "sk-FAKE-TEST"
            res = mod.dispatch(
                "/v1/run",
                "POST",
                {"content-type": "application/json"},
                json.dumps({"conversation": "c", "id": "1", "input": "hi"}),
            )
            assert res.status == 503
            assert captured == []
    finally:
        os.chdir(orig)
        if old_key is None:
            os.environ.pop("OPENAI_API_KEY", None)
        else:
            os.environ["OPENAI_API_KEY"] = old_key


def test_tools_and_handoffs():
    src = """
from dataclasses import dataclass
from livekit.agents import Agent, AgentSession, JobContext, StopResponse, WorkerOptions, cli, function_tool

@dataclass
class Receipt:
    id: str

@function_tool
async def extra(x: int) -> str:
    return f"extra:{x}"

class B(Agent):
    def __init__(self): super().__init__(instructions="B")

class A(Agent):
    def __init__(self, tools_arg=()):
        super().__init__(instructions="A", tools=tools_arg)
    @function_tool
    async def rev_handoff(self): return "Going to B", B()
    @function_tool
    async def buy(self) -> Receipt: return Receipt("r1")
    @function_tool
    async def quiet(self) -> str: raise StopResponse()

async def entrypoint(ctx: JobContext):
    await AgentSession(llm="openai/gpt-4o-mini").start(agent=A(), room=ctx.room)

if __name__ == "__main__":
    cli.run_app(WorkerOptions(entrypoint_fnc=entrypoint))
"""
    assert (
        run_agent(
            src,
            engine="sdk",
            turns=[
                {
                    "input": "1",
                    "model_frames": [{"name": "rev_handoff", "args": {}}, "Bye"],
                }
            ],
        )[0][0]
        == 200
    )
    assert (
        run_agent(
            src,
            engine="portable",
            turns=[
                {
                    "input": "1",
                    "model_frames": [{"name": "rev_handoff", "args": {}}, "Bye"],
                }
            ],
        )[0][0]
        == 200
    )

    assert (
        run_agent(
            src,
            engine="sdk",
            turns=[{"input": "1", "model_frames": [{"name": "buy", "args": {}}, "Ok"]}],
        )[0][0]
        == 200
    )
    assert (
        run_agent(
            src,
            engine="portable",
            turns=[{"input": "1", "model_frames": [{"name": "buy", "args": {}}, "Ok"]}],
        )[0][0]
        == 200
    )

    assert (
        run_agent(
            src,
            engine="sdk",
            turns=[{"input": "1", "model_frames": [{"name": "quiet", "args": {}}]}],
        )[0][0]
        == 200
    )
    assert (
        run_agent(
            src,
            engine="portable",
            turns=[{"input": "1", "model_frames": [{"name": "quiet", "args": {}}]}],
        )[0][0]
        == 200
    )

    src_none = src.replace("agent=A()", "agent=A(tools_arg=None)")
    assert (
        run_agent(
            src_none, engine="sdk", turns=[{"input": "1", "model_frames": ["Ok"]}]
        )[0][0]
        == 200
    )
    assert (
        run_agent(
            src_none, engine="portable", turns=[{"input": "1", "model_frames": ["Ok"]}]
        )[0][0]
        == 200
    )

    src_gen = """
from livekit.agents import Agent, AgentSession, JobContext, WorkerOptions, cli, function_tool
@function_tool
async def extra(x: int) -> str: return f"extra:{x}"
class A(Agent):
    def __init__(self): super().__init__(instructions="A")
    async def llm_node(self, chat_ctx, tools, model_settings):
        tools.append(extra)
        async for c in Agent.default.llm_node(self, chat_ctx, tools, model_settings):
            yield c
async def entrypoint(ctx: JobContext):
    await AgentSession(llm="openai/gpt-4o-mini").start(agent=A(), room=ctx.room)
if __name__ == "__main__":
    cli.run_app(WorkerOptions(entrypoint_fnc=entrypoint))
"""
    assert (
        run_agent(
            src_gen,
            engine="sdk",
            turns=[
                {
                    "input": "1",
                    "model_frames": [{"name": "extra", "args": {"x": 7}}, "Ok"],
                }
            ],
        )[0][0]
        == 200
    )
    assert (
        run_agent(
            src_gen,
            engine="portable",
            turns=[
                {
                    "input": "1",
                    "model_frames": [{"name": "extra", "args": {"x": 7}}, "Ok"],
                }
            ],
        )[0][0]
        == 200
    )


def test_http_client():

    class H(http.server.BaseHTTPRequestHandler):
        def do_HEAD(self):
            self.send_response(204)
            self.end_headers()

        def do_GET(self):
            if self.path == "/latin":
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; charset=iso-8859-1")
                self.end_headers()
                self.wfile.write("café".encode("latin-1"))
            elif "err" in self.path:
                self.send_response(500)
                self.end_headers()
                self.wfile.write(b"err")
            else:
                raw = json.dumps({"path": self.path}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        def log_message(self, *a):
            pass

    srv = socketserver.TCPServer(("127.0.0.1", 0), H)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        src = f"""
import httpx
from livekit.agents import Agent, AgentSession, JobContext, WorkerOptions, cli, function_tool

class A(Agent):
    def __init__(self): super().__init__(instructions="A")
    @function_tool
    async def fetch_item(self) -> str:
        async with httpx.AsyncClient(base_url="http://127.0.0.1:{port}/api/v1") as c:
            assert (await c.head("items")).status_code == 204
            assert issubclass(httpx.ConnectError,httpx.RequestError)
            assert issubclass(httpx.TimeoutException,httpx.HTTPError)
            return (await c.get("/items")).json()["path"]
    @function_tool
    async def fetch_latin(self) -> str:
        async with httpx.AsyncClient() as c:
            response = await c.get("http://127.0.0.1:{port}/latin")
            assert response.headers["Content-Type"].startswith("text/plain")
            assert response.content == "café".encode("latin-1")
            return response.text
    @function_tool
    async def fetch_err(self) -> str:
        async with httpx.AsyncClient() as c:
            try:
                (await c.get("http://127.0.0.1:{port}/err")).raise_for_status()
            except httpx.HTTPError as exc:
                assert isinstance(exc,httpx.HTTPStatusError)
                return "handled"
            return "ok"

async def entrypoint(ctx: JobContext):
    await AgentSession(llm="openai/gpt-4o-mini").start(agent=A(), room=ctx.room)

if __name__ == "__main__":
    cli.run_app(WorkerOptions(entrypoint_fnc=entrypoint))
"""
        r1 = run_agent(
            src,
            engine="portable",
            turns=[
                {
                    "input": "1",
                    "model_frames": [{"name": "fetch_item", "args": {}}, "ok"],
                }
            ],
        )
        assert _tool_outputs(r1[0][1]) == ["/api/v1/items"]

        r2 = run_agent(
            src,
            engine="portable",
            turns=[
                {
                    "input": "2",
                    "model_frames": [{"name": "fetch_err", "args": {}}, "ok"],
                }
            ],
        )
        assert _tool_outputs(r2[0][1]) == ["handled"]
        latin = run_agent(
            src,
            engine="portable",
            turns=[
                {
                    "input": "3",
                    "model_frames": [{"name": "fetch_latin", "args": {}}, "ok"],
                }
            ],
        )
        assert _tool_outputs(latin[0][1]) == ["café"]
    finally:
        srv.shutdown()
        srv.server_close()


def test_state_keys():
    src_auth = """
from dataclasses import dataclass
from typing import Optional
from livekit.agents import Agent, AgentSession, JobContext, WorkerOptions, cli
@dataclass
class Patient: prior_authorization: Optional[str] = None
class A(Agent):
    def __init__(self): super().__init__(instructions="A")
async def entrypoint(ctx: JobContext):
    await AgentSession(userdata=Patient(), llm="openai/gpt-4o-mini").start(agent=A(), room=ctx.room)
if __name__ == "__main__":
    cli.run_app(WorkerOptions(entrypoint_fnc=entrypoint))
"""
    src_enum = """
from dataclasses import dataclass, field
from enum import Enum
from livekit.agents import Agent, AgentSession, JobContext, WorkerOptions, cli
class Dept(Enum): SALES = "sales"
@dataclass
class S: counts: dict = field(default_factory=lambda: {Dept.SALES: 1})
class A(Agent):
    def __init__(self): super().__init__(instructions="A")
async def entrypoint(ctx: JobContext):
    await AgentSession(userdata=S(), llm="openai/gpt-4o-mini").start(agent=A(), room=ctx.room)
if __name__ == "__main__":
    cli.run_app(WorkerOptions(entrypoint_fnc=entrypoint))
"""
    for src in (src_auth, src_enum):
        r = run_agent(
            src, engine="portable", turns=[{"input": "hi", "model_frames": ["ok"]}] * 2
        )
        assert [status for status, _ in r] == [200, 200]


def test_channel_sender():
    r_tf = run_agent(
        REPO / "worker.py",
        engine="portable",
        turns=[
            {
                "_route": "/v1/sms",
                "_content_type": "application/x-www-form-urlencoded",
                "_raw_body": "From=%2B15551111&To=%2B15552222&MessageSid=m1&Body=add+1&transfer=false",
            }
        ],
    )
    assert r_tf[0][0] == 200

    r_nf = run_agent(
        REPO / "worker.py",
        engine="portable",
        turns=[
            {
                "_route": "/v1/sms",
                "_content_type": "application/x-www-form-urlencoded",
                "_raw_body": "To=%2B15552222&MessageSid=m1&Body=add+1",
            }
        ],
    )
    assert r_nf[0][0] == 422


def test_shutdown_and_events():
    src = """
from livekit.agents import Agent, AgentSession, JobContext, WorkerOptions, cli, function_tool
class A(Agent):
    def __init__(self): super().__init__(instructions="A")
    @function_tool
    async def abort_now(self, x: int) -> str:
        self.session.say("QUEUED_SPEECH")
        self.session.shutdown(drain=False)
        return str(x)
async def entrypoint(ctx: JobContext):
    await AgentSession(llm="openai/gpt-4o-mini").start(agent=A(), room=ctx.room)
if __name__ == "__main__":
    cli.run_app(WorkerOptions(entrypoint_fnc=entrypoint))
"""
    p = run_agent(
        src,
        engine="portable",
        turns=[
            {
                "input": "1",
                "model_frames": [{"name": "abort_now", "args": {"x": 1}}, "End"],
            }
        ],
    )
    s = run_agent(
        src,
        engine="sdk",
        turns=[
            {
                "input": "1",
                "model_frames": [{"name": "abort_now", "args": {"x": 1}}, "End"],
            }
        ],
    )
    assert "QUEUED_SPEECH" not in p[0][1]["messages"]
    assert "QUEUED_SPEECH" not in s[0][1]["messages"]

    p_tool = next(e for e in p[0][1]["events"] if e["type"] == "tool")
    s_tool = next(e for e in s[0][1]["events"] if e["type"] == "tool")
    assert "args" in p_tool and "call_id" in p_tool
    assert s_tool["args"] == {"x": 1} and s_tool["call_id"]

    p_err = run_agent(REPO / "worker.py", engine="portable", turns=[{"input": "fail"}])
    s_err = run_agent(REPO / "worker.py", engine="sdk", turns=[{"input": "fail"}])
    assert p_err[0][1] == {"error": "RuntimeError", "detail": "Deliberate failure"}
    assert s_err[0][1] == p_err[0][1]


def test_transport_errors():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        dead_port = s.getsockname()[1]

    r_dead = run_agent(
        """
from livekit.agents import Agent, AgentSession, JobContext, WorkerOptions, cli
class A(Agent):
    def __init__(self): super().__init__(instructions="A")
async def entrypoint(ctx: JobContext):
    await AgentSession(llm="openai/gpt-4o-mini").start(agent=A(), room=ctx.room)
if __name__ == "__main__":
    cli.run_app(WorkerOptions(entrypoint_fnc=entrypoint))
""",
        engine="portable",
        simulate=False,
        env_extra={
            "LIVETXT_BASE_URL": f"http://127.0.0.1:{dead_port}/v1",
            "LIVETXT_MODEL": "mock",
        },
        turns=[{"input": "hi"}],
    )
    assert r_dead[0][0] == 502

    r_nan = run_agent(
        REPO / "worker.py",
        engine="portable",
        turns=[
            {
                "_raw_body": '{"conversation":"c","id":"1","input":"hi","metadata":{"x":NaN}}'
            }
        ],
    )
    assert r_nan[0][0] == 400

    r_cl = run_agent(
        REPO / "worker.py",
        engine="portable",
        turns=[{"_headers": {"Content-Length": "abc"}, "input": "add 1"}],
    )
    assert r_cl[0][0] == 400
    conflict = run_agent(
        REPO / "worker.py",
        engine="portable",
        turns=[{"input": "stop", "cancel": True, "end": True}],
    )
    assert conflict[0][0] == 422

    orig = os.getcwd()
    try:
        with tempfile.TemporaryDirectory() as td:
            os.chdir(td)
            root = build(
                REPO / "worker.py",
                "lam",
                dev=False,
                simulate=False,
                target="python",
                engine="portable",
            )
            spec = importlib.util.spec_from_file_location("main", root / "main.py")
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            response = mod.handler(
                {
                    "rawPath": "/v1/run",
                    "requestContext": {"http": {"method": "POST"}},
                    "headers": {},
                    "isBase64Encoded": True,
                    "body": base64.b64encode(b"\xff\xfe").decode(),
                },
                None,
            )
            assert response["statusCode"] == 400
            handler = object.__new__(mod.LocalHandler)
            handler.headers = Message()
            handler.headers["Transfer-Encoding"] = "chunked"
            handler.rfile = BytesIO(b"2\r\n{}\r\n0\r\nX-Trace: ok\r\n\r\n")
            assert handler.read_body() == b"{}"
            assert "X-Trace" not in handler.headers
    finally:
        os.chdir(orig)


def test_builder_and_playground():
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        (tmp / "sub").mkdir()
        (tmp / "sub/a.md").write_text("sub")
        (tmp / "b.md").write_text("direct")
        entry = tmp / "w.py"
        entry.write_text(
            "from pathlib import Path\n"
            'A = (Path(__file__).parent / "sub/a.md").read_text(encoding="utf-8")\n'
            'B = (Path(__file__).parent / "sub" / "a.md").read_text(encoding="utf-8")\n'
            'C = (Path(__file__).resolve().parent / "b.md").read_text("utf-8")\n'
        )
        proj = Project(entry)
        assert set(proj.assets) == {"sub/a.md", "b.md"}
        assert "read_text" not in proj.sources["__main__"]

        long_file = tmp / ("a" * 58 + ".py")
        long_file.write_text((REPO / "worker.py").read_text())
        res = subprocess.run(
            [
                sys.executable,
                "-m",
                "livetxt.cli",
                "build",
                str(long_file),
                "--target",
                "python",
            ],
            check=False,
            cwd=tmp,
            capture_output=True,
            text=True,
            env=dict(os.environ, PYTHONDONTWRITEBYTECODE="1"),
        )
        assert res.returncode == 0, res.stderr

        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            pg_port = s.getsockname()[1]
        srv = ThreadingHTTPServer(("127.0.0.1", pg_port), playground.Client)
        srv.database = tmp / "pg.sqlite"
        srv.endpoint = "http://127.0.0.1:1"
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            conn = http.client.HTTPConnection("127.0.0.1", pg_port, timeout=5)
            conn.request(
                "POST",
                "/turn",
                body=b"{}",
                headers={
                    "Content-Type": "application/json; charset=utf-8",
                    "X-LiveTxt": "playground",
                },
            )
            assert conn.getresponse().status == 400
        finally:
            srv.shutdown()
            srv.server_close()


def test_handoff_forces_text_and_accepts_typed_payload():
    source = """
from dataclasses import dataclass
from livekit.agents import Agent, AgentSession, AgentServer, cli, function_tool

@dataclass
class Order:
    quantity: int

class Sales(Agent):
    @function_tool
    async def order(self, data: Order):
        return data, Agent(instructions="Finish")

server = AgentServer()
@server.rtc_session()
async def job(ctx):
    await AgentSession().start(agent=Sales(instructions="Sales"))
cli.run_app(server)
"""

    def provider(request, index):
        if index == 0:
            msg = {
                "tool_calls": [
                    {
                        "id": "x",
                        "type": "function",
                        "function": {
                            "name": "order",
                            "arguments": json.dumps({"data": {"quantity": 3}}),
                        },
                    }
                ]
            }
        else:
            msg = {"content": "Order accepted"}
        return {"choices": [{"message": msg}]}

    with MockOpenAI(provider) as mock:
        turns = run_agent(
            source,
            simulate=False,
            turns=[{"input": "buy"}],
            env_extra={
                "LIVETXT_MODEL": "local",
                "LIVETXT_BASE_URL": f"http://127.0.0.1:{mock.port}/v1",
            },
        )
        assert turns[0][0] == 200, turns
        body = turns[0][1]
        assert body["messages"] == ["Order accepted"]
        assert body["state"]["agent"] == "Agent"
        assert len(mock.received) == 2
        assert mock.received[1][2]["tool_choice"] == "none"
        # Typed arguments are valid. LiveKit 1.8.11 rejects a raw dataclass return.
        assert (
            mock.received[1][2]["messages"][-1]["content"]
            == "the tool returned an invalid output"
        )
        assert any(e.get("is_error") for e in body["events"])


def test_portable_tool_type_and_sentinel_exports():
    source = """
from livekit.agents import Agent,AgentServer,AgentSession,ChatMessage,NOT_GIVEN,NotGivenOr,cli,llm
from livekit.agents.voice import RunContext
from livekit.agents.llm.tool_context import function_tool

@function_tool
async def normal(ctx: RunContext):
    return "ok"

@function_tool(raw_schema={"name":"raw","parameters":{"type":"object"}})
async def raw(raw_arguments:dict):
    return "ok"

assert isinstance(normal,llm.FunctionTool) and not isinstance(normal,llm.RawFunctionTool)
assert isinstance(raw,llm.RawFunctionTool)
assert not NOT_GIVEN
value: NotGivenOr[str]=NOT_GIVEN
assert ChatMessage(role="user",content=["Hi"]).text_content=="Hi"
server=AgentServer()
@server.rtc_session()
async def job(ctx):
    await AgentSession().start(agent=Agent(instructions="Hi",tools=[normal,raw]))
cli.run_app(server)
"""
    r = run_agent(source, turns=[{"input": "hi", "model_frames": ["yes"]}])
    assert r[0][0] == 200, r


def test_alias_preflight(tmp_path):
    entry = tmp_path / "app.py"
    entry.write_text("""
import datetime as dt
from os import remove as delete
from time import time as now
from random import choice as pick, shuffle as mix
def f():
    mix([0,1])
    dt.datetime.now()
    delete("ignored")
    pick([0,1])
    now()
""")
    project = Project(entry, "python", "sdk")
    assert any("datetime.datetime.now" in w for w in project.warnings)
    assert any("time.time" in w for w in project.warnings)
    assert any(
        "time.time" in w for w in Project(entry, "python", "portable").replay_risks
    )
    assert not any("random.choice" in risk for risk in project.replay_risks)
    for name in ("os.remove", "random.shuffle"):
        assert any(name in risk for risk in project.replay_risks)


def test_sdk_clock_and_uuid_replay():
    source = """
from livekit.agents import Agent, AgentSession, AgentServer, cli, function_tool
from datetime import datetime, timezone
from uuid import uuid4
from time import time as now
import time
server = AgentServer()
from random import choice as pick
options = [{"code": "A"}, {"code": "B"}]
selected = pick(options)
assert any(selected is item for item in options)
initial_tick = time.monotonic()
stamp = (str(initial_tick), str(now()), str(uuid4()), datetime.utcnow().isoformat(), datetime.now(timezone.utc).isoformat())
@function_tool
async def identity() -> str:
    assert time.monotonic() >= initial_tick
    return selected["code"] + "|".join(stamp)
@server.rtc_session()
async def start(ctx):
    await AgentSession(llm="openai/gpt-4o-mini").start(
        agent=Agent(instructions="Test", tools=[identity]))
if __name__ == "__main__":
    cli.run_app(server)
"""
    turns = [
        {"input": text, "model_frames": [{"name": "identity", "args": {}}, "done"]}
        for text in ("first", "again")
    ]
    result = run_agent(source, engine="sdk", turns=turns)
    assert [code for code, _ in result] == [200, 200], result
    first, second = [_tool_outputs(body)[0] for _, body in result]
    assert first == second
    assert first.count("|") == 4


def test_sdk_clock_limit_cannot_be_swallowed_by_tool():
    source = """
import time
from livekit.agents import Agent, AgentSession, AgentServer, cli, function_tool
server = AgentServer()

@function_tool
async def poll() -> str:
    try:
        for _ in range(1025):
            time.time()
    except Exception:
        pass
    return "completed"

@server.rtc_session()
async def start(ctx):
    await AgentSession(llm="openai/gpt-4o-mini").start(
        agent=Agent(instructions="Test", tools=[poll]))
if __name__ == "__main__":
    cli.run_app(server)
"""
    turn = {"input": "go", "model_frames": [{"name": "poll", "args": {}}, "ok"]}
    [(status, body)] = run_agent(source, engine="sdk", turns=[turn])
    assert status == 413 and "state" not in body, body
