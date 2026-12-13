"""Unmodified WorkerOptions prewarm and explicit job termination."""

import pytest
from agent_harness import run_agent

WORKER = """
from livekit import agents
from livekit.agents.job import JobExecutorType, JobProcess

def prewarm(proc: JobProcess):
    assert isinstance(proc, agents.JobProcess)
    assert proc.executor_type == JobExecutorType.THREAD
    assert proc.user_arguments is None and proc.http_proxy is None
    assert proc.pid is None or (isinstance(proc.pid,int) and proc.pid > 0)
    assert not proc.userdata
    proc.userdata["ready"] = proc.executor_type.value

async def entry(ctx):
    session = agents.AgentSession(llm="openai/gpt-4o-mini", userdata={"reasons":[]})
    async def ended(reason):
        session.userdata["reasons"].append(reason)
    ctx.add_shutdown_callback(ended)
    await session.start(agent=agents.Agent(instructions="test"), room=ctx.room)
    await session.say(ctx.proc.userdata["ready"])
    ctx.shutdown(reason="finished")
    ctx.shutdown(reason="ignored")

if __name__=="__main__":
    agents.cli.run_app(agents.WorkerOptions(entrypoint_fnc=entry, prewarm_fnc=prewarm, job_executor_type=JobExecutorType.THREAD))
"""


@pytest.mark.parametrize("engine", ["portable", "sdk"])
def test_job_shutdown_drains_callbacks_once(engine):
    [(code, body)] = run_agent(
        WORKER, engine=engine, turns=[{"input": "hello", "model_frames": []}]
    )
    assert code == 200, body
    assert body["messages"] == ["thread"]
    assert body["state"]["closed"]
    assert body["state"]["userdata"] == {"reasons": ["finished"]}
    assert [e["type"] for e in body["events"]].count("closed") == 1


@pytest.mark.parametrize("engine", ["portable", "sdk"])
def test_early_job_shutdown_refuses_without_state(engine):
    source = WORKER.replace(
        "    session = agents.AgentSession",
        """    try:
        ctx.shutdown(reason="private customer data")
    except Exception:
        return
    session = agents.AgentSession""",
    )
    [(code, body)] = run_agent(source, engine=engine, turns=[{"input": "hello"}])
    assert code == 409 and "state" not in body, body
    assert "private customer data" not in str(body)


ROOM = """
import asyncio
from livekit import agents, rtc

async def entry(context):
    await context.connect()
    session=agents.AgentSession(llm="openai/gpt-4o-mini",userdata={"steps":[]})
    disconnect_event=asyncio.Event()
    @context.room.on("disconnected")
    def on_room_disconnect(*args):
        assert args == (rtc.DisconnectReason.UNKNOWN_REASON,)
        session.userdata["steps"].append("room")
        disconnect_event.set()
    @context.room.on("disconnected")
    def no_args():
        session.userdata["steps"].append("zero")
    async def end():
        session.userdata["steps"].append("shutdown")
    context.add_shutdown_callback(end)
    await session.start(agent=agents.Agent(instructions="test"),room=context.room)
    try:
        await disconnect_event.wait()
        session.userdata["steps"].append("continued")
    finally:
        session.userdata["steps"].append("finally")

if __name__ == "__main__":
    agents.cli.run_app(agents.WorkerOptions(entrypoint_fnc=entry))
"""


def test_room_disconnect_wait_routes_to_sdk(tmp_path):
    from livetxt.project import Project

    worker = tmp_path / "app.py"
    worker.write_text(ROOM)
    assert any("close event" in e for e in Project(worker).errors)
    assert (
        "__livetxt_close_wait__(context.room,disconnect_event)"
        in Project(worker, "python", "sdk").sources["__main__"]
    )
    worker.write_text(
        ROOM.replace(
            "on_room_disconnect(*args)", "on_room_disconnect(*disconnect_event)"
        )
    )
    assert (
        "__livetxt_close_wait__"
        not in Project(worker, "python", "sdk").sources["__main__"]
    )
    for line in ("if args: disconnect_event.set()", "other.set()"):
        worker.write_text(ROOM.replace("disconnect_event.set()", line))
        assert (
            "__livetxt_close_wait__"
            not in Project(worker, "python", "sdk").sources["__main__"]
        )


def test_sdk_room_wait_closes_only_at_end():
    rows = run_agent(
        ROOM,
        engine="sdk",
        turns=[
            {"input": "hi", "model_frames": ["one"]},
            {"input": "bye", "model_frames": ["two"], "end": True},
        ],
    )
    assert [status for status, _ in rows] == [200, 200], rows
    first, last = [body for _, body in rows]
    assert first["state"]["userdata"]["steps"] == []
    assert last["state"]["userdata"]["steps"] == [
        "room",
        "zero",
        "continued",
        "finally",
        "shutdown",
    ]
    assert last["messages"] == ["two"] and last["state"]["closed"]


