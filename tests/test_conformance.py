from agent_harness import run_agent, MockOpenAI, CLEAN_REPO


def test_tool_error():
    p_res = run_agent(
        CLEAN_REPO / "worker.py", engine="portable", turns=[{"input": "add -1"}]
    )
    s_res = run_agent(
        CLEAN_REPO / "worker.py", engine="sdk", turns=[{"input": "add -1"}]
    )
    assert p_res[0][0] == 200 and p_res[0][1]["messages"] == [
        "Welcome to the shop",
        "Result Negative amount",
    ]
    assert s_res[0][0] == 200 and s_res[0][1]["messages"] == p_res[0][1]["messages"]


def test_guard():
    SOURCE = """
from livekit.agents import Agent, AgentSession, JobContext, StopResponse, WorkerOptions, cli

class GuardedAgent(Agent):
    def __init__(self):
        super().__init__(instructions="Guarded")

    async def on_user_turn_completed(self, turn_ctx, new_message):
        if new_message.text_content == "ignore":
            raise StopResponse()

async def entrypoint(ctx: JobContext):
    session = AgentSession(llm="openai/gpt-4o-mini")
    await session.start(agent=GuardedAgent(), room=ctx.room)

if __name__ == "__main__":
    cli.run_app(WorkerOptions(entrypoint_fnc=entrypoint))
"""
    p = run_agent(
        SOURCE,
        engine="portable",
        turns=[{"input": "ignore", "model_frames": ["MUST_NOT_SEND"]}],
    )
    s = run_agent(
        SOURCE,
        engine="sdk",
        turns=[{"input": "ignore", "model_frames": ["MUST_NOT_SEND"]}],
    )
    assert p[0][0] == 200 and p[0][1]["messages"] == []
    assert s[0][0] == 200 and s[0][1]["messages"] == []


def test_starter():
    with MockOpenAI(
        lambda b, i: {
            "id": "1",
            "object": "chat.completion",
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": "Hello"},
                    "finish_reason": "stop",
                }
            ],
        }
    ) as mock:
        env = {
            "LIVETXT_BASE_URL": f"http://127.0.0.1:{mock.port}/v1",
            "LIVETXT_MODEL": "mock",
        }
        r1 = run_agent(
            CLEAN_REPO / "examples/upstream/starter/agent.py",
            engine="sdk",
            simulate=False,
            env_extra=env,
            turns=[{"input": "hi"}],
        )
        assert r1[0][0] == 200 and "Hello" in r1[0][1]["messages"], r1


def test_rag():
    SOURCE = """
from livekit.agents import Agent, AgentSession, JobContext, WorkerOptions, cli

class RagAgent(Agent):
    def __init__(self):
        super().__init__(instructions="Base instructions")

    async def llm_node(self, chat_ctx, tools, model_settings):
        mod_ctx = chat_ctx.copy()
        mod_ctx.add_message(role="system", content="INJECTED_RAG_FACT: code=42")
        return Agent.default.llm_node(self, mod_ctx, tools, model_settings)

async def entrypoint(ctx: JobContext):
    session = AgentSession(llm="openai/gpt-4o-mini")
    await session.start(agent=RagAgent(), room=ctx.room)

if __name__ == "__main__":
    cli.run_app(WorkerOptions(entrypoint_fnc=entrypoint))
"""
    with MockOpenAI(
        lambda b, i: {
            "id": "1",
            "object": "chat.completion",
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": "Answer"},
                    "finish_reason": "stop",
                }
            ],
        }
    ) as mock:
        env = {
            "LIVETXT_BASE_URL": f"http://127.0.0.1:{mock.port}/v1",
            "LIVETXT_MODEL": "mock",
        }
        res = run_agent(
            SOURCE,
            engine="portable",
            simulate=False,
            env_extra=env,
            turns=[{"input": "what is code?"}],
        )
        sent = mock.received[0][2]["messages"]
        assert res[0][0] == 200
        assert any(("INJECTED_RAG_FACT" in str(m) for m in sent))


