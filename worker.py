"""Offline example. The same agent can be started by the LiveKit voice CLI."""

import json
from dataclasses import dataclass

from livekit import agents
from livekit.agents import Agent, AgentSession, RunContext, function_tool, llm


@dataclass
class Profile:
    count: int = 0
    sender: str = ""
    recipient: str = ""
    store: str = ""
    tools: int = 0


class Specialist(Agent):
    def __init__(self):
        super().__init__(instructions="Handle account enquiries")

    async def on_enter(self):
        await self.session.say("Specialist joined")

    async def llm_node(self, chat_ctx, tools, model_settings):
        yield "Account for "
        yield self.session.userdata.sender


class Assistant(Agent):
    def __init__(self):
        super().__init__(instructions="Count items or route account questions")

    async def on_enter(self):
        await self.session.say("Welcome to " + self.session.userdata.store)

    @function_tool()
    async def add(self, context: RunContext[Profile], amount: int) -> str:
        """Add a positive quantity to the current count."""
        if amount < 0:
            raise llm.ToolError("Negative amount")
        context.userdata.count += amount
        return str(context.userdata.count)

    @function_tool
    async def transfer(self) -> Specialist:
        """Hand off to a specialist."""
        return Specialist()

    async def llm_node(self, chat_ctx, tools, model_settings):
        last = chat_ctx.items[-1]
        if last.type == "function_call_output":
            yield "Result "
            yield last.output
            return
        text = last.text_content
        if text == "fail":
            raise RuntimeError("Deliberate failure")
        if text == "account" or text.startswith("add "):
            name = "transfer" if text == "account" else "add"
            args = {} if name == "transfer" else {"amount": int(text.split()[1])}
            yield llm.ChatChunk(
                id="local",
                delta=llm.ChoiceDelta(
                    tool_calls=[
                        llm.FunctionToolCall(
                            name=name, arguments=json.dumps(args), call_id="local"
                        )
                    ]
                ),
            )
            return
        yield self.session.userdata.sender + " said "
        yield text


def prewarm(proc: agents.JobProcess):
    proc.userdata["default"] = "the shop"


async def entrypoint(ctx: agents.JobContext):
    await ctx.connect()
    sender = await ctx.wait_for_participant()
    store = json.loads(ctx.room.metadata or "{}").get(
        "store", ctx.proc.userdata["default"]
    )
    session = AgentSession[Profile](
        userdata=Profile(
            sender=sender.attributes.get("sip.phoneNumber", sender.identity),
            recipient=sender.attributes.get("sip.trunkPhoneNumber", ""),
            store=store,
        ),
        llm="openai/gpt-4o-mini",
    )

    @session.on("function_tools_executed")
    def executed(ev):
        session.userdata.tools += len(ev.function_calls)

    await session.start(agent=Assistant(), room=ctx.room)


if __name__ == "__main__":
    agents.cli.run_app(
        agents.WorkerOptions(entrypoint_fnc=entrypoint, prewarm_fnc=prewarm)
    )
