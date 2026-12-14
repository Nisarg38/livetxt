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


def test_probe_redacts_and_locates(tmp_path):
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
        )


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

class Desk(agents.Agent):
    @agents.function_tool
    async def double(self, x:int):
        """Double a number."""
        return {"answer": x * 2}

def decide(ctx):
    last = ctx.items[-1]
    if last.type == "function_call_output":
        return str(tool_result(last)["answer"])
    if last.text_content == "again":
        return next(m.text_content for m in reversed(ctx.items) if m.type == "message" and m.role == "assistant")
    return tool_call("double", x=3)

async def entry(ctx):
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
