"""Uninterrupted SDK oracle. One disposable process per scenario."""

import asyncio
import dataclasses
import importlib.util
import json
import pathlib
import sys
import types

from livekit.agents import AgentSession, APIConnectOptions, llm


class Stream(llm.LLMStream):
    async def _run(self):
        model = self._llm
        if not model.frames:
            model.missing = True
            return
        frame = model.frames.pop(0)
        model.n += 1
        if isinstance(frame, str):
            delta = llm.ChoiceDelta(content=frame)
        else:
            delta = llm.ChoiceDelta(
                tool_calls=[
                    llm.FunctionToolCall(
                        name=frame["name"],
                        arguments=json.dumps(frame["args"]),
                        call_id=str(model.n),
                    )
                ]
            )
        self._event_ch.send_nowait(llm.ChatChunk(id=str(model.n), delta=delta))


class Offline(llm.LLM):
    frames = []
    missing = False
    n = 0

    def chat(self, *, chat_ctx, tools=None, conn_options=APIConnectOptions(), **kw):
        return Stream(
            self, chat_ctx=chat_ctx, tools=tools or [], conn_options=conn_options
        )


async def main(file, requests):
    # Load the application in this subprocess only. No SDK or shared monkey patch.
    sys.path.insert(0, str(file.parent))
    spec = importlib.util.spec_from_file_location("voice_project", file)
    app = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = app
    spec.loader.exec_module(app)
    model = Offline()
    sessions = []

    class Probe(AgentSession):
        @classmethod
        def __class_getitem__(cls, item):
            return cls

        def __init__(self, **kw):
            kw["llm"] = model
            super().__init__(**kw)
            sessions.append(self)

        async def start(self, agent, **kw):
            ready = await super().start(agent=agent, capture_run=True, record=False)
            await ready

    app.AgentSession = Probe
    ns = types.SimpleNamespace

    async def connect(**kw):
        pass

    async def sender(**kw):
        return ns(identity="probe", attributes={})

    ctx = ns(
        connect=connect,
        wait_for_participant=sender,
        room=ns(metadata=json.dumps(requests[0].get("metadata", {}))),
        proc=ns(userdata={}),
    )
    if hasattr(app, "prewarm"):
        app.prewarm(ctx.proc)
    entry = getattr(app, "entrypoint", None) or getattr(app, "job", None)
    if not entry:
        raise ValueError("Reference requires entrypoint(ctx) or job(ctx)")
    trace = []
    seen = set()
    for idx, request in enumerate(requests):
        model.frames = list(request.get("model_frames", []))
        if idx == 0:
            await entry(ctx)
            if len(sessions) != 1:
                raise ValueError("Reference requires a directly imported AgentSession")
            session = sessions[0]
        if request["input"]:
            await session.run(user_input=request["input"])
        if model.missing or model.frames:
            raise ValueError(f"Scripted model mismatch on turn {idx + 1}")
        items = [i for i in session.history.items if i.id not in seen]
        seen.update(i.id for i in items)
        calls = {
            x.call_id: x for x in session.history.items if x.type == "function_call"
        }
        data = getattr(session, "_userdata", None)
        trace.append(
            dict(
                agent=type(session.current_agent).__name__,
                userdata=dataclasses.asdict(data)
                if dataclasses.is_dataclass(data)
                else data,
                messages=[
                    x.text_content
                    for x in items
                    if getattr(x, "role", None) == "assistant"
                ],
                calls=[
                    [x.name, json.loads(calls[x.call_id].arguments)]
                    for x in items
                    if x.type == "function_call_output"
                ],
                outputs=[
                    [x.name, x.output, x.is_error]
                    for x in items
                    if x.type == "function_call_output"
                ],
            )
        )
    await session.aclose()
    return trace


if __name__ == "__main__":
    import offline

    offline.install()

    print(
        "REFERENCE "
        + json.dumps(
            asyncio.run(
                asyncio.wait_for(
                    main(pathlib.Path(sys.argv[1]).resolve(), json.load(sys.stdin)), 30
                )
            )
        )
    )
