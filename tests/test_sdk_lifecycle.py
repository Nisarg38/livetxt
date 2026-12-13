"""Regression checks for long-lived SDK entrypoints and local-only bindings."""

import sys
from pathlib import Path

import pytest
from agent_harness import run_agent

from livetxt.cli import build, main
from livetxt.fixture import review_id
from livetxt.project import Project

ENTRY = """
import asyncio
import sys
from livekit.agents import Agent, AgentSession, AgentServer, cli
from livekit.plugins import krisp, deepgram, elevenlabs

server = AgentServer()

@server.rtc_session()
async def job(ctx):
    await ctx.connect()
    voice = elevenlabs.TTS(voice_settings=elevenlabs.VoiceSettings())
    voice.prewarm()
    krisp.voice_isolation_telephony(auth_provider=krisp.auth.livekit_cloud())
    session=AgentSession(stt=deepgram.STTv2(),tts=voice,userdata={"closed": False})
    closed=asyncio.Event()
    session.on("close",lambda _:closed.set())
    await session.start(agent=Agent(instructions="Greet"),room=ctx.room)
    await session.generate_reply(instructions="Welcome")
    await closed.wait()
    session.userdata["closed"]=True
    await voice.aclose()

if __name__=="__main__":
    assert sys.argv==["worker.py"]
    cli.run_app(server)
"""


def test_wait_for_close(tmp_path):
    path = tmp_path / "worker.py"
    path.write_text(ENTRY)
    turns = run_agent(
        path,
        engine="sdk",
        turns=[
            {"input": "first", "model_frames": ["Welcome", "One"]},
            {"input": "second", "model_frames": ["Two"], "end": True},
        ],
    )
    assert [status for status, _ in turns] == [200, 200], turns
    first, last = [body for _, body in turns]
    assert first["messages"] == ["Welcome", "One"]
    assert not first["state"]["userdata"]["closed"]
    assert last["messages"] == ["Two"] and last["state"]["closed"]
    assert last["state"]["userdata"]["closed"]
    assert path.read_text() == ENTRY


def test_unrelated_event_not_rewritten(tmp_path):
    entry = tmp_path / "worker.py"
    entry.write_text(
        ENTRY.replace(
            "await closed.wait()", "other = asyncio.Event()\n    await other.wait()"
        )
    )
    assert (
        "__livetxt_close_wait__"
        not in Project(entry, "python", "sdk").sources["__main__"]
    )


