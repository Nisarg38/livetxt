"""Independent roomless SDK trace of the shop agents."""

import asyncio
import json
from livekit.agents import AgentSession, llm, APIConnectOptions
from departments import Router
from departments.models import Customer, Cart


async def run():
    frames = iter(
        [
            ("order", {}),
            ("add", {"quantity": 2}),
            "ok",
            ("add", {"quantity": 3}),
            "ok",
            ("back", {}),
            ("order", {}),
            ("add", {"quantity": 1}),
            "ok",
        ]
    )

    class Stream(llm.LLMStream):
        async def _run(self):
            index, frame = next(self._llm.frames)
            if isinstance(frame, str):
                delta = llm.ChoiceDelta(content=frame)
            else:
                name, args = frame
                delta = llm.ChoiceDelta(
                    tool_calls=[
                        llm.FunctionToolCall(
                            name=name, arguments=json.dumps(args), call_id=str(index)
                        )
                    ]
                )
            self._event_ch.send_nowait(llm.ChatChunk(id=str(index), delta=delta))

    class Model(llm.LLM):
        def chat(self, *, chat_ctx, tools=None, conn_options=APIConnectOptions(), **kw):
            return Stream(
                self, chat_ctx=chat_ctx, tools=tools or [], conn_options=conn_options
            )

    model = Model()
    model.frames = enumerate(frames)
    customer = Customer("shop", Cart())
    ready = asyncio.Event()
    trace = []
    async with AgentSession(llm=model, userdata=customer) as session:

        @session.on("conversation_item_added")
        def added(ev):
            if getattr(ev.item, "role", None) == "assistant":
                ready.set()

        await session.start(agent=Router("store-42"))
        await asyncio.wait_for(ready.wait(), 5)
        for i in range(6):
            await session.run(user_input="next")
            trace.append([type(session.current_agent).__name__, customer.cart.quantity])
        return dict(
            states=trace,
            messages=[
                m.text_content
                for m in session.history.items
                if getattr(m, "role", None) == "assistant"
            ],
            tools=[
                [t.name, t.output]
                for t in session.history.items
                if t.type == "function_call_output"
            ],
        )


if __name__ == "__main__":
    print(json.dumps(asyncio.run(asyncio.wait_for(run(), 15))))
