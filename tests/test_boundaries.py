"""Conversation boundaries and cross-engine SDK conformance."""

from __future__ import annotations

import asyncio
import json
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agent_harness import CLEAN_REPO
from agent_harness import MockOpenAI as LoopbackLLMServer
from agent_harness import run_agent as run_cpython_agent
from livekit.agents import Agent as RealAgent
from livekit.agents import AgentSession as RealSession
from livekit.agents import function_tool as real_function_tool
from livekit.plugins import openai as lk_openai

from livetxt.cli import build
from livetxt.project import Project
from livetxt.testing import Request, local, serve


@contextmanager
def run_workerd_agent(src, simulate):
    import os

    orig = os.getcwd()
    try:
        with tempfile.TemporaryDirectory() as td:
            os.chdir(td)
            entry = Path(td) / "agent.py"
            entry.write_text(src)
            root = build(
                entry,
                "boundary",
                dev=True,
                simulate=simulate,
                target="workers",
                engine="portable",
            )
            with serve(
                [
                    str(CLEAN_REPO / "node_modules/.bin/wrangler"),
                    "dev",
                    "--local",
                    "--ip",
                    "127.0.0.1",
                    "--show-interactive-dev-session=false",
                ],
                root,
            ) as url:
                yield url
    finally:
        os.chdir(orig)


def http_post(url, data):
    with local.open(
        Request(
            url,
            data=json.dumps(data).encode(),
            headers={"Content-Type": "application/json"},
        ),
        timeout=30,
    ) as response:
        return response.status, response.headers, response.read()


def text_reply(text: str, idx: int = 0) -> tuple[int, dict[str, Any]]:
    return 200, {
        "id": f"cmpl-{idx}",
        "object": "chat.completion",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": text},
                "finish_reason": "stop",
            }
        ],
    }


def tool_reply(
    name: str,
    args: dict[str, Any],
    *,
    call_id: str | None = None,
    content: str | None = None,
    idx: int = 0,
) -> tuple[int, dict[str, Any]]:
    return 200, {
        "id": f"cmpl-{idx}",
        "object": "chat.completion",
        "choices": [
            {
                "index": 0,
                "message": {
                    "role": "assistant",
                    "content": content,
                    "tool_calls": [
                        {
                            "id": call_id or f"call_{idx}",
                            "type": "function",
                            "function": {"name": name, "arguments": json.dumps(args)},
                        }
                    ],
                },
                "finish_reason": "tool_calls",
            }
        ],
    }


def test_moderation_speech():
    src = """
from livekit.agents import Agent, AgentSession, JobContext, StopResponse, WorkerOptions, cli

class ModAgent(Agent):
    def __init__(self):
        super().__init__(instructions="Moderated agent")

    async def on_user_turn_completed(self, turn_ctx, new_message):
        if "forbidden" in new_message.text_content:
            self.session.say("Blocked by policy")
            raise StopResponse()

async def entrypoint(ctx: JobContext):
    session = AgentSession(llm="openai/gpt-4o-mini")
    await session.start(agent=ModAgent(), room=ctx.room)

if __name__ == "__main__":
    cli.run_app(WorkerOptions(entrypoint_fnc=entrypoint))
"""
    turns = [
        {"input": "forbidden topic", "model_frames": ["MUST_NOT_CALL"]},
        {"input": "hello", "model_frames": ["Hi there"]},
    ]
    p = run_cpython_agent(src, engine="portable", simulate=True, turns=turns)
    s = run_cpython_agent(src, engine="sdk", simulate=True, turns=turns)

    assert p[0][1]["messages"] == ["Blocked by policy"]
    assert p[1][1]["messages"] == ["Hi there"]
    assert s[0][1]["messages"] == ["Blocked by policy"]
    assert s[1][1]["messages"] == ["Hi there"]


