"""Run roomless LiveKit. Replace only inference with deterministic model output."""

import asyncio
import json
from livekit.agents import AgentSession, llm
from examples.basic_agent import MyAgent


class Offline(llm.LLM):
    def chat(self, **kwargs):
        raise AssertionError("Unexpected provider call")


ARGS = {"location": "London", "latitude": "51", "longitude": "0"}
FRAMES = ["hello", {"name": "lookup_weather", "args": ARGS}, "done", "again"]


async def oracle():
    frames = iter(FRAMES)
    ready = asyncio.Event()

    class Model(MyAgent):
        async def llm_node(self, chat_ctx, tools, model_settings):
            frame = next(frames)
            if isinstance(frame, str):
                yield frame
            else:
                yield llm.ChatChunk(
                    id="chunk",
                    delta=llm.ChoiceDelta(
                        tool_calls=[
                            llm.FunctionToolCall(
                                name=frame["name"],
                                call_id="call",
                                arguments=json.dumps(frame["args"]),
                            )
                        ]
                    ),
                )

    session = AgentSession(llm=Offline())

    @session.on("conversation_item_added")
    def added(ev):
        if getattr(ev.item, "text_content", None) == "hello":
            ready.set()

    async with session:
        agent = Model()
        await session.start(agent=agent)
        await asyncio.wait_for(ready.wait(), 5)
        await session.run(user_input="weather")
        history = agent.chat_ctx.to_dict()

    class Resume(Model):
        async def on_enter(self):
            pass

    async with AgentSession(llm=Offline()) as session:
        agent = Resume()
        await agent.update_chat_ctx(llm.ChatContext.from_dict(history))
        await session.start(agent=agent)
        await session.run(user_input="repeat")
        return agent.chat_ctx.to_dict()


if __name__ == "__main__":
    print(json.dumps(asyncio.run(oracle())))


async def demo_oracle():
    from worker import Assistant, Profile

    ready = asyncio.Event()
    async with AgentSession(
        llm=Offline(), userdata=Profile(sender="bob", store="shop")
    ) as session:

        @session.on("conversation_item_added")
        def added(ev):
            if getattr(ev.item, "text_content", None) == "Welcome to shop":
                ready.set()

        await session.start(agent=Assistant())
        await asyncio.wait_for(ready.wait(), 5)
        await session.run(user_input="add 27")
        await session.run(user_input="account")
        return (
            session.history.to_dict(),
            session.userdata.count,
            type(session.current_agent).__name__,
        )
