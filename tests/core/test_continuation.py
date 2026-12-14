"""Exercise an in-flight tool with the public SDK, then try a cold restore."""

import asyncio
import json
import secrets
import subprocess
import sys
from pathlib import Path

from livekit.agents import Agent, AgentServer, AgentSession, AgentTask, cli, llm


class Offline(llm.LLM):
    def chat(self, **kwargs):
        raise AssertionError("Unexpected provider call")


def call(name):
    tool = llm.FunctionToolCall(name=name, arguments="{}", call_id=name)
    return llm.ChatChunk(id=name, delta=llm.ChoiceDelta(tool_calls=[tool]))


class Confirmation(AgentTask[str]):
    def __init__(self, chat_ctx=None):
        super().__init__(instructions="Ask for confirmation", chat_ctx=chat_ctx)
        self.restoring = chat_ctx is not None

    async def on_enter(self):
        if not self.restoring:
            await self.session.say("Confirm?")

    @llm.function_tool
    async def confirm(self):
        """Accept the reservation."""
        self.complete("accepted")

    async def llm_node(self, chat_ctx, tools, model_settings):
        if chat_ctx.items[-1].type != "function_call_output":
            yield call("confirm")


class Desk(Agent):
    def __init__(self):
        super().__init__(instructions="Reserve one seat")

    @llm.function_tool
    async def reserve(self) -> str:
        """Reserve a seat and wait for confirmation."""
        reservation = secrets.token_hex(16)
        with Path("writes").open("a") as stream:
            print(reservation, file=stream)
        decision = await Confirmation()
        return f"{decision} {reservation}"

    async def llm_node(self, chat_ctx, tools, model_settings):
        last = chat_ctx.items[-1]
        if last.type == "function_call_output":
            yield last.output
        else:
            yield call("reserve")


server = AgentServer()


@server.rtc_session()
async def entrypoint(ctx):
    session = AgentSession(llm=Offline(), userdata={})
    await session.start(agent=Desk(), room=ctx.room)


async def exercise(saved):
    session = AgentSession(llm=Offline(), userdata=saved["userdata"] if saved else {})
    if saved:
        assert saved["agent"] == "Confirmation"
        task = Confirmation(llm.ChatContext.from_dict(saved["active"]))
        await session.start(agent=task)
        await task.update_chat_ctx(llm.ChatContext.from_dict(saved["active"]))
        assert task.chat_ctx.to_dict(exclude_timestamp=False) == saved["active"]
        session.history.items[:] = llm.ChatContext.from_dict(saved["history"]).items
        assert session.history.to_dict(exclude_timestamp=False) == saved["history"]
    else:
        await session.start(agent=Desk())
        await session.run(user_input="Reserve")
        task = session.current_agent
        assert isinstance(task, Confirmation) and not task.done()
        saved = dict(
            agent=type(task).__name__,
            active=task.chat_ctx.to_dict(exclude_timestamp=False),
            history=session.history.to_dict(exclude_timestamp=False),
            userdata=session.userdata,
        )
    await session.run(user_input="Yes")
    assert task.done()
    outputs = [
        item.output
        for item in session.history.items
        if item.type == "function_call_output" and item.name == "reserve"
    ]
    result = dict(
        saved=saved, agent=type(session.current_agent).__name__, outputs=outputs
    )
    await session.aclose()
    return result


def test_cold_confirmation_loses_parent(tmp_path):
    import pytest

    from livetxt.core import TurnError, run_turn

    worker = tmp_path / "worker.py"
    worker.write_bytes(Path(__file__).read_bytes())

    def sdk(state):
        raw = subprocess.check_output(
            [sys.executable, str(worker), "--probe"],
            cwd=tmp_path,
            input=json.dumps(state),
            text=True,
            timeout=30,
        )
        return json.loads(raw)

    live = sdk(None)
    writes = tmp_path / "writes"
    (reservation,) = writes.read_text().splitlines()
    assert live["agent"] == "Desk"
    assert live["outputs"] == ["accepted " + reservation]
    assert reservation not in json.dumps(live["saved"])
    second = sdk(None)
    first, another = writes.read_text().splitlines()
    assert first == reservation and first != another
    assert second["outputs"] == ["accepted " + another]
    assert another not in json.dumps(second["saved"])

    def semantic_state(run):
        # Exclude only SDK-generated IDs, timestamps and speech timings.
        state = json.loads(json.dumps(run["saved"]))
        for key in ("active", "history"):
            for item in state[key]["items"]:
                for field in ("id", "created_at", "metrics"):
                    item.pop(field, None)
        return state

    assert semantic_state(live) == semantic_state(second)
    cold = sdk(live["saved"])
    assert cold["agent"] == "Confirmation"
    assert cold["outputs"] == []
    assert writes.read_text().splitlines() == [reservation, another]

    writes.unlink()
    with pytest.raises(TurnError, match="suspended AgentTask") as error:
        run_turn(
            worker,
            dict(id="1", conversation="test", input="Reserve"),
            key=secrets.token_bytes(32),
        )
    assert error.value.status == 422
    assert len(writes.read_text().splitlines()) == 1


if __name__ == "__main__":
    if sys.argv[1:] == ["--probe"]:
        print(json.dumps(asyncio.run(exercise(json.load(sys.stdin)))))
    else:
        cli.run_app(server)