def test_welcome_handle():
    src = """
from livekit.agents import Agent, AgentSession, JobContext, WorkerOptions, cli

class A(Agent):
    def __init__(self):
        super().__init__(instructions="A")

async def entrypoint(ctx: JobContext):
    session = AgentSession(llm="openai/gpt-4o-mini")
    await session.start(agent=A(), room=ctx.room)
    session.generate_reply(instructions="Greet the user")

if __name__ == "__main__":
    cli.run_app(WorkerOptions(entrypoint_fnc=entrypoint))
"""
    turns = [
        {"input": "", "model_frames": ["Welcome!"]},
        {"input": "hi", "model_frames": ["Hello again!"]},
    ]
    p = run_cpython_agent(src, engine="portable", simulate=True, turns=turns)
    s = run_cpython_agent(src, engine="sdk", simulate=True, turns=turns)

    assert p[0][1]["messages"] == ["Welcome!"]
    assert p[1][1]["messages"] == ["Hello again!"]
    assert s[0][1]["messages"] == ["Welcome!"]
    assert s[1][1]["messages"] == ["Hello again!"]


def test_retrieval_scope():
    src = """
from livekit.agents import Agent, AgentSession, JobContext, WorkerOptions, cli

class RagAgent(Agent):
    def __init__(self):
        super().__init__(instructions="Support assistant.")

    async def on_user_turn_completed(self, turn_ctx, new_message):
        if "order" in new_message.text_content.lower():
            turn_ctx.add_message(
                role="assistant",
                content="EPHEMERAL_RAG_TURN1: order #999 status=shipped",
            )

async def entrypoint(ctx: JobContext):
    await AgentSession(llm="openai/gpt-4o-mini").start(agent=RagAgent(), room=ctx.room)

if __name__ == "__main__":
    cli.run_app(WorkerOptions(entrypoint_fnc=entrypoint))
"""
    for engine in ("portable", "sdk"):
        with LoopbackLLMServer(lambda b, i: text_reply(f"reply-{i}", i)) as mock:
            env = {
                "LIVETXT_BASE_URL": f"http://127.0.0.1:{mock.port}/v1",
                "LIVETXT_MODEL": "mock",
            }
            res = run_cpython_agent(
                src,
                engine=engine,
                simulate=False,
                env_extra=env,
                turns=[
                    {"input": "Check my order"},
                    {"input": "What is the weather?"},
                ],
            )
            assert [s for s, _ in res] == [200, 200]
            assert any(
                "EPHEMERAL_RAG_TURN1" in str(m) for m in mock.received[0][2]["messages"]
            )
            assert not any(
                "EPHEMERAL_RAG_TURN1" in str(m) for m in mock.received[1][2]["messages"]
            )


@dataclass
class _OracleTicketRequest:
    title: str
    meta: _OracleTicketMeta


@dataclass
class _OracleTicketMeta:
    priority: int


class _OracleDesk(RealAgent):
    def __init__(self):
        super().__init__(instructions="Desk")

    @real_function_tool
    async def create_ticket(self, req: _OracleTicketRequest) -> str:
        return f"{req.title}:{req.meta.priority}"


