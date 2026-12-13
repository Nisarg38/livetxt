"""Provider-free SDK example. A deterministic llm_node exercises a real tool."""

from dataclasses import dataclass
import json

from livekit.agents import Agent, AgentServer, AgentSession, RunContext, cli, llm


@dataclass
class Counter:
    count: int = 0


class Offline(llm.LLM):
    def chat(self, **kwargs):
        raise AssertionError("This agent uses its own llm_node")


class Assistant(Agent):
    def __init__(self):
        super().__init__(instructions="Count messages")

    @llm.function_tool
    async def increment(self, ctx: RunContext[Counter]) -> int:
        """Count one new message."""
        ctx.userdata.count += 1
        return ctx.userdata.count

    async def llm_node(self, chat_ctx, tools, model_settings):
        last = chat_ctx.items[-1]
        if last.type == "function_call_output":
            text = next(
                x.text_content
                for x in reversed(chat_ctx.items)
                if getattr(x, "role", None) == "user"
            )
            yield f"{last.output}. {text}"
        else:
            call = llm.FunctionToolCall(
                name="increment", arguments=json.dumps({}), call_id=last.id
            )
            yield llm.ChatChunk(id=last.id, delta=llm.ChoiceDelta(tool_calls=[call]))


server = AgentServer()


@server.rtc_session()
async def job(ctx):
    session = AgentSession[Counter](llm=Offline(), userdata=Counter())
    await session.start(agent=Assistant(), room=ctx.room)


if __name__ == "__main__":
    cli.run_app(server)