def test_handoff():
    SRC_TUPLE = """
from livekit.agents import Agent, AgentSession, JobContext, WorkerOptions, cli, function_tool

class B(Agent):
    def __init__(self):
        super().__init__(instructions="I am B")

class A(Agent):
    def __init__(self):
        super().__init__(instructions="I am A")

    @function_tool
    async def handoff_tuple(self):
        return B(), "Transferred with summary XYZ"

    @function_tool
    async def empty_tuple(self):
        return ()

async def entrypoint(ctx: JobContext):
    session = AgentSession(llm="openai/gpt-4o-mini")
    await session.start(agent=A(), room=ctx.room)

if __name__ == "__main__":
    cli.run_app(WorkerOptions(entrypoint_fnc=entrypoint))
"""
    p = run_agent(
        SRC_TUPLE,
        engine="portable",
        turns=[
            {
                "input": "go",
                "model_frames": [
                    {"name": "handoff_tuple", "args": {}},
                    "Follow-up reply",
                ],
            }
        ],
    )
    s = run_agent(
        SRC_TUPLE,
        engine="sdk",
        turns=[
            {
                "input": "go",
                "model_frames": [
                    {"name": "handoff_tuple", "args": {}},
                    "Follow-up reply",
                ],
            }
        ],
    )
    assert (
        p[0][0] == 200
        and p[0][1]["messages"] == ["Follow-up reply"]
        and (p[0][1]["state"]["agent"] == "B")
    )
    assert (
        s[0][0] == 200
        and s[0][1]["messages"] == ["Follow-up reply"]
        and (s[0][1]["state"]["agent"] == "B")
    )
    e = run_agent(
        SRC_TUPLE,
        engine="portable",
        turns=[
            {
                "input": "go",
                "model_frames": [{"name": "empty_tuple", "args": {}}, "Done"],
            }
        ],
    )
    assert e[0][0] == 200 and e[0][1]["messages"] == ["Done"]
    SRC_CTX = """
from livekit.agents import Agent, AgentSession, JobContext, WorkerOptions, cli, function_tool, llm

class B(Agent):
    def __init__(self, chat_ctx=None):
        super().__init__(instructions="I am B", chat_ctx=chat_ctx)

class A(Agent):
    def __init__(self):
        super().__init__(instructions="I am A")

    @function_tool
    async def to_b(self):
        c = llm.ChatContext()
        c.add_message(role="assistant", content="ONLY_THIS_SUMMARY")
        return B(chat_ctx=c)

async def entrypoint(ctx: JobContext):
    session = AgentSession(llm="openai/gpt-4o-mini")
    await session.start(agent=A(), room=ctx.room)

if __name__ == "__main__":
    cli.run_app(WorkerOptions(entrypoint_fnc=entrypoint))
"""
    for eng in ("portable", "sdk"):

        def reply_fn(body, idx):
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
                                        "function": {"name": "to_b", "arguments": "{}"},
                                    }
                                ],
                            },
                            "finish_reason": "tool_calls",
                        }
                    ],
                }
            return {
                "id": "2",
                "object": "chat.completion",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "B ok"},
                        "finish_reason": "stop",
                    }
                ],
            }

        with MockOpenAI(reply_fn) as mock:
            env = {
                "LIVETXT_BASE_URL": f"http://127.0.0.1:{mock.port}/v1",
                "LIVETXT_MODEL": "mock",
            }
            turns = run_agent(
                SRC_CTX,
                engine=eng,
                simulate=False,
                env_extra=env,
                turns=[{"input": "PRIVATE_A_SECRET"}, {"input": "hi B"}],
            )
            assert [status for status, _ in turns] == [200, 200], turns
            assert turns[-1][1]["messages"] == ["B ok"]
            b_msgs = mock.received[-1][2]["messages"]
            saw_summary = any(("ONLY_THIS_SUMMARY" in str(m) for m in b_msgs))
            leaked_a = any(("PRIVATE_A_SECRET" in str(m) for m in b_msgs))
            assert saw_summary and not leaked_a
    SRC_TASK = """
from livekit.agents import Agent, AgentSession, AgentTask, JobContext, WorkerOptions, cli, function_tool

class SubTask(AgentTask[str]):
    def __init__(self):
        super().__init__(instructions="SubTask")

    @function_tool
    async def finish(self, val: str):
        self.complete(val)

class Parent(Agent):
    def __init__(self):
        super().__init__(instructions="Parent")

    @function_tool
    async def start_sub(self) -> str:
        return await SubTask()

async def entrypoint(ctx: JobContext):
    session = AgentSession(llm="openai/gpt-4o-mini")
    await session.start(agent=Parent(), room=ctx.room)

if __name__ == "__main__":
    cli.run_app(WorkerOptions(entrypoint_fnc=entrypoint))
"""
    for eng in ("portable", "sdk"):

        def task_fn(body, idx):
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
                                        "function": {
                                            "name": "start_sub",
                                            "arguments": "{}",
                                        },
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
                                            "arguments": '{"val":"ok"}',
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
                        "message": {"role": "assistant", "content": "Done"},
                        "finish_reason": "stop",
                    }
                ],
            }

        with MockOpenAI(task_fn) as mock:
            env = {
                "LIVETXT_BASE_URL": f"http://127.0.0.1:{mock.port}/v1",
                "LIVETXT_MODEL": "mock",
            }
            turns = run_agent(
                SRC_TASK,
                engine=eng,
                simulate=False,
                env_extra=env,
                turns=[{"input": "PARENT_SECRET"}, {"input": "task_input"}],
            )
            assert [status for status, _ in turns] == [200, 200], turns
            assert turns[-1][1]["messages"] == ["Done"], turns
            task_saw_parent = any(
                ("PARENT_SECRET" in str(m) for m in mock.received[1][2]["messages"])
            )
            assert task_saw_parent is False