def test_deferred_dataclasses():
    async def run_oracle():
        with LoopbackLLMServer(
            lambda b, i: (
                tool_reply(
                    "create_ticket",
                    {"req": {"title": "Bug", "meta": {"priority": 1}}},
                    idx=i,
                )
                if i == 0
                else text_reply("Created", idx=i)
            )
        ) as mock:
            model = lk_openai.LLM(
                model="mock", base_url=f"http://127.0.0.1:{mock.port}/v1", api_key="k"
            )
            async with RealSession(llm=model) as session:
                await session.start(_OracleDesk())
                r = await session.run(user_input="create bug ticket")
                outs = [
                    ev.item.output
                    for ev in r.events
                    if ev.type == "function_call_output"
                ]
                assert outs == ["Bug:1"]

    asyncio.run(run_oracle())

    main_src = """
from __future__ import annotations
from livekit.agents import Agent, AgentSession, JobContext, WorkerOptions, cli, function_tool
from schemas import TicketRequest

class Desk(Agent):
    def __init__(self):
        super().__init__(instructions="Desk")

    @function_tool
    async def create_ticket(self, req: TicketRequest) -> str:
        \"\"\"Create ticket.\"\"\"
        return f"{req.title}:{req.meta.priority}"

async def entrypoint(ctx: JobContext):
    await AgentSession(llm="openai/gpt-4o-mini").start(agent=Desk(), room=ctx.room)

if __name__ == "__main__":
    cli.run_app(WorkerOptions(entrypoint_fnc=entrypoint))
"""
    extra = {
        "schemas.py": """
from __future__ import annotations
from dataclasses import dataclass

@dataclass
class TicketRequest:
    title: str
    meta: TicketMeta

@dataclass
class TicketMeta:
    priority: int
"""
    }
    # Both inline and imported classes must resolve names in this request.
    inline = main_src.replace(
        "from schemas import TicketRequest",
        extra["schemas.py"].replace("from __future__ import annotations", ""),
    )
    for engine in ("portable", "sdk"):
        run = run_cpython_agent(
            inline,
            engine=engine,
            turns=[
                {
                    "input": "create",
                    "model_frames": [
                        {
                            "name": "create_ticket",
                            "args": {"req": {"title": "Bug", "meta": {"priority": 1}}},
                        },
                        "Created",
                    ],
                }
            ],
        )
        assert run[0][0] == 200 and any(
            e.get("output") == "Bug:1" for e in run[0][1]["events"]
        ), run
    for engine in ("portable", "sdk"):
        with LoopbackLLMServer(
            lambda b, i: (
                tool_reply(
                    "create_ticket",
                    {"req": {"title": "Bug", "meta": {"priority": 1}}},
                    idx=i,
                )
                if i == 0
                else text_reply("Created", idx=i)
            )
        ) as mock:
            env = {
                "LIVETXT_BASE_URL": f"http://127.0.0.1:{mock.port}/v1",
                "LIVETXT_MODEL": "mock",
            }
            res = run_cpython_agent(
                main_src,
                engine=engine,
                simulate=False,
                extra_files=extra,
                env_extra=env,
                turns=[{"input": "create bug ticket"}],
            )
            assert res[0][0] == 200, res
            assert any(e.get("output") == "Bug:1" for e in res[0][1]["events"])


def test_nested_dialogue():
    src = """
from livekit.agents import Agent, AgentSession, AgentTask, JobContext, WorkerOptions, cli, function_tool

class AskName(AgentTask[str]):
    def __init__(self):
        super().__init__(instructions="Ask user's name")
    async def on_enter(self):
        await self.session.say("What is your name?")
    @function_tool
    async def set_name(self, name: str):
        self.complete(name)

class Greeter(Agent):
    def __init__(self):
        super().__init__(instructions="Greeter")
    @function_tool
    async def onboard(self) -> str:
        return await AskName()

async def entrypoint(ctx: JobContext):
    await AgentSession(llm="openai/gpt-4o-mini").start(agent=Greeter(), room=ctx.room)

if __name__ == "__main__":
    cli.run_app(WorkerOptions(entrypoint_fnc=entrypoint))
"""
    results = {}
    for engine in ("portable", "sdk"):

        def responder(body, idx):
            if idx == 0:
                return tool_reply("onboard", {}, idx=idx)
            if idx == 1:
                return tool_reply("set_name", {"name": "Ada"}, idx=idx)
            return text_reply("Welcome Ada!", idx=idx)

        with LoopbackLLMServer(responder) as mock:
            env = {
                "LIVETXT_BASE_URL": f"http://127.0.0.1:{mock.port}/v1",
                "LIVETXT_MODEL": "mock",
            }
            res = run_cpython_agent(
                src,
                engine=engine,
                simulate=False,
                env_extra=env,
                turns=[
                    {"input": "onboard me"},
                    {"input": "Ada (note: VIP_CODE_777)"},
                ],
            )
            assert [s for s, _ in res] == [200, 200]
            results[engine] = any(
                "VIP_CODE_777" in str(m) for m in mock.received[-1][2]["messages"]
            )
    assert results["sdk"] is True
    assert results["portable"] is True


