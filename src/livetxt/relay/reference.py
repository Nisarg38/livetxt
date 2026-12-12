"""Uninterrupted SDK oracle. One disposable process per scenario."""

import asyncio
import dataclasses
import importlib
import os
import json
import pathlib
import sys
import types

from livekit import agents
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
                content=frame.get("content"),
                tool_calls=[
                    llm.FunctionToolCall(
                        name=call["name"],
                        arguments=json.dumps(call["args"]),
                        call_id=f"{model.n}-{i}",
                    )
                    for i, call in enumerate(frame.get("calls", [frame]))
                ],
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
    root = file.parent
    names = [file.stem]
    while (root / "__init__.py").exists():
        names.insert(0, root.name)
        root = root.parent
    sys.path[:0] = [str(root), str(file.parent)]
    app = importlib.import_module(".".join(names))
    model = Offline()
    sessions = []

    class Probe(AgentSession):
        @classmethod
        def __class_getitem__(cls, item):
            return cls

        def __init__(self, **kw):
            for key in (
                "stt",
                "tts",
                "vad",
                "turn_detection",
                "turn_handling",
                "stt_context_options",
                "expressive",
            ):
                kw.pop(key, None)
            self.spoken = []
            self.handles = []
            kw["llm"] = model
            super().__init__(**kw)
            sessions.append(self)

        async def start(self, agent, **kw):
            agent._llm = model
            ready = await super().start(agent=agent, capture_run=True, record=False)
            await ready

        def say(self, text, **kw):
            handle = super().say(text, **kw)
            self.handles.append(handle)
            if not kw.get("add_to_chat_ctx", True):

                def done(h):
                    if not h.interrupted:
                        self.spoken.append((len(self.history.items), text))

                handle.add_done_callback(done)
            return handle

        def generate_reply(self, **kw):
            handle = super().generate_reply(**kw)
            self.handles.append(handle)
            return handle

        async def flush(self):
            for handle in self.handles:
                if (
                    isinstance(self.current_agent, agents.AgentTask)
                    and not self.current_agent.done()
                ):
                    break
                if not handle.done():
                    await handle

        def update_agent(self, agent):
            agent._llm = model
            return super().update_agent(agent)

    # Rebind imports only in the disposable application's own module globals.
    sdk_view = types.SimpleNamespace(**vars(agents))
    sdk_view.AgentSession = Probe
    for module in list(sys.modules.values()):
        path = getattr(module, "__file__", None)
        if not path or not pathlib.Path(path).is_relative_to(root):
            continue
        for name, value in list(vars(module).items()):
            if value is AgentSession:
                setattr(module, name, Probe)
            elif value is agents:
                setattr(module, name, sdk_view)

    ns = types.SimpleNamespace

    async def connect(**kw):
        pass

    async def sender(**kw):
        return ns(identity="probe", attributes={})

    callbacks = []
    ctx = ns(
        add_shutdown_callback=callbacks.append,
        connect=connect,
        wait_for_participant=sender,
        room=ns(name="probe", metadata=json.dumps(requests[0].get("metadata", {}))),
        proc=ns(userdata={}),
    )
    servers = [v for v in vars(app).values() if isinstance(v, agents.AgentServer)]
    server = servers[0] if len(servers) == 1 else None
    warm = getattr(server, "setup_fnc", None) or getattr(app, "prewarm", None)
    if warm:
        warm(ctx.proc)
    entry = (
        getattr(server, "_entrypoint_fnc", None)
        or getattr(app, "entrypoint", None)
        or getattr(app, "job", None)
    )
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
            await session.flush()
        if request["input"]:
            agent = session.current_agent
            message = llm.ChatMessage(role="user", content=[request["input"]])
            try:
                await agent.on_user_turn_completed(agent.chat_ctx.copy(), message)
            except agents.StopResponse:
                if session._update_activity_atask:
                    await session._update_activity_atask
            else:
                await session.run(user_input=message.text_content or "")
            await session.flush()
        if model.missing or model.frames:
            raise ValueError(f"Scripted model mismatch on turn {idx + 1}")
        messages = []
        for pos, item in enumerate(session.history.items):
            while session.spoken and session.spoken[0][0] <= pos:
                messages.append(session.spoken.pop(0)[1])
            if item.id not in seen and getattr(item, "role", None) == "assistant":
                messages.append(item.text_content)
        messages.extend(text for _, text in session.spoken)
        session.spoken.clear()
        items = [i for i in session.history.items if i.id not in seen]
        seen.update(i.id for i in items)
        calls = {
            x.call_id: x for x in session.history.items if x.type == "function_call"
        }
        data = getattr(session, "_userdata", None)
        if hasattr(data, "model_dump"):
            data = data.model_dump(mode="json")
        trace.append(
            dict(
                agent=type(session.current_agent).__name__,
                userdata=dataclasses.asdict(data)
                if dataclasses.is_dataclass(data)
                else data,
                messages=messages,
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
    # The SDK validates credentials when constructing inference objects,
    # before the roomless probe can substitute its in-memory model.
    os.environ.update(
        LIVEKIT_API_KEY="offline",
        LIVEKIT_API_SECRET="offline",
        PYTHON_DOTENV_DISABLED="1",
    )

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