def test_divergence():
    import importlib.util
    import json
    import os
    import tempfile
    from pathlib import Path
    from livetxt.cli import build

    SOURCE = """
import os
from livekit.agents import Agent, AgentSession, JobContext, WorkerOptions, cli, function_tool

class ToolDiv(Agent):
    def __init__(self):
        super().__init__(instructions="Div")

    async def on_enter(self):
        if os.environ.get("FLIP_TOOL") == "0":
            async def tool_a(x: str) -> str: return x
            await self.update_tools([function_tool(tool_a, name="tool_a", description="A")])
        else:
            async def tool_b(x: str) -> str: return x
            await self.update_tools([function_tool(tool_b, name="tool_b", description="B")])

async def entrypoint(ctx: JobContext):
    session = AgentSession(llm="openai/gpt-4o-mini")
    await session.start(agent=ToolDiv(), room=ctx.room)

if __name__ == "__main__":
    cli.run_app(WorkerOptions(entrypoint_fnc=entrypoint))
"""
    orig = os.getcwd()
    try:
        with tempfile.TemporaryDirectory() as td:
            os.chdir(td)
            p = Path(td) / "agent.py"
            p.write_text(SOURCE)
            root = build(
                p, "repro", dev=True, simulate=True, target="python", engine="sdk"
            )
            spec = importlib.util.spec_from_file_location("main", root / "main.py")
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            mod.LOCAL_KEY = "k"
            os.environ["FLIP_TOOL"] = "0"
            r1 = mod.dispatch(
                "/v1/run",
                "POST",
                {"content-type": "application/json"},
                json.dumps(
                    {
                        "conversation": "c",
                        "id": "1",
                        "input": "hi",
                        "model_frames": ["R1"],
                    }
                ),
            )
            st1 = json.loads(r1.body)["state"]
            os.environ["FLIP_TOOL"] = "1"
            r2 = mod.dispatch(
                "/v1/run",
                "POST",
                {"content-type": "application/json"},
                json.dumps(
                    {
                        "conversation": "c",
                        "id": "2",
                        "input": "hi2",
                        "state": st1,
                        "model_frames": ["R2"],
                    }
                ),
            )
            assert r1.status == 200 and r2.status == 409
    finally:
        os.environ.pop("FLIP_TOOL", None)
        os.chdir(orig)