def test_tool_failures():
    src = """
from enum import Enum
from livekit.agents import Agent, AgentSession, JobContext, WorkerOptions, cli, function_tool

class Status(Enum):
    OPEN = "open"

class CalcAgent(Agent):
    def __init__(self):
        super().__init__(instructions="Calc")

    @function_tool
    async def divide(self, a: int, b: int) -> str:
        return str(a // b)

    @function_tool
    async def status(self) -> Status:
        return Status.OPEN

async def entrypoint(ctx: JobContext):
    await AgentSession(llm="openai/gpt-4o-mini").start(agent=CalcAgent(), room=ctx.room)

if __name__ == "__main__":
    cli.run_app(WorkerOptions(entrypoint_fnc=entrypoint))
"""
    p_div = run_cpython_agent(
        src,
        engine="portable",
        simulate=True,
        turns=[
            {
                "input": "10/0",
                "model_frames": [{"name": "divide", "args": {"a": 10, "b": 0}}, "err"],
            }
        ],
    )
    s_div = run_cpython_agent(
        src,
        engine="sdk",
        simulate=True,
        turns=[
            {
                "input": "10/0",
                "model_frames": [{"name": "divide", "args": {"a": 10, "b": 0}}, "err"],
            }
        ],
    )
    assert s_div[0][0] == 200 and s_div[0][1]["messages"] == ["err"]
    assert p_div[0][1]["messages"] == ["err"]

    p_enum = run_cpython_agent(
        src,
        engine="portable",
        simulate=True,
        turns=[{"input": "st", "model_frames": [{"name": "status", "args": {}}, "ok"]}],
    )
    s_enum = run_cpython_agent(
        src,
        engine="sdk",
        simulate=True,
        turns=[{"input": "st", "model_frames": [{"name": "status", "args": {}}, "ok"]}],
    )
    assert s_enum[0][0] == 200
    assert p_enum[0][0] == 200
    for result in (p_div, s_div, p_enum):
        assert any(e.get("is_error") for e in result[0][1]["events"]), result


def test_upstream_failure():
    src = """
from livekit.agents import Agent, AgentSession, JobContext, WorkerOptions, cli

class A(Agent):
    def __init__(self):
        super().__init__(instructions="A")

async def entrypoint(ctx: JobContext):
    await AgentSession(llm="openai/gpt-4o-mini").start(agent=A(), room=ctx.room)

if __name__ == "__main__":
    cli.run_app(WorkerOptions(entrypoint_fnc=entrypoint))
"""
    with LoopbackLLMServer(lambda b, i: (500, "upstream failure")) as mock:
        env = {
            "LIVETXT_BASE_URL": f"http://127.0.0.1:{mock.port}/v1",
            "LIVETXT_MODEL": "mock",
        }
        p = run_cpython_agent(
            src,
            engine="portable",
            simulate=False,
            env_extra=env,
            turns=[{"input": "hi"}],
        )
        s = run_cpython_agent(
            src, engine="sdk", simulate=False, env_extra=env, turns=[{"input": "hi"}]
        )
        assert p[0][0] == 502
        assert s[0][0] == 502, s