def test_local_fixture_pin_and_release_fence(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    path = Path("worker.py")
    path.write_text(ENTRY + "\nimport sqlite3\n")
    fixture = Path("fixture.py")
    pin = review_id(Project(path, "python", "sdk"))
    fixture.write_text(f"REVIEWED_SOURCE={pin!r}\ndef install(turn): pass\n")
    with pytest.raises(ValueError, match="sqlite3"):
        build(path, "example", True, True, "python", "sdk")
    build(path, "example", True, True, "python", "sdk", fixture=fixture)
    with pytest.raises(ValueError, match="requires dev"):
        build(path, "example", False, False, "python", "sdk", fixture=fixture)
    for action in ["deploy", "build", "check"]:
        monkeypatch.setattr(
            sys,
            "argv",
            [
                "livetxt",
                action,
                str(path),
                "--fixture",
                str(fixture),
                "--target",
                "python",
                "--engine",
                "sdk",
                "--simulate",
            ],
        )
        with pytest.raises(SystemExit) as invalid:
            main()
        assert invalid.value.code == 2
    path.write_text(ENTRY)
    with pytest.raises(ValueError, match="differs"):
        build(path, "example", True, True, "python", "sdk", fixture=fixture)


def test_close_wait_selects_sdk(tmp_path, monkeypatch, capsys):
    path = tmp_path / "worker.py"
    path.write_text(ENTRY)
    monkeypatch.setattr(sys, "argv", ["livetxt", "deploy", str(path), "--plan"])
    main()
    plan = capsys.readouterr().out
    assert "cloudflare / sdk" in plan and "close event" in plan


def test_simulation_rejects_unrecorded_write(tmp_path, monkeypatch):
    import importlib.util
    import json

    monkeypatch.chdir(tmp_path)
    path = Path("worker.py")
    path.write_text(ENTRY)
    fixture = Path("fixture.py")
    pin = review_id(Project(path, "python", "sdk"))
    fixture.write_text(
        f"REVIEWED_SOURCE={pin!r}\ndef install(turn):\n    open('should-not-exist','w').close()\n"
    )
    root = build(path, "example", True, True, "python", "sdk", fixture=fixture)
    spec = importlib.util.spec_from_file_location("bundle", root / "main.py")
    app = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(app)
    app.LOCAL_KEY = "local-integration-key"
    response = app.dispatch(
        "/v1/run",
        "POST",
        {"content-type": "application/json"},
        json.dumps(
            {
                "id": "1",
                "conversation": "test",
                "input": "hello",
                "model_frames": ["Hi"],
            }
        ),
    )
    assert response.status == 409 and "state" not in json.loads(response.body), (
        response.body
    )
    assert not Path("should-not-exist").exists()


def test_offline_sdk_is_local_and_denies_first_turn_write(tmp_path, monkeypatch):
    from livetxt.testing import serve
    import httpx

    monkeypatch.chdir(tmp_path)
    path = tmp_path / "worker.py"
    marker = tmp_path / "blocked.txt"
    path.write_text(
        ENTRY.replace("await ctx.connect()", f"open({str(marker)!r}, 'w').close()")
    )
    with pytest.raises(ValueError, match="offline-sdk"):
        build(path, "blocked", False, True, "python", "sdk", offline_sdk=True)
    with pytest.raises(ValueError, match="unrecorded operation open"):
        build(path, "blocked", True, True, "python", "sdk")
    with serve(
        [
            Path(sys.executable).parent / "livetxt",
            "dev",
            path,
            "--target",
            "python",
            "--engine",
            "sdk",
            "--simulate",
            "--offline-sdk",
        ],
        tmp_path,
    ) as url:
        r = httpx.post(
            url + "/v1/run",
            json=dict(id="a", conversation="local", input="Hi", model_frames=["hello"]),
            timeout=90,
        )
        assert (
            r.status_code == 409
            and "offline SDK" in r.json()["error"]
            and "state" not in r.json()
        ), r.text[:300]
    assert not marker.exists()


@pytest.mark.parametrize("engine", ["portable", "sdk"])
def test_job_tags_survive_cold_turns(engine):
    source = """
from livekit.agents import Agent, AgentSession, AgentServer, cli,get_job_context, function_tool
class Desk(Agent):
    @function_tool
    async def mark(self):
        tags=get_job_context().tagger
        if "customer" in tags.tags:
            previous=tags.outcome_reason
            tags.remove("customer")
            tags.success("done")
            return previous
        tags.add("customer",metadata={"level":1})
        tags.fail("pending")
        return tags.outcome
server=AgentServer()
@server.rtc_session()
async def job(ctx):
    await AgentSession(llm="openai/gpt-4o-mini").start(agent=Desk(instructions="Help"),room=ctx.room)
if __name__=="__main__":cli.run_app(server)
"""
    turns = run_agent(
        source,
        engine=engine,
        turns=[
            dict(input=str(i), model_frames=[dict(name="mark", args={}), "ok"])
            for i in range(2)
        ],
    )
    for i, (status, body) in enumerate(turns):
        assert status == 200, body
        tags = [
            e for e in body["events"] if e["type"] in ("tag", "tag_removed", "outcome")
        ]
        assert [e["type"] for e in tags] == ["tag_removed" if i else "tag", "outcome"]
        assert tags[-1]["outcome"] == ("success" if i else "fail")
        assert next(e["output"] for e in body["events"] if e["type"] == "tool") == (
            "pending" if i else "fail"
        )


def test_sdk_suspended_finally(tmp_path):
    path = tmp_path / "worker.py"
    source = ENTRY.replace(
        'await closed.wait()\n    session.userdata["closed"]=True',
        'try:\n        await closed.wait()\n    finally:\n        session.userdata["closed"]=True',
    )
    path.write_text(source)
    assert any("finally" in r for r in Project(path).replay_risks)
    rows = run_agent(
        path,
        engine="sdk",
        turns=[
            {"input": "one", "model_frames": ["welcome", "one"]},
            {"input": "two", "model_frames": ["two"], "end": True},
        ],
    )
    assert [status for status, _ in rows] == [200, 200], rows
    assert [body["state"]["userdata"]["closed"] for _, body in rows] == [False, True]
    assert path.read_text() == source


@pytest.mark.parametrize(
    "operation",
    [
        "api.LiveKitAPI()",
        "Client()",
        "getattr(import_module('livekit.api'), 'LiveKitAPI')()",
        "await ctx.api.sip.create_sip_participant(api.CreateSIPParticipantRequest())",
        "await other_client.sip.create_sip_participant(build_request())",
        "await other_client.sip.transfer_sip_participant(build_request())",
        "await ctx.api.sip.transfer_sip_participant(api.TransferSIPParticipantRequest())",
    ],
)
def test_sdk_dormant_voice_branch(tmp_path, operation):
    path = tmp_path / "worker.py"
    source = """
from livekit import api
from livekit.api import LiveKitAPI as Client
from importlib import import_module
from livekit.agents import AgentSession, Agent, AgentServer, cli, function_tool
server = AgentServer()
@server.rtc_session()
async def job(ctx):
    @function_tool
    async def dial() -> str:
        try:
            OPERATION
        except Exception:
            return "caught"
        return "connected"
    await AgentSession(llm="openai/gpt-4o-mini").start(
        agent=Agent(instructions="test", tools=[dial]))
if __name__ == "__main__":
    cli.run_app(server)
""".replace("OPERATION", operation)
    path.write_text(source)
    rows = run_agent(
        path,
        engine="sdk",
        turns=[
            {"input": "hello", "model_frames": ["welcome"]},
            {"input": "call", "model_frames": [{"name": "dial", "args": {}}, "ok"]},
        ],
    )
    (status, first), (refused, second) = rows
    assert status == 200 and first["messages"] == ["welcome"]
    assert refused == 409 and "state" not in second and "events" not in second, second


@pytest.mark.parametrize(
    "operation",
    [
        'path.write_text("data")',
        'path.open("xb")',
        "os.open(path, os.O_CREAT | os.O_WRONLY)",
        "await asyncio.gather(asyncio.sleep(0))",
        "await asyncio.gather(ctx.connect(), return_exceptions=True)",
    ],
)
def test_sdk_guard_rejects_before_commit(tmp_path, operation):
    marker = tmp_path / "marker"
    path = tmp_path / "worker.py"
    path.write_text(
        ENTRY.replace(
            "    await ctx.connect()",
            f"""
    from pathlib import Path
    import os
    path = Path({str(marker)!r})
    try:
        {operation}
    except Exception:
        pass
    await ctx.connect()""",
        )
    )
    [(status, body)] = run_agent(
        path,
        engine="sdk",
        turns=[
            {"input": "hi", "model_frames": ["welcome", "ok"]},
        ],
    )
    assert status == 409 and "state" not in body and "events" not in body, body
    assert not marker.exists()


def test_sdk_join_existing_tasks(tmp_path):
    path = tmp_path / "worker.py"
    path.write_text(
        ENTRY.replace(
            "    await ctx.connect()",
            """
    from asyncio import gather as join
    task = asyncio.create_task(ctx.connect())
    assert await join(task, return_exceptions=True) == [None]""",
        )
    )
    rows = run_agent(
        path,
        engine="sdk",
        turns=[
            {"input": "one", "model_frames": ["welcome", "one"]},
            {"input": "two", "model_frames": ["two"], "end": True},
        ],
    )
    assert [s for s, _ in rows] == [200, 200], rows
