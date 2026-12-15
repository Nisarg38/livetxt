import json
import secrets
import subprocess
import sys
from types import SimpleNamespace

import pytest

from livetxt.core import TurnError, run_turn
from livetxt.core.testing import tool_result


def cli(*args, status=0):
    proc = subprocess.run(
        [sys.executable, "-m", "livetxt.cli", *map(str, args)],
        capture_output=True,
        check=False,
        text=True,
        timeout=210,
    )
    assert proc.returncode == status, (proc.stdout, proc.stderr)
    return proc.stdout


def test_doctor_is_static_by_default(tmp_path):
    worker = tmp_path / "worker.py"
    worker.write_text(
        "raise AssertionError('never run')\nkind = rtc.ParticipantKind.PARTICIPANT_KIND_SIP\n"
    )
    (tmp_path / "pyproject.toml").write_text(
        '[project]\ndependencies=["livekit-agents==0.0.1"]'
    )
    report = json.loads(cli("doctor", worker, "--json", status=1))
    assert report["phone_edges"] == ["worker.py:2"]
    assert report["probe"] is None and report["dependencies"][0].startswith(
        "livekit-agents==0.0.1"
    )
    assert "scaffold" in str(report["hints"])


def test_probe_redacts_and_locates(tmp_path, caplog):
    from livetxt.core.http import local_diagnostic

    worker = tmp_path / "worker.py"
    worker.write_text("import flow\n")
    (tmp_path / "flow.py").write_text("raise ValueError('do-not-leak')\n")
    raw = cli("doctor", worker, "--probe", "--json", status=1)
    assert "do-not-leak" not in raw
    error = json.loads(raw)["probe"]
    assert (error["turn"], error["file"], error["line"], error["exception"]) == (
        1,
        "flow.py",
        1,
        "ValueError",
    )
    with pytest.raises(TurnError, match="Agent failed"):
        run_turn(
            worker,
            {"id": "1", "conversation": "a", "input": "hello"},
            key=secrets.token_bytes(32),
            on_failure=local_diagnostic,
        )
    assert "flow.py:1" in caplog.text and "do-not-leak" not in caplog.text


def test_scaffold_existing_agent(tmp_path):
    worker = tmp_path / "text.py"
    (tmp_path / "flow.py").write_text("""from livekit import agents
async def build(ctx):
    return agents.Agent(instructions="Say hello")
""")
    cli("scaffold", worker, "--factory", "flow:build")
    original = worker.read_bytes()
    cli("scaffold", worker, status=2)
    assert worker.read_bytes() == original
    cli("scaffold", tmp_path / "bad.py", "--factory", "a:b;pass", status=2)
    result = json.loads(cli("doctor", worker, "--probe", "--json"))
    assert result["ok"] and result["probe"]["cold_turns"] == 2


def test_scripted_sdk_tool(tmp_path):
    worker = tmp_path / "worker.py"
    worker.write_text('''from livekit import agents
from livetxt.core.testing import scripted_model, tool_call, tool_result
from contextlib import asynccontextmanager
from pathlib import Path
import livetxt

@asynccontextmanager
async def client():
    global opened
    opened = True
    try:
        yield
    finally:
        opened = False
        with Path("close.log").open("a") as f:
            f.write(livetxt.request_id())

class Desk(agents.Agent):
    @agents.function_tool
    async def double(self, x:int):
        """Double a number."""
        assert opened
        return {"answer": x * 2}

def decide(ctx):
    last = ctx.items[-1]
    if last.type == "function_call_output":
        return str(tool_result(last)["answer"])
    if last.text_content == "again":
        return next(m.text_content for m in reversed(ctx.items) if m.type == "message" and m.role == "assistant")
    return tool_call("double", x=3)

async def entry(ctx):
    await livetxt.enter_context(client())
    session = agents.AgentSession(llm=scripted_model(decide))
    await session.start(agent=Desk(instructions="Compute"))

agents.cli.run_app(agents.WorkerOptions(entrypoint_fnc=entry))
''')
    key = secrets.token_bytes(32)
    first = run_turn(
        worker, {"id": "1", "conversation": "a", "input": "three"}, key=key
    )
    assert first["messages"] == ["6"]
    assert any(
        e["type"] == "tool_call" and e["name"] == "double" for e in first["events"]
    )
    second = run_turn(
        worker,
        {"id": "2", "conversation": "a", "input": "again", "state": first["state"]},
        key=key,
    )
    assert second["messages"] == ["6"]
    assert (tmp_path / "close.log").read_text() == "12"
    assert not any(e["type"] == "tool_call" for e in second["events"])