def test_snapshot_keys():
    src_auth = """
from dataclasses import dataclass
from livekit.agents import Agent, AgentSession, JobContext, WorkerOptions, cli

@dataclass
class Claim:
    authorization_status: str = "approved"

class A(Agent):
    def __init__(self):
        super().__init__(instructions="A")

async def entrypoint(ctx: JobContext):
    await AgentSession(userdata=Claim(), llm="openai/gpt-4o-mini").start(agent=A(), room=ctx.room)

if __name__ == "__main__":
    cli.run_app(WorkerOptions(entrypoint_fnc=entrypoint))
"""
    with run_workerd_agent(src_auth, simulate=True) as url:
        st, _, body = http_post(
            url + "/v1/run",
            {
                "conversation": "w-auth",
                "id": "1",
                "input": "hi",
                "model_frames": ["ok"],
            },
        )
        assert st == 200, body
        assert json.loads(body)["messages"] == ["ok"]

    src_tuple = """
from dataclasses import dataclass, field
from livekit.agents import Agent, AgentSession, JobContext, WorkerOptions, cli

@dataclass
class Grid:
    cells: dict = field(default_factory=lambda: {(0, 1): "wall"})

class A(Agent):
    def __init__(self):
        super().__init__(instructions="A")

async def entrypoint(ctx: JobContext):
    await AgentSession(userdata=Grid(), llm="openai/gpt-4o-mini").start(agent=A(), room=ctx.room)

if __name__ == "__main__":
    cli.run_app(WorkerOptions(entrypoint_fnc=entrypoint))
"""
    p = run_cpython_agent(
        src_tuple,
        engine="portable",
        simulate=True,
        turns=[{"input": "hi", "model_frames": ["ok"]}],
    )
    assert p[0][0] == 200, p
    assert p[0][1]["state"]["mode"] == "snapshot"
    resume = run_cpython_agent(
        src_tuple,
        turns=[
            {
                "input": "next",
                "state": p[0][1]["state"],
                "id": "next",
                "model_frames": ["done"],
            }
        ],
    )
    assert resume[0][0] == 200, resume
    blocked = run_cpython_agent(
        src_tuple.replace('(0, 1): "wall"', '"authorization": "private"'),
        turns=[{"input": "hi", "model_frames": ["ok"]}],
    )
    assert blocked[0][0] == 422 and "Unsafe state" in blocked[0][1]["error"]


def test_end_call_options():
    src = """
from livekit.agents import Agent, AgentSession, JobContext, WorkerOptions, beta, cli

class CallAgent(Agent):
    def __init__(self):
        super().__init__(
            instructions="Call agent",
            tools=[beta.EndCallTool(extra_description="End call", delete_room=True)],
        )

async def entrypoint(ctx: JobContext):
    await AgentSession(llm="openai/gpt-4o-mini").start(agent=CallAgent(), room=ctx.room)

if __name__ == "__main__":
    cli.run_app(WorkerOptions(entrypoint_fnc=entrypoint))
"""
    s = run_cpython_agent(
        src,
        engine="sdk",
        simulate=True,
        turns=[{"input": "hi", "model_frames": ["Hello"]}],
    )
    assert s[0][0] == 200 and s[0][1]["messages"] == ["Hello"]
    live = run_cpython_agent(
        src,
        turns=[
            {"input": "hi", "model_frames": ["hello"]},
            {"input": "bye", "model_frames": [{"name": "end_call", "args": {}}]},
        ],
    )
    assert live[1][0] == 409 and "unavailable" in live[1][1]["error"], live

    with run_workerd_agent(src, simulate=True) as url:
        st, _, body = http_post(
            url + "/v1/run",
            {
                "conversation": "w-endcall",
                "id": "1",
                "input": "hi",
                "model_frames": ["Hello"],
            },
        )
        assert st == 200, body
        assert json.loads(body)["messages"] == ["Hello"]


def test_sdk_provider_selection():
    with LoopbackLLMServer(lambda b, i: text_reply("ok", i)) as mock:
        src_ng = f"""
from livekit.agents import Agent, AgentSession, JobContext, NOT_GIVEN, NotGivenOr, WorkerOptions, cli, llm as lk_llm
from livekit.plugins import openai

class Base(Agent):
    def __init__(self, instructions: str, llm: NotGivenOr[lk_llm.LLM] = NOT_GIVEN):
        super().__init__(instructions=instructions, llm=llm)

async def entrypoint(ctx: JobContext):
    session = AgentSession(llm=openai.LLM(model="mock", base_url="http://127.0.0.1:{mock.port}/v1", api_key="k"))
    await session.start(agent=Base("Help"), room=ctx.room)

if __name__ == "__main__":
    cli.run_app(WorkerOptions(entrypoint_fnc=entrypoint))
"""
        res = run_cpython_agent(
            src_ng, engine="sdk", simulate=False, turns=[{"input": "hi"}]
        )
        assert res[0][0] == 200, res

    src_ollama = """
from livekit.agents import Agent, AgentSession, JobContext, WorkerOptions, cli
from livekit.plugins import openai

class A(Agent):
    def __init__(self):
        super().__init__(instructions="A")

async def entrypoint(ctx: JobContext):
    await AgentSession(llm=openai.LLM.with_ollama(model="llama3")).start(agent=A(), room=ctx.room)

if __name__ == "__main__":
    cli.run_app(WorkerOptions(entrypoint_fnc=entrypoint))
"""
    res_ol = run_cpython_agent(
        src_ollama,
        engine="sdk",
        simulate=True,
        turns=[{"input": "hi", "model_frames": ["ok"]}],
    )
    assert res_ol[0][1]["messages"] == ["ok"]