def test_say():
    SOURCE = """
from livekit.agents import Agent, AgentSession, JobContext, WorkerOptions, cli

class Ephemeral(Agent):
    def __init__(self):
        super().__init__(instructions="Hi")

    async def on_enter(self):
        await self.session.say("EPHEMERAL_MSG", add_to_chat_ctx=False)

async def entrypoint(ctx: JobContext):
    session = AgentSession(llm="openai/gpt-4o-mini")
    await session.start(agent=Ephemeral(), room=ctx.room)

if __name__ == "__main__":
    cli.run_app(WorkerOptions(entrypoint_fnc=entrypoint))
"""
    p = run_agent(
        SOURCE, engine="portable", turns=[{"input": "hi", "model_frames": ["Reply"]}]
    )
    s = run_agent(
        SOURCE, engine="sdk", turns=[{"input": "hi", "model_frames": ["Reply"]}]
    )
    assert p[0][1]["messages"] == ["EPHEMERAL_MSG", "Reply"]
    assert s[0][1]["messages"] == ["EPHEMERAL_MSG", "Reply"]


def test_snapshot():
    SRC_INT = """
from dataclasses import dataclass, field
from livekit.agents import Agent, AgentSession, JobContext, WorkerOptions, cli
@dataclass
class D: items: dict = field(default_factory=lambda: {1: "burger"})
class A(Agent):
    def __init__(self): super().__init__(instructions="A")
async def entrypoint(ctx: JobContext):
    await AgentSession(userdata=D(), llm="openai/gpt-4o-mini").start(agent=A(), room=ctx.room)
if __name__ == "__main__":
    cli.run_app(WorkerOptions(entrypoint_fnc=entrypoint))
"""
    r1 = run_agent(
        SRC_INT, engine="portable", turns=[{"input": "hi", "model_frames": ["ok"]}]
    )
    assert r1[0][0] == 200
    SRC_AUTH = """
from dataclasses import dataclass
from livekit.agents import Agent, AgentSession, JobContext, WorkerOptions, cli
@dataclass
class Patient: prior_authorization: bool = False
class A(Agent):
    def __init__(self): super().__init__(instructions="A")
async def entrypoint(ctx: JobContext):
    await AgentSession(userdata=Patient(), llm="openai/gpt-4o-mini").start(agent=A(), room=ctx.room)
if __name__ == "__main__":
    cli.run_app(WorkerOptions(entrypoint_fnc=entrypoint))
"""
    r2 = run_agent(
        SRC_AUTH, engine="portable", turns=[{"input": "hi", "model_frames": ["ok"]}]
    )
    assert r2[0][0] == 200
    SRC_DYN = """
from livekit.agents import Agent, AgentSession, JobContext, WorkerOptions, cli, function_tool
class A(Agent):
    def __init__(self): super().__init__(instructions="A")
    @function_tool
    async def unlock(self) -> str:
        async def secret_op(x: int) -> str: return str(x * 2)
        await self.update_tools(self.tools + [function_tool(secret_op)])
        return "unlocked"
async def entrypoint(ctx: JobContext):
    await AgentSession(llm="openai/gpt-4o-mini").start(agent=A(), room=ctx.room)
if __name__ == "__main__":
    cli.run_app(WorkerOptions(entrypoint_fnc=entrypoint))
"""
    r3 = run_agent(
        SRC_DYN,
        engine="portable",
        turns=[
            {
                "input": "unlock",
                "model_frames": [{"name": "unlock", "args": {}}, "Unlocked"],
            },
            {
                "input": "use",
                "model_frames": [{"name": "secret_op", "args": {"x": 5}}, "10"],
            },
        ],
    )
    assert r3[0][0] == 200 and r3[0][1]["state"]["mode"] == "replay"
    assert r3[1][0] == 200
    SRC_CYC = """
from __future__ import annotations
from typing import Optional
from pydantic import BaseModel
from livekit.agents import Agent, AgentSession, JobContext, WorkerOptions, cli
class Node(BaseModel):
    name: str
    nxt: Optional[Node] = None
class A(Agent):
    def __init__(self): super().__init__(instructions="A")
async def entrypoint(ctx: JobContext):
    n = Node(name="root"); n.nxt = n
    await AgentSession(userdata=n, llm="openai/gpt-4o-mini").start(agent=A(), room=ctx.room)
if __name__ == "__main__":
    cli.run_app(WorkerOptions(entrypoint_fnc=entrypoint))
"""
    r4 = run_agent(
        SRC_CYC,
        engine="portable",
        turns=[
            {"input": "t1", "model_frames": ["R1"]},
            {"input": "t2", "model_frames": ["R2"]},
        ],
    )
    assert r4[0][0] == 200 and r4[0][1]["state"]["mode"] == "snapshot"
    assert r4[1][0] == 200