def test_tool_result_decode():
    for raw in ["{'a': True}", '{"a": true}']:
        assert tool_result(
            SimpleNamespace(type="function_call_output", output=raw, is_error=False)
        ) == {"a": True}
    with pytest.raises(ValueError):
        tool_result(
            SimpleNamespace(type="function_call_output", output="failed", is_error=True)
        )


def test_package_entrypoint_uses_source_layout(tmp_path):
    from livetxt.core.cli import package

    folder = tmp_path / "src" / "service"
    folder.mkdir(parents=True)
    (tmp_path / "pyproject.toml").write_text('[project]\ndependencies=["httpx>=0.27"]')
    (folder / "__init__.py").touch()
    (folder / "agent.py").write_text("from . import tools\n")
    (folder / "tools.py").write_text("from livetxt.core.testing import tool_call\n")
    (folder / "unrelated.py").write_text("raise AssertionError\n")
    worker = folder / "worker.py"
    worker.write_text("from service import agent\n")
    out = tmp_path / "bundle"
    out.mkdir()
    package(worker, out)
    assert sorted(p.name for p in (out / "app/service").iterdir()) == [
        "__init__.py",
        "agent.py",
        "tools.py",
        "worker.py",
    ]
    assert (out / "livetxt/core/testing.py").exists()
    assert "httpx>=0.27" in (out / "requirements.txt").read_text()
    assert "app/service/worker.py" in (out / "Dockerfile").read_text()


def test_turn_resource_unwind():
    import asyncio
    from contextlib import asynccontextmanager

    from livetxt import enter_context, turn_resources

    order = []

    @asynccontextmanager
    async def client(n):
        try:
            yield n
        finally:
            order.append(n)

    async def exercise():
        with pytest.raises(RuntimeError, match="entrypoint"):
            await enter_context(client(0))
        with pytest.raises(ValueError, match="abort"):
            async with turn_resources():
                assert await enter_context(client(1)) == 1
                with pytest.raises(RuntimeError, match="entrypoint"):
                    await asyncio.create_task(enter_context(client(3)))
                await enter_context(client(2))
                raise ValueError("abort")
        assert order == [2, 1]

    asyncio.run(exercise())


def test_discover_imported_agent_without_loading_voice(tmp_path):
    pkg = tmp_path / "src" / "shop"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").touch()
    worker = pkg / "main.py"
    worker.write_text("from .flow import serve\n")
    (pkg / "flow.py").write_text("""from livekit.agents import Agent as Base
raise RuntimeError("never run during discovery")
class Clerk(Base):
    def __init__(self, ctx, client, label="private", *, policy, locale=None): pass
async def serve():
    if rtc.ParticipantKind.PARTICIPANT_KIND_SIP:
        return Clerk(ctx, db, policy=rules)
""")
    report = json.loads(cli("doctor", worker, "--json"))
    assert report["agent_candidates"] == [
        {
            "file": "flow.py",
            "name": "Clerk",
            "line": 3,
            "required": ["ctx", "client", "policy"],
            "constructed_in": [{"function": "serve", "line": 7}],
        }
    ]
    assert "private" not in str(report)
    assert "client, policy" in str(report["hints"])
    out = tmp_path / "chat.py"
    cli("scaffold", out, "--from-worker", worker)
    code = out.read_text()
    assert "from shop.flow import Clerk as SharedAgent" in code
    assert (
        "ctx=ctx, client=dependencies['client'], policy=dependencies['policy']" in code
    )
    assert "NotImplementedError" in code
    assert "private" not in code


def test_imported_agent_scaffold_runs_cold_and_rejects_ambiguity(tmp_path):
    worker = tmp_path / "launch.py"
    worker.write_text("from shared import app\nraise RuntimeError('voice only')\n")
    shared = tmp_path / "shared.py"
    shared.write_text("""from livekit import agents
class Desk(agents.Agent):
    def __init__(self):
        super().__init__(instructions="Help")
    @agents.function_tool
    async def lookup(self):
        "Read a record."
        raise AssertionError("Never auto-invoke a tool to discover its name")
app = None
""")
    out = tmp_path / "text.py"
    cli("scaffold", out, "--from-worker", worker)
    probe = json.loads(cli("doctor", out, "--probe", "--json"))["probe"]
    assert probe["ok"] and probe["tools"] == ["lookup"] and probe["agent"] == "desk"
    shared.write_text(shared.read_text() + "class Sales(agents.Agent): pass\n")
    alternate = tmp_path / "other.py"
    cli("scaffold", alternate, "--from-worker", worker, status=2)
    assert not alternate.exists()
