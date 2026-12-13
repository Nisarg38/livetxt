"""Opt-in text-only EndCallTool lifecycle and transaction boundaries."""

import pytest
from agent_harness import run_agent

SOURCE = """
from livekit.agents import Agent, AgentSession, AgentServer, cli, function_tool
from livekit.agents.beta.tools import EndCallTool

server = AgentServer()
@server.rtc_session()
async def entry(ctx):
    session = AgentSession(llm="openai/gpt-4o-mini",userdata={"steps":[]})
    async def called(ev):
        assert ev.arguments == {}
        ev.ctx.userdata["steps"].append("called")
    async def completed(ev):
        ev.ctx.userdata["steps"].append(ev.output)
        ev.output = "Brief farewell"
    async def done(reason):
        session.userdata["steps"].append(reason)
    ctx.add_shutdown_callback(done)
    @function_tool
    async def other():
        await ctx.room.local_participant.set_attributes({"unexpected":"yes"})
        return "other"
    close = EndCallTool(end_instructions="End now",on_tool_called=called,on_tool_completed=completed)
    await session.start(agent=Agent(instructions="Test",tools=[close, other]),room=ctx.room)

if __name__=="__main__":
    cli.run_app(server)
"""

END = {"name": "end_call", "args": {}}
OTHER = {"name": "other", "args": {}}


@pytest.mark.parametrize("engine", ["portable", "sdk"])
def test_callbacks_survive_cold_start(engine):
    first, last, retry, changed, closed = run_agent(
        SOURCE,
        engine=engine,
        end_call="close",
        turns=[
            {"input": "hello", "model_frames": ["Hi"]},
            {"input": "bye", "model_frames": [END, "Bye"]},
            {"id": "2", "input": "bye", "model_frames": [END, "Bye"]},
            {
                "id": "2",
                "input": "different",
                "model_frames": [END, "Bye"],
                "_continue_on_error": True,
            },
            {"input": "new", "model_frames": ["ignored"]},
        ],
    )
    assert first[0] == 200 and not first[1]["state"]["closed"]
    assert last[0] == 200, last
    data = last[1]
    assert data["state"]["closed"] and data["messages"] == ["Bye"]
    assert data["state"]["userdata"]["steps"] == ["called", "End now", "user_initiated"]
    assert [e["output"] for e in data["events"] if e["type"] == "tool"] == [
        "Brief farewell"
    ]
    assert [e["type"] for e in data["events"] if e["type"] != "delta"] == [
        "tool",
        "message",
        "closed",
    ]
    assert (
        retry[0] == 200
        and retry[1]["duplicate"]
        and not retry[1]["messages"]
        and not retry[1]["events"]
    )
    assert retry[1]["state"] == data["state"]
    for code, body in (changed, closed):
        assert code == 409 and "state" not in body


@pytest.mark.parametrize("engine", ["portable", "sdk"])
@pytest.mark.parametrize("frames", [[{"calls": [OTHER, END]}], [END, OTHER, "ignored"]])
def test_end_call_is_terminal(engine, frames):
    ((status, body),) = run_agent(
        SOURCE,
        engine=engine,
        end_call="close",
        turns=[{"input": "bye", "model_frames": frames}],
    )
    assert status == 409 and "state" not in body, body
    assert "batch" in body["error"] or "after text closure" in body["error"]


@pytest.mark.parametrize("engine", ["portable", "sdk"])
def test_no_follow_up(engine):
    source = SOURCE.replace(
        'end_instructions="End now",on_tool_called=called,on_tool_completed=completed',
        "end_instructions=None,delete_room=False",
    )
    first, last = run_agent(
        source,
        engine=engine,
        end_call="close",
        turns=[
            {"input": "hello", "model_frames": ["Hi"]},
            {"input": "bye", "model_frames": [END]},
        ],
    )
    assert first[0] == 200
    assert last[0] == 200, last
    assert last[1]["state"]["closed"] and last[1]["messages"] == []
    assert last[1]["state"]["userdata"]["steps"] == ["user_initiated"]


@pytest.mark.parametrize("engine", ["portable", "sdk"])
def test_callback_failure(engine):
    source = SOURCE.replace(
        'ev.output = "Brief farewell"', 'raise ValueError("cannot end")'
    )
    ((status, body),) = run_agent(
        source,
        engine=engine,
        end_call="close",
        turns=[{"input": "bye", "model_frames": [END]}],
    )
    assert status == 409 and "state" not in body and "callback" in body["error"], body