def test_schemas_and_mixed_reply():
    SRC_MIXED = """
from livekit.agents import Agent, AgentSession, JobContext, WorkerOptions, cli, function_tool

class M(Agent):
    def __init__(self): super().__init__(instructions="M")
    @function_tool
    async def lookup(self, city: str) -> str:
        return "Sunny in " + city

async def entrypoint(ctx: JobContext):
    await AgentSession(llm="openai/gpt-4o-mini").start(agent=M(), room=ctx.room)

if __name__ == "__main__":
    cli.run_app(WorkerOptions(entrypoint_fnc=entrypoint))
"""

    def mixed_fn(b, i):
        if i == 0:
            return {
                "id": "1",
                "object": "chat.completion",
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": "Let me look that up...",
                            "tool_calls": [
                                {
                                    "id": "c1",
                                    "type": "function",
                                    "function": {
                                        "name": "lookup",
                                        "arguments": '{"city":"Oslo"}',
                                    },
                                }
                            ],
                        },
                        "finish_reason": "tool_calls",
                    }
                ],
            }
        return {
            "id": "2",
            "object": "chat.completion",
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": "Sunny in Oslo."},
                    "finish_reason": "stop",
                }
            ],
        }

    with MockOpenAI(mixed_fn) as mock:
        env = {
            "LIVETXT_BASE_URL": f"http://127.0.0.1:{mock.port}/v1",
            "LIVETXT_MODEL": "mock",
        }
        r = run_agent(
            SRC_MIXED,
            engine="portable",
            simulate=False,
            env_extra=env,
            turns=[{"input": "weather?"}],
        )
        assert r[0][0] == 200 and r[0][1]["messages"] == [
            "Let me look that up...",
            "Sunny in Oslo.",
        ]
    SRC_SCHEMA = """
from typing import Annotated
from pydantic import Field
from livekit.agents import Agent, AgentSession, JobContext, WorkerOptions, cli, function_tool

class S(Agent):
    def __init__(self): super().__init__(instructions="S")
    @function_tool
    async def typed_dict(self, kv: dict[str, str]) -> str: return str(kv)
    @function_tool
    async def bounded(self, n: Annotated[int, Field(ge=1, le=10)]) -> str: return f"accepted:{n}"

async def entrypoint(ctx: JobContext):
    await AgentSession(llm="openai/gpt-4o-mini").start(agent=S(), room=ctx.room)

if __name__ == "__main__":
    cli.run_app(WorkerOptions(entrypoint_fnc=entrypoint))
"""
    r_bnd = run_agent(
        SRC_SCHEMA,
        engine="portable",
        turns=[
            {
                "input": "go",
                "model_frames": [{"name": "bounded", "args": {"n": -999}}, "Done"],
            }
        ],
    )
    assert r_bnd[0][0] == 200
    assert any(e.get("is_error") for e in r_bnd[0][1]["events"])
    with MockOpenAI(
        lambda b, i: {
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
    ) as mock:
        env = {
            "LIVETXT_BASE_URL": f"http://127.0.0.1:{mock.port}/v1",
            "LIVETXT_MODEL": "mock",
        }
        r_dict = run_agent(
            SRC_SCHEMA,
            engine="portable",
            simulate=False,
            env_extra=env,
            turns=[{"input": "hi"}],
        )
        assert r_dict[0][0] == 200
    SRC_RAW = """
from livekit.agents import Agent, AgentSession, JobContext, WorkerOptions, cli, function_tool

class R(Agent):
    def __init__(self): super().__init__(instructions="R")
    @function_tool(raw_schema={"name": "raw_op", "description": "raw", "parameters": {"type": "object", "properties": {}}})
    async def raw_op(self, raw_arguments: dict) -> str: return "ok"

async def entrypoint(ctx: JobContext):
    await AgentSession(llm="openai/gpt-4o-mini").start(agent=R(), room=ctx.room)

if __name__ == "__main__":
    cli.run_app(WorkerOptions(entrypoint_fnc=entrypoint))
"""
    r_raw = run_agent(
        SRC_RAW,
        engine="portable",
        turns=[{"input": "hi", "model_frames": [{"name": "raw_op", "args": {}}, "ok"]}],
    )
    assert r_raw[0][0] == 200
    assert any(e.get("output") == "ok" for e in r_raw[0][1]["events"])
    SRC_HIST = """
from livekit.agents import Agent, AgentSession, JobContext, WorkerOptions, cli, llm

class H(Agent):
    def __init__(self):
        c = llm.ChatContext.from_dict({"items": [{"type": "agent_handoff", "new_agent_id": "a1"}]})
        super().__init__(instructions="H", chat_ctx=c)

async def entrypoint(ctx: JobContext):
    await AgentSession(llm="openai/gpt-4o-mini").start(agent=H(), room=ctx.room)

if __name__ == "__main__":
    cli.run_app(WorkerOptions(entrypoint_fnc=entrypoint))
"""
    with MockOpenAI(
        lambda b, i: {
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
    ) as mock:
        env = {
            "LIVETXT_BASE_URL": f"http://127.0.0.1:{mock.port}/v1",
            "LIVETXT_MODEL": "mock",
        }
        r_h = run_agent(
            SRC_HIST,
            engine="portable",
            simulate=False,
            env_extra=env,
            turns=[{"input": "hi"}],
        )
        assert r_h[0][0] == 200


def test_preflight_and_http_client():
    import tempfile
    from pathlib import Path
    from livetxt.project import Project

    SRC_TXT = """
from pathlib import Path
from livekit.agents import Agent, AgentSession, JobContext, WorkerOptions, cli
PROMPT = (Path(__file__).parent / "prompt.md").read_text(encoding="utf-8")
class A(Agent):
    def __init__(self): super().__init__(instructions=PROMPT)
async def entrypoint(ctx: JobContext):
    await AgentSession(llm="openai/gpt-4o-mini").start(agent=A(), room=ctx.room)
if __name__ == "__main__":
    cli.run_app(WorkerOptions(entrypoint_fnc=entrypoint))
"""
    r_txt = run_agent(
        SRC_TXT,
        engine="portable",
        extra_files={"prompt.md": "Hello"},
        run_from_other_cwd=True,
        turns=[{"input": "hi", "model_frames": ["ok"]}],
    )
    assert r_txt[0][0] == 200
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "bypass.py"
        p.write_text(
            '\nfrom asyncio import create_task\nfrom pathlib import Path\nfrom livekit.agents.beta.workflows import TaskGroup\ndef f():\n    create_task(None)\n    Path("x").open("w").write("hi")\n'
        )
        proj = Project(p, "python", "sdk")
        assert proj.errors and any(".open" in r for r in proj.replay_risks)
        assert any("create_task" in w for w in proj.warnings)
    SRC_HTTPX = """
import httpx
from livekit.agents import Agent, AgentSession, JobContext, WorkerOptions, cli, function_tool
class A(Agent):
    def __init__(self): super().__init__(instructions="A")
    @function_tool
    async def fetch_data(self) -> str:
        async with httpx.AsyncClient(follow_redirects=True) as client:
            return "ok"
async def entrypoint(ctx: JobContext):
    await AgentSession(llm="openai/gpt-4o-mini").start(agent=A(), room=ctx.room)
if __name__ == "__main__":
    cli.run_app(WorkerOptions(entrypoint_fnc=entrypoint))
"""
    r_hx = run_agent(
        SRC_HTTPX,
        engine="sdk",
        turns=[
            {"input": "go", "model_frames": [{"name": "fetch_data", "args": {}}, "ok"]}
        ],
    )
    assert r_hx[0][0] == 200 and (
        not next((e for e in r_hx[0][1]["events"] if e["type"] == "tool"))["is_error"]
    )


def test_transport_and_retry():
    import http.client
    import http.server
    import json
    import os
    import socket
    import socketserver
    import subprocess
    import sys
    import tempfile
    import threading
    from pathlib import Path
    from livetxt.cli import build

    r_cancel = run_agent(
        CLEAN_REPO / "worker.py",
        engine="portable",
        turns=[
            {"id": "1", "input": "add 1"},
            {"id": "cancel-1", "input": "", "cancel": True},
            {"id": "cancel-1", "input": "", "cancel": True},
            {"id": "cancel-1", "input": "add 99"},
        ],
    )
    assert r_cancel[2][0] == 200 and r_cancel[2][1]["duplicate"] is True
    assert r_cancel[3][0] == 409
    r_sms = run_agent(
        CLEAN_REPO / "worker.py",
        engine="portable",
        turns=[
            {
                "_route": "/v1/sms",
                "_content_type": "application/x-www-form-urlencoded",
                "_raw_body": "From=%2B15551111&To=%2B15552222&MessageSid=m1&Body=add+1&end=true",
            }
        ],
    )
    assert r_sms[0][0] == 200 and r_sms[0][1]["state"]["closed"]
    with tempfile.TemporaryDirectory() as td:
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "livetxt.cli",
                "dev",
                str(CLEAN_REPO / "worker.py"),
                "--target",
                "python",
                "--port",
                str(port),
            ],
            cwd=td,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        try:
            for line in proc.stdout:
                if "Ready on" in line:
                    break
            payload = json.dumps(
                {"conversation": "c", "id": "1", "input": "add 3"}
            ).encode()
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn.putrequest("POST", "/v1/run")
            conn.putheader("Content-Type", "application/json")
            conn.putheader("Transfer-Encoding", "chunked")
            conn.endheaders()
            conn.send(f"{len(payload):x}\r\n".encode() + payload + b"\r\n0\r\n\r\n")
            resp = conn.getresponse()
            body_c = resp.read().decode()
            assert resp.status == 200
            conn.close()
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn.request(
                "PUT",
                "/v1/run",
                body=payload,
                headers={"Content-Type": "application/json"},
            )
            resp = conn.getresponse()
            assert resp.status == 405
            conn.close()
            with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
                sock.sendall(
                    b"POST /v1/run HTTP/1.1\r\nHost: localhost\r\nContent-Length: abc\r\n\r\n"
                )
                raw1 = sock.recv(4096)
                assert b" 400 " in raw1
            with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
                sock.sendall(
                    b"POST /v1/run HTTP/1.1\r\nHost: localhost\r\nContent-Length: 2\r\n\r\n\xff\xfe"
                )
                raw2 = sock.recv(4096)
                assert b" 400 " in raw2
        finally:
            proc.terminate()
            proc.wait(timeout=5)
    SRC_META = """
import json
from livekit.agents import Agent, AgentSession, JobContext, WorkerOptions, cli, function_tool
class A(Agent):
    def __init__(self, tier): super().__init__(instructions="A"); self.tier = tier
    @function_tool
    async def get_tier(self) -> str: return self.tier
async def entrypoint(ctx: JobContext):
    tier = json.loads(ctx.room.metadata or "{}").get("tier", "none")
    await AgentSession(llm="openai/gpt-4o-mini").start(agent=A(tier), room=ctx.room)
if __name__ == "__main__":
    cli.run_app(WorkerOptions(entrypoint_fnc=entrypoint))
"""
    r_meta = run_agent(
        SRC_META,
        engine="sdk",
        turns=[
            {
                "input": "t1",
                "metadata": {"tier": "free"},
                "model_frames": [{"name": "get_tier", "args": {}}, "r1"],
            },
            {
                "input": "t2",
                "metadata": {"tier": "pro"},
                "model_frames": [{"name": "get_tier", "args": {}}, "r2"],
            },
        ],
    )
    assert r_meta[0][0] == 200 and r_meta[1][0] == 409

    class LocalServer:
        def __init__(self):

            class H(http.server.BaseHTTPRequestHandler):
                def do_GET(self):
                    raw = json.dumps({"path": self.path}).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)

                def log_message(self, *a):
                    pass

            self.srv = socketserver.TCPServer(("127.0.0.1", 0), H)
            self.port = self.srv.server_address[1]
            self.t = threading.Thread(target=self.srv.serve_forever, daemon=True)

        def __enter__(self):
            self.t.start()
            return self

        def __exit__(self, *a):
            self.srv.shutdown()
            self.srv.server_close()

    with LocalServer() as ls:
        src_setup = f'\nimport json, httpx\nfrom livekit.agents import Agent, AgentSession, JobContext, WorkerOptions, cli\nclass A(Agent):\n    def __init__(self, p): super().__init__(instructions=p)\nasync def entrypoint(ctx: JobContext):\n    store = json.loads(ctx.room.metadata or "{{}}").get("store", "default")\n    async with httpx.AsyncClient() as c:\n        resp = await c.get(f"http://127.0.0.1:{ls.port}/{{store}}")\n    await AgentSession(llm="openai/gpt-4o-mini").start(agent=A(resp.json()["path"]), room=ctx.room)\nif __name__ == "__main__":\n    cli.run_app(WorkerOptions(entrypoint_fnc=entrypoint))\n'
        r_setup = run_agent(
            src_setup,
            engine="portable",
            turns=[
                {
                    "input": "hi",
                    "metadata": {"store": "corner"},
                    "model_frames": ["Welcome"],
                },
                {"input": "next", "model_frames": ["Next"]},
            ],
        )
        assert r_setup[0][0] == 200 and r_setup[1][0] == 200
    SRC_32 = """
from collections import deque
from livekit.agents import Agent, AgentSession, JobContext, WorkerOptions, cli
class R(Agent):
    def __init__(self): super().__init__(instructions="R"); self.q = deque([1])
    async def llm_node(self, chat_ctx, tools, model_settings): yield "ok"
async def entrypoint(ctx: JobContext):
    await AgentSession(llm="openai/gpt-4o-mini").start(agent=R(), room=ctx.room)
if __name__ == "__main__":
    cli.run_app(WorkerOptions(entrypoint_fnc=entrypoint))
"""
    r_33 = run_agent(
        SRC_32, engine="portable", turns=[{"input": f"m{i}"} for i in range(1, 34)]
    )
    assert r_33[31][0] == 200 and r_33[32][0] == 200
    with tempfile.TemporaryDirectory() as td:
        orig = os.getcwd()
        os.chdir(td)
        try:
            dp = build(
                CLEAN_REPO / "worker.py", "bot", target="python", engine="portable"
            )
            ds = build(CLEAN_REPO / "worker.py", "bot", target="python", engine="sdk")
            assert dp != ds
        finally:
            os.chdir(orig)
        subprocess.run(
            [
                sys.executable,
                "-m",
                "livetxt.cli",
                "build",
                str(CLEAN_REPO / "worker.py"),
                "--target",
                "cloudflare",
                "--engine",
                "portable",
            ],
            cwd=td,
            check=True,
            capture_output=True,
        )
        df = (
            Path(td) / ".livetxt/livetxt-worker-cloudflare-portable-release/Dockerfile"
        ).read_text()
        assert "livekit-agents==1.8.11" not in df


def test_invalid_email_is_recoverable():
    turns = [
        dict(
            input="email",
            model_frames=["Hi", dict(name="collect_email", args={}), "Email?"],
        ),
        dict(
            input="bad",
            model_frames=[
                dict(name="update_email_address", args={"email": "not-an-email"}),
                "Try again",
            ],
        ),
    ]
    result = run_agent(
        CLEAN_REPO / "examples/upstream/data_capture_sim/agent.py",
        engine="sdk",
        turns=turns,
    )
    assert [status for status, _ in result] == [200, 200]
    second = result[1][1]
    assert second["messages"] == ["Try again"]
    assert any(e.get("is_error") for e in second["events"])