LIFECYCLE = """
import asyncio
from livekit import agents, rtc
from livekit.agents.job import JobProcess, JobExecutorType

def prewarm(proc:JobProcess):
    proc.userdata["ready"] = asyncio.Event()
    proc.userdata["executor"] = proc.executor_type.value

class OfflineModel(agents.llm.LLM):
    def chat(self, **kwargs):
        raise AssertionError("the custom llm_node handles generation")

class Echo(agents.Agent):
    async def llm_node(self, chat_ctx, tools, model_settings):
        text=chat_ctx.items[-1].text_content
        self.session.userdata["seen"].append(text)
        yield self.session.userdata["executor"]+" "+text.upper()

async def entry(ctx):
    session=agents.AgentSession(llm=OfflineModel(),userdata={"executor":ctx.proc.userdata["executor"],"seen":[]})
    ctx.proc.userdata["session"]=session
    disconnected=asyncio.Event()
    @ctx.room.on("disconnected")
    def end(reason):
        session.userdata["seen"].append("room" if reason==rtc.DisconnectReason.UNKNOWN_REASON else "other")
        disconnected.set()
    async def finish(reason):
        session.userdata["seen"].append("callback "+reason)
    ctx.add_shutdown_callback(finish)
    await session.start(agent=Echo(instructions="echo"))
    ctx.proc.userdata["ready"].set()
    try:
        await disconnected.wait()
        session.userdata["seen"].append("after")
    finally:
        session.userdata["seen"].append("cleanup")

if __name__=="__main__":
    agents.cli.run_app(agents.WorkerOptions(entrypoint_fnc=entry,prewarm_fnc=prewarm,job_executor_type=JobExecutorType.PROCESS))
"""


def test_room_wait_matches_continuous_sdk(tmp_path):
    import asyncio
    import copy
    import runpy

    from livekit import agents, rtc
    from livekit.agents.job import JobAcceptArguments, RunningJobInfo
    from livekit.protocol.agent import Job

    worker = tmp_path / "worker.py"
    worker.write_text(LIFECYCLE)
    source = worker.read_bytes()
    oracle = runpy.run_path(str(worker))
    turns = [{"input": "one"}, {"input": "two", "end": True}]

    async def run_reference():
        proc = agents.JobProcess(
            executor_type=agents.JobExecutorType.PROCESS,
            user_arguments=None,
            http_proxy=None,
        )
        oracle["prewarm"](proc)
        ctx = agents.JobContext(
            proc=proc,
            room=rtc.Room(),
            info=RunningJobInfo(
                JobAcceptArguments("local", "agent", ""), Job(), "", "", "local", True
            ),
            on_connect=lambda: None,
            on_shutdown=lambda reason: None,
            inference_executor=None,
        )
        task = asyncio.create_task(oracle["entry"](ctx))
        await asyncio.wait_for(proc.userdata["ready"].wait(), 10)
        session = proc.userdata["session"]
        expected = []
        for request in turns:
            await session.run(user_input=request["input"])
            text = session.history.items[-1].text_content
            if request.get("end"):
                await session.aclose()
                ctx.room.emit("disconnected", rtc.DisconnectReason.UNKNOWN_REASON)
                await asyncio.wait_for(task, 5)
                for cb in ctx._shutdown_callbacks:
                    await cb("end")
            else:
                assert not task.done()
            expected.append(([text], copy.deepcopy(session.userdata)))
        return expected

    expected = asyncio.run(run_reference())
    rows = run_agent(worker, engine="sdk", turns=turns)
    assert all(status == 200 for status, _ in rows), rows
    assert [(b["messages"], b["state"]["userdata"]) for _, b in rows] == expected
    assert worker.read_bytes() == source


@pytest.mark.parametrize(
    "same_room,caught,expected,ending",
    [
        (True, True, 200, "caller"),
        (False, True, 409, "caller"),
        (True, False, 409, "caller"),
        (True, True, 200, "context.shutdown()"),
        (True, True, 200, "await session.aclose()"),
        (False, True, 409, "context.shutdown()"),
    ],
)
def test_post_disconnect_cleanup_only(same_room, caught, expected, ending):
    cleanup = """
        from livekit import api
        try:
            await context.api.room.delete_room(api.DeleteRoomRequest(room=ROOM_NAME))
            session.userdata["steps"].append("deleted")
        except Exception:
            ON_ERROR
"""
    cleanup = cleanup.replace(
        "ROOM_NAME", "context.room.name" if same_room else "'another-room'"
    ).replace(
        "ON_ERROR", 'session.userdata["steps"].append("skipped")' if caught else "raise"
    )
    source = ROOM.replace(
        'session.userdata["steps"].append("finally")',
        'session.userdata["steps"].append("finally")' + cleanup,
    )
    if ending != "caller":
        source = source.replace(
            "        await disconnect_event.wait()",
            f"        {ending}\n        await disconnect_event.wait()",
        )
    [(code, body)] = run_agent(
        source,
        engine="sdk",
        turns=[{"input": "", "model_frames": [], "end": ending == "caller"}],
    )
    assert code == expected, body
    if expected == 409:
        assert "state" not in body
    else:
        assert {
            "type": "room_cleanup_skipped",
            "virtual": True,
            "deleted": False,
        } in body["events"]
        assert body["state"]["userdata"]["steps"][-2:] == ["skipped", "shutdown"]