def test_hard_shutdown():
    src = """
from livekit.agents import Agent, AgentSession, JobContext, WorkerOptions, cli, function_tool

class ByeAgent(Agent):
    def __init__(self):
        super().__init__(instructions="Bye")

    @function_tool
    async def hard_close(self) -> str:
        self.session.shutdown(drain=False)
        return "closed_now"

async def entrypoint(ctx: JobContext):
    await AgentSession(llm="openai/gpt-4o-mini").start(agent=ByeAgent(), room=ctx.room)

if __name__ == "__main__":
    cli.run_app(WorkerOptions(entrypoint_fnc=entrypoint))
"""
    for engine in ("portable", "sdk"):
        res = run_cpython_agent(
            src,
            engine=engine,
            simulate=True,
            turns=[
                {
                    "input": "bye",
                    "model_frames": [
                        {"name": "hard_close", "args": {}},
                        "SHOULD_NOT_BE_GENERATED",
                    ],
                }
            ],
        )
        assert res[0][0] == 200
        assert not res[0][1]["messages"], res


def test_portable_generation():
    src_chat = """
from livekit.agents import Agent, AgentSession, JobContext, WorkerOptions, cli

class Direct(Agent):
    def __init__(self):
        super().__init__(instructions="Direct")

    async def llm_node(self, chat_ctx, tools, model_settings):
        async with self.session.llm.chat(chat_ctx=chat_ctx, tools=tools) as stream:
            async for chunk in stream:
                yield chunk

async def entrypoint(ctx: JobContext):
    await AgentSession(llm="openai/gpt-4o-mini").start(agent=Direct(), room=ctx.room)

if __name__ == "__main__":
    cli.run_app(WorkerOptions(entrypoint_fnc=entrypoint))
"""
    p_chat = run_cpython_agent(
        src_chat,
        engine="portable",
        simulate=True,
        turns=[{"input": "hi", "model_frames": ["ok"]}],
    )
    s_chat = run_cpython_agent(
        src_chat,
        engine="sdk",
        simulate=True,
        turns=[{"input": "hi", "model_frames": ["ok"]}],
    )
    assert s_chat[0][0] == 200 and s_chat[0][1]["messages"] == ["ok"]
    assert p_chat[0][1]["messages"] == ["ok"]

    src_exit = """
from livekit.agents import Agent, AgentSession, JobContext, WorkerOptions, cli, function_tool

class AgentB(Agent):
    def __init__(self):
        super().__init__(instructions="B")

class AgentA(Agent):
    def __init__(self):
        super().__init__(instructions="A")
    async def on_exit(self):
        self.session.say("A_EXIT_LEAK")
    @function_tool
    async def to_b(self) -> AgentB:
        return AgentB()

async def entrypoint(ctx: JobContext):
    await AgentSession(llm="openai/gpt-4o-mini").start(agent=AgentA(), room=ctx.room)

if __name__ == "__main__":
    cli.run_app(WorkerOptions(entrypoint_fnc=entrypoint))
"""
    with LoopbackLLMServer(
        lambda b, i: (
            tool_reply("to_b", {}, idx=i) if i == 0 else text_reply("B reply", idx=i)
        )
    ) as mock:
        env = {
            "LIVETXT_BASE_URL": f"http://127.0.0.1:{mock.port}/v1",
            "LIVETXT_MODEL": "mock",
        }
        run_cpython_agent(
            src_exit,
            engine="portable",
            simulate=False,
            env_extra=env,
            turns=[{"input": "go"}, {"input": "hi B"}],
        )
        assert not any(
            "A_EXIT_LEAK" in str(m) for m in mock.received[-1][2]["messages"]
        )

    src_empty = """
from livekit.agents import Agent, AgentSession, JobContext, WorkerOptions, cli

class EmptyGen(Agent):
    def __init__(self):
        super().__init__(instructions="Test")
    async def llm_node(self, chat_ctx, tools, model_settings):
        if False:
            yield "never"

async def entrypoint(ctx: JobContext):
    await AgentSession(llm="openai/gpt-4o-mini").start(agent=EmptyGen(), room=ctx.room)

if __name__ == "__main__":
    cli.run_app(WorkerOptions(entrypoint_fnc=entrypoint))
"""
    p_e = run_cpython_agent(
        src_empty, engine="portable", simulate=True, turns=[{"input": "hi"}]
    )
    s_e = run_cpython_agent(
        src_empty, engine="sdk", simulate=True, turns=[{"input": "hi"}]
    )
    assert s_e[0][1]["messages"] == []
    assert p_e[0][1]["messages"] == []