@pytest.mark.parametrize("engine", ["portable", "sdk"])
def test_custom_stream_cannot_mix_close_with_another_tool(engine):
    source = SOURCE.replace(
        "server = AgentServer()",
        """
from livekit.agents import llm
class Mixed(Agent):
    async def llm_node(self, chat_ctx, tools, model_settings):
        if any(getattr(m,"type","")=="function_call_output" for m in chat_ctx.items):
            yield "Bye."
            return
        for name in ("other","end_call"):
            call = llm.FunctionToolCall(name=name, arguments="{}", call_id=name)
            yield llm.ChatChunk(id=name, delta=llm.ChoiceDelta(tool_calls=[call]))
server = AgentServer()""",
    ).replace("agent=Agent(", "agent=Mixed(")
    ((code, data),) = run_agent(
        source, engine=engine, end_call="close", turns=[{"input": "bye"}]
    )
    assert code == 409 and "batch" in data["error"] and "state" not in data, data


@pytest.mark.parametrize("engine", ["portable", "sdk"])
@pytest.mark.parametrize("action", ["reason", "handoff", "output"])
def test_close_callback_boundaries(engine, action):
    action_code = {
        "reason": 'ctx.shutdown(reason="custom")',
        "handoff": 'session.update_agent(Agent(instructions="next"))',
        "output": 'ev.output = Agent(instructions="next")',
    }[action]
    source = SOURCE.replace(
        "    async def called(ev):",
        """
    from livekit.agents import CloseReason
    from livekit.agents.llm import Toolset
    @session.once("close")
    def on_close(ev):
        assert ev.reason == CloseReason.USER_INITIATED and ev.error is None
        session.userdata["steps"].append("closed")
    async def called(ev):
        assert isinstance(ev, Toolset.ToolCalledEvent)""",
    ).replace(
        'ev.output = "Brief farewell"',
        "assert isinstance(ev, Toolset.ToolCompletedEvent)\n        " + action_code,
    )
    ((code, data),) = run_agent(
        source,
        engine=engine,
        end_call="close",
        turns=[{"input": "bye", "model_frames": [END]}],
    )
    if action == "reason":
        assert code == 200 and data["messages"] == [], data
        assert data["state"]["userdata"]["steps"] == [
            "called",
            "End now",
            "closed",
            "custom",
        ]
    else:
        assert code == 409 and "state" not in data and "hand off" in data["error"], data


def test_close_policy_is_part_of_revision(tmp_path, monkeypatch):
    from livetxt.cli import build

    monkeypatch.chdir(tmp_path)
    worker = tmp_path / "worker.py"
    worker.write_text(SOURCE)

    def revision(**kw):
        bundle = (build(worker, "policy", **kw) / "main.py").read_text()
        return next(
            line for line in bundle.splitlines() if line.startswith("REVISION = ")
        )

    assert revision() == revision(end_call="refuse")
    assert revision() != revision(end_call="close")


@pytest.mark.parametrize("engine", ["portable", "sdk"])
def test_end_call_is_also_terminal_when_default_refused(engine):
    ((code, data),) = run_agent(
        SOURCE,
        engine=engine,
        turns=[{"input": "bye", "model_frames": [{"calls": [OTHER, END]}]}],
    )
    assert code == 409 and "batch" in data["error"] and "state" not in data, data


@pytest.mark.parametrize("engine", ["portable", "sdk"])
def test_session_end_call_tool(engine):
    source = SOURCE.replace(
        "session = AgentSession(",
        "session = AgentSession(tools=[EndCallTool(end_instructions=None)],",
    ).replace("tools=[close, other]", "tools=[other]")
    first, last = run_agent(
        source,
        engine=engine,
        end_call="close",
        turns=[
            {"input": "hi", "model_frames": ["Hi"]},
            {"input": "bye", "model_frames": [END]},
        ],
    )
    assert first[0] == 200, first
    assert (
        last[0] == 200 and last[1]["state"]["closed"] and last[1]["messages"] == []
    ), last


def test_closer_attribute_does_not_force_replay():
    source = SOURCE.replace(
        "server = AgentServer()",
        """
class Helper(Agent):
    def __init__(self):
        self.close = EndCallTool(ignore_on_enter=True)
        super().__init__(instructions="Test", tools=[self.close])
server = AgentServer()""",
    ).replace('Agent(instructions="Test",tools=[close, other])', "Helper()")
    first, last = run_agent(
        source,
        engine="portable",
        end_call="close",
        turns=[
            {"input": "hi", "model_frames": ["Hi"]},
            {"input": "bye", "model_frames": [END, "Bye"]},
        ],
    )
    assert first[0] == 200 and first[1]["state"]["mode"] == "snapshot", first
    assert last[0] == 200 and last[1]["state"]["closed"], last