def test_guarded_setup_refuses_service_use_and_isolates_participants(tmp_path):
    import sys
    from pathlib import Path

    import httpx

    from livetxt.testing import serve

    path = tmp_path / "worker.py"
    path.write_text("""
from livekit import agents,api

async def entry(ctx):
    service=api.LiveKitAPI(url=None,api_key=None,api_secret=None)
    p=await ctx.wait_for_participant()
    assert "sip.callID" not in p.attributes and "sip.twilio.callSid" not in p.attributes
    if ctx.room.name=="operation":
        try:
            await service.egress.list_egress(api.ListEgressRequest())
        except Exception:
            pass
    session=agents.AgentSession(llm="openai/gpt-4o-mini",userdata={"sid":p.sid})
    await session.start(agent=agents.Agent(instructions="test"))
    await service.aclose()

if __name__=="__main__":
    agents.cli.run_app(agents.WorkerOptions(entrypoint_fnc=entry))
""")
    cmd = [
        Path(sys.executable).parent / "livetxt",
        "dev",
        path,
        "--guard-io",
        "--simulate",
    ]
    with serve(cmd, tmp_path) as host:

        def send(name, sender):
            return httpx.post(
                host + "/v1/sms",
                json={
                    "id": "1",
                    "conversation": name,
                    "from": sender,
                    "to": "desk",
                    "input": "test",
                    "model_frames": ["ok"],
                },
                timeout=60,
                trust_env=False,
            )

        denied = send("operation", "a")
        assert denied.status_code == 409 and "state" not in denied.json()
        ids = [
            send("private", sender).json()["state"]["userdata"]["sid"]
            for sender in ("a", "b", "a")
        ]
        assert ids[0].startswith("txtp_") and ids[0] == ids[2] != ids[1]


def test_handoff_attribute_event_order():
    source = """
from livekit import agents
class Greeter(agents.Agent):
    def __init__(self, ctx):
        self.ctx = ctx
        super().__init__(instructions="welcome")
    async def on_enter(self):
        await self.ctx.room.local_participant.set_attributes({"agent":type(self).__name__})
        await self.session.say("Welcome")

class Router(agents.Agent):
    def __init__(self,ctx):
        self.ctx = ctx
        super().__init__(instructions="route")

    @agents.function_tool
    async def route(self):
        await self.session.say("Transferring")
        return Greeter(self.ctx)

async def entry(ctx):
    session=agents.AgentSession(llm="openai/gpt-4o-mini")
    await session.start(agent=Router(ctx),room=ctx.room)

if __name__=="__main__":
    agents.cli.run_app(agents.WorkerOptions(entrypoint_fnc=entry))
"""
    rows = run_agent(
        source,
        engine="sdk",
        turns=[
            {"input": "go", "model_frames": [{"name": "route", "args": {}}]},
            {"input": "thanks", "model_frames": ["Bye"]},
        ],
    )
    assert [status for status, _ in rows] == [200, 200], rows
    first, last = (body for _, body in rows)
    assert [e["type"] for e in first["events"]] == [
        "agent_changed",
        "message",
        "tool",
        "agent_changed",
        "participant_attributes",
        "message",
    ]
    assert first["events"][4]["attributes"] == {"agent": "Greeter"}
    assert first["messages"] == ["Transferring", "Welcome"]
    assert [e["type"] for e in last["events"]] == ["message"]


@pytest.mark.parametrize("engine", ["portable", "sdk"])
def test_caught_participant_removal_cannot_claim_hangup(engine):
    source = """
from livekit import agents, api

async def entry(ctx):
    @agents.function_tool
    async def finish() -> str:
        '''Finish the call.'''
        try:
            linked = session.room_io.linked_participant
            assert linked is await ctx.wait_for_participant()
            await ctx.api.room.remove_participant(
                api.RoomParticipantIdentity(room=ctx.room.name, identity=linked.identity)
            )
        except Exception:
            pass
        return "Disconnected"

    session = agents.AgentSession(llm="openai/gpt-4o-mini")
    await session.start(agent=agents.Agent(instructions="test", tools=[finish]), room=ctx.room)

if __name__=="__main__":
    agents.cli.run_app(agents.WorkerOptions(entrypoint_fnc=entry))
"""
    [(code, result)] = run_agent(
        source,
        engine=engine,
        turns=[{"input": "bye", "model_frames": [{"name": "finish", "args": {}}, "Done"]}],
    )
    assert code == 409 and "state" not in result, result
    assert "participant removal" in result["error"]