def test_retry_and_aliases():
    src = """
from livekit.agents import Agent, AgentSession, JobContext, WorkerOptions, cli

class A(Agent):
    def __init__(self):
        super().__init__(instructions="A")

async def entrypoint(ctx: JobContext):
    await AgentSession(llm="openai/gpt-4o-mini").start(agent=A(), room=ctx.room)

if __name__ == "__main__":
    cli.run_app(WorkerOptions(entrypoint_fnc=entrypoint))
"""
    res = run_cpython_agent(
        src,
        engine="portable",
        simulate=True,
        turns=[
            {
                "id": "t1",
                "input": "hi",
                "metadata": {"store": "X"},
                "model_frames": ["R1"],
            },
            {"id": "t2", "input": "next", "model_frames": ["R2"]},
            {
                "id": "t2",
                "input": "next",
                "metadata": {"store": "X"},
                "model_frames": ["R2"],
            },
        ],
    )
    assert res[0][0] == 200 and res[1][0] == 200
    assert res[2][0] == 200 and res[2][1]["duplicate"]

    with tempfile.TemporaryDirectory() as td:
        f = Path(td) / "aliased.py"
        for statement in (
            "from livekit.agents.beta.workflows import WarmTransferTask as WTT\nWTT()",
            "from livekit.agents import beta as b\nb.workflows.WarmTransferTask()",
        ):
            f.write_text(statement)
            proj = Project(f, "python", "sdk")
            assert any("WarmTransferTask" in e and "409" in e for e in proj.warnings)


def test_static_tool_snapshot_on_workerd():
    src = """
from __future__ import annotations
from dataclasses import dataclass
from livekit.agents import Agent, AgentSession, WorkerOptions, function_tool, cli

@dataclass
class Ticket:
    info: Metadata

@dataclass
class Metadata:
    tag: str

class Help(Agent):
    @staticmethod
    @function_tool
    async def label(ticket: Ticket)->str:
        return ticket.info.tag.upper()

async def entrypoint(ctx):
    await AgentSession(llm="openai/gpt-4o-mini").start(agent=Help(instructions="Help"))
if __name__ == "__main__":
    cli.run_app(WorkerOptions(entrypoint_fnc=entrypoint))
"""
    with run_workerd_agent(src, True) as url:
        state = None
        for index, tag in enumerate(("high", "low")):
            status, _, body = http_post(
                url + "/v1/run",
                {
                    "conversation": "tickets",
                    "id": str(index),
                    "state": state,
                    "input": "set",
                    "model_frames": [
                        {"name": "label", "args": {"ticket": {"info": {"tag": tag}}}},
                        "done",
                    ],
                },
            )
            result = json.loads(body)
            assert status == 200 and any(
                e.get("output") == tag.upper() for e in result["events"]
            ), result
            state = result["state"]
            assert state["mode"] == "snapshot"
