"""A realtime model is a capability mismatch on both deployment targets."""

import sys
import pytest
from agent_harness import run_agent
from livetxt.cli import main
from livetxt.project import Project


@pytest.mark.parametrize(
    "expr",
    [
        "RT()",
        "RT.with_azure()",
        "oa.realtime.RealtimeModel()",
        "'openai/gpt-realtime-mini'",
        "oa.LLM(model='gpt-4o-realtime-preview')",
        "'google/gemini-live-2.5-flash'",
        "'amazon.nova-sonic-v1:0'",
        "inference.DuplexModel('openai/gpt-live-1')",
    ],
)
def test_realtime_plan(tmp_path, monkeypatch, capsys, expr):
    worker = tmp_path / "voice.py"
    worker.write_text(
        "from livekit.plugins.openai.realtime import RealtimeModel as RT\nfrom livekit.plugins import openai as oa\nfrom livekit.agents import AgentSession,inference\n"
        + f"session=AgentSession(llm={expr})\n"
    )
    for target, engine in [("workers", "portable"), ("python", "sdk")]:
        p = Project(worker, target, engine)
        assert "voice.py:4: Realtime model" in p.errors[0]
        assert "text LLM" in p.report()["realtime_models"][0]
        if "DuplexModel" in expr:
            assert "classifier" in p.errors[0]
    monkeypatch.setattr(sys, "argv", ["livetxt", "deploy", str(worker), "--plan"])
    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code != 0 and "Realtime model" in capsys.readouterr().err


ENTRY = """from livekit.agents import Agent, AgentSession, AgentServer, cli
from livekit.plugins import openai
class Voice(Agent):
    def __init__(self):
        super().__init__(instructions="Talk",llm=openai.realtime.RealtimeModel())
server=AgentServer()
@server.rtc_session()
async def job(ctx):
    session=AgentSession(llm="openai/gpt-4o-mini")
    await session.start(agent=Agent(instructions="Chat"),room=ctx.room)
if __name__=="__main__": cli.run_app(server)
"""


def test_handoff_warning(tmp_path, monkeypatch, capsys):
    worker = tmp_path / "worker.py"
    worker.write_text(ENTRY)
    monkeypatch.setattr(sys, "argv", ["livetxt", "deploy", str(worker), "--plan"])
    main()
    assert "worker.py:5: Realtime model" in capsys.readouterr().err
    worker.write_text(ENTRY.replace('Agent(instructions="Chat")', "Voice()"))
    assert "Realtime model" in Project(worker).errors[0]


@pytest.mark.parametrize("engine", ["sdk", "portable"])
def test_dynamic_realtime_never_simulated(engine):
    source = ENTRY.replace(
        'llm="openai/gpt-4o-mini"', 'llm="/".join(["openai","gpt-realtime"])'
    )
    [(status, body)] = run_agent(
        source, engine=engine, turns=[dict(input="hello", model_frames=["fake"])]
    )
    assert status == 422 and "Realtime model" in body["error"], body


def test_no_implicit_downgrade(tmp_path):
    worker = tmp_path / "worker.py"
    for expr in [
        "openai.realtime.RealtimeModel(voice=read_config())",
        "inference.DuplexModel('openai/gpt-live-1')",
    ]:
        worker.write_text(
            "from livekit.agents import AgentSession, inference\nfrom livekit.plugins import openai\n"
            + f"s=AgentSession(llm={expr})"
        )
        p = Project(worker, text_model="openai/gpt-4o-mini")
        assert p.errors and not p.replacements
    worker.write_text(ENTRY)
    with pytest.raises(ValueError, match="provider/model"):
        Project(worker, text_model="openai/gpt-realtime")


@pytest.mark.parametrize("target,engine", [("workers", "portable"), ("python", "sdk")])
def test_cli_override_preserves_source(tmp_path, target, engine):
    import json
    from livetxt.testing import run_cases

    worker = tmp_path / "worker.py"
    source = ENTRY.replace('Agent(instructions="Chat")', "Voice()").replace(
        "RealtimeModel()", 'RealtimeModel(\n            voice="alloy"\n        )'
    )
    worker.write_text(source)
    p = Project(worker, target, engine, text_model="openai/gpt-4o-mini").validate()
    assert len(p.replacements) == 1 and "RealtimeModel(" not in p.sources["__main__"]
    cases = tmp_path / "cases.json"
    cases.write_text(
        json.dumps(
            [
                dict(
                    request=dict(input="Hi", model_frames=["Hello"]),
                    expect=dict(messages=["Hello"], state=dict(agent="Voice")),
                )
            ]
        )
    )
    run_cases(worker, target, cases, engine, text_model="openai/gpt-4o-mini")
    assert worker.read_text() == source


def test_startup_port_retry_does_not_retry_user_work(monkeypatch):
    import contextlib
    from livetxt import testing

    attempts = []

    @contextlib.contextmanager
    def bind(*args):
        attempts.append(args)
        if len(attempts) == 1:
            raise RuntimeError("Address already in use")
        yield "ready"

    monkeypatch.setattr(testing, "_serve_once", bind)
    with pytest.raises(RuntimeError, match="user error"):
        with testing.serve([], None) as url:
            assert url == "ready"
            raise RuntimeError("user error: address already in use")
    assert len(attempts) == 2


def test_plan_surfaces_independent_blockers(tmp_path, monkeypatch, capsys):
    worker = tmp_path / "voice.py"
    worker.write_text(
        "import sqlite3\nfrom livekit.agents import AgentSession\n"
        "session=AgentSession(llm='openai/gpt-realtime-mini')\n"
        "open('a', 'w')\nopen('b', 'w')\n"
    )
    monkeypatch.setattr(sys, "argv", ["livetxt", "deploy", str(worker), "--plan"])
    with pytest.raises(SystemExit):
        main()
    output = capsys.readouterr().err
    assert "Realtime model" in output and "SDK container blocked" in output
    assert (
        "sqlite3" in output
        and "unrecorded operation open (+1 more locations)" in output
    )
    assert not (tmp_path / ".livetxt").exists()


def test_guarded_existing_route(tmp_path, monkeypatch, capsys):
    import httpx
    from pathlib import Path
    from livetxt.testing import serve

    source = """
from livekit.agents import Agent, AgentSession, AgentServer, cli, inference, function_tool

def optional_model():
    return inference.RealtimeModel(model=would_have_side_effects())

server=AgentServer()
@server.rtc_session()
async def entry(ctx):
    @function_tool
    async def switch() -> str:
        try:
            optional_model()
        except Exception:
            return "caught"
    await AgentSession(llm="openai/gpt-4o-mini").start(agent=Agent(instructions="Hi",tools=[switch]))

if __name__=="__main__":
    cli.run_app(server)
"""
    worker = tmp_path / "worker.py"
    worker.write_text(source)
    assert Project(worker, "python", "sdk").errors
    monkeypatch.setattr(
        sys, "argv", ["livetxt", "deploy", str(worker), "--guard-realtime", "--plan"]
    )
    main()
    report = capsys.readouterr()
    assert (
        "cloudflare / sdk" in report.out
        and "Realtime model helper guarded" in report.err
    )
    with serve(
        [
            Path(sys.executable).parent / "livetxt",
            "dev",
            worker,
            "--simulate",
            "--guard-realtime",
        ],
        tmp_path,
    ) as host:

        def send(idx, frames, state=None):
            return httpx.post(
                host + "/v1/run",
                json={
                    "conversation": "test",
                    "id": idx,
                    "input": "hi",
                    "state": state,
                    "model_frames": frames,
                },
                trust_env=False,
                timeout=60,
            )

        first = send("1", ["ok"])
        assert first.status_code == 200 and first.json()["messages"] == ["ok"]
        second = send(
            "2", [{"name": "switch", "args": {}}, "oops"], first.json()["state"]
        )
        assert (
            second.status_code == 409
            and "Realtime model" in second.text
            and "state" not in second.json()
        )
    assert worker.read_text() == source
    worker.write_text(
        "from livekit.agents import AgentSession,inference\ns=AgentSession(llm=inference.RealtimeModel())"
    )
    assert Project(worker, "python", "sdk", guard_realtime=True).errors
