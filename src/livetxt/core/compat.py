"""All SDK host adaptations. This module is loaded only in a disposable child."""

import asyncio
import contextvars
import hmac
import importlib
import inspect
import json
import os
import runpy
import sys
import warnings
from types import ModuleType
from types import SimpleNamespace as NS
from typing import TypeVar

from livekit import agents, rtc
from livekit.agents import llm

from .policy import voice_model
from .state import (
    Codec,
    Unsupported,
    agent_tag,
    data_of,
    defaults_tag,
    name,
    resources,
    restore_model_fields,
    startup_guard,
    tool_contract,
    userdata,
)

_startup_failure = contextvars.ContextVar("startup_failure")


def run_once(turn):
    # The disposable process exits next. Cancelling suspended SDK tools during
    # loop shutdown can trigger another model request after the turn has ended.
    loop = asyncio.new_event_loop()
    failure = loop.create_future()
    context = contextvars.copy_context()
    context.run(_startup_failure.set, failure)
    task = loop.create_task(turn, context=context)
    loop.run_until_complete(
        asyncio.wait((task, failure), return_when=asyncio.FIRST_COMPLETED)
    )
    if failure.done():
        raise failure.result()
    return task.result()


async def noop(*args, **kwargs):
    pass


async def restore(initial, data, state, ctx, config_key, convert=userdata):
    saved = state["userdata"]
    if saved is not None and data is None:
        raise Unsupported("Missing userdata initializer")
    legacy = "mapping_order" not in state.get("chat_ctx", {})
    if isinstance(convert, Codec):
        convert.legacy = legacy
    data = convert(data, saved)
    if json.dumps(convert(data), sort_keys=legacy) != json.dumps(
        saved, sort_keys=legacy
    ):
        raise Unsupported("Rebuilt userdata does not match the signed state")
    agent = initial
    context = state["chat_ctx"]
    if "userdata_tag" in context:
        restore_model_fields(data, config_key, context)
    if "current" not in context:
        raise Unsupported("State predates agent bindings. Start a new conversation.")
    current = context["current"]
    if current["bindings"] is not None:
        module, symbol = state["agent"].split(":")
        cls = vars(importlib.import_module(module)).get(symbol)
        if not inspect.isclass(cls) or not issubclass(cls, agents.Agent):
            raise Unsupported("Handoff needs an importable Agent class")
        kwargs = {}
        for key, source in current["bindings"].items():
            if source == "job":
                kwargs[key] = ctx
            elif source == "userdata":
                kwargs[key] = data
            elif source == "field":
                kwargs[key] = (
                    data[key] if isinstance(data, dict) else getattr(data, key)
                )
            else:
                raise Unsupported("Unknown handoff binding")
        agent = cls(**kwargs)
    if name(agent) != state["agent"] or agent.id != current["id"]:
        raise Unsupported("Rebuilt agent identity differs from signed state")
    if agent_tag(agent, config_key, data, convert) != current.get("config"):
        raise Unsupported("Rebuilt agent settings differ from signed state")
    if isinstance(convert, Codec) and convert.has_agent:
        before = json.dumps(convert(data))
        convert(data, current["data"], agent=agent)
        if (
            json.dumps(convert(data)) != before
            or agent_tag(agent, config_key, data, convert) != current["config"]
        ):
            raise Unsupported("Agent codec changed userdata or constructor settings")
    available = {tool.id: tool for tool in agent.tools}
    if len(available) != len(agent.tools):
        raise Unsupported("Duplicate agent tool IDs")
    if list(available) != current["tools"]:
        from .state import rebuild_tool

        for tool_id in current["tools"]:
            if tool_id not in available:
                available[tool_id] = rebuild_tool(convert, agent, tool_id)
        await agent.update_tools([available[key] for key in current["tools"]])
    if (
        "tool_contract" in current
        and tool_contract(agent, config_key) != current["tool_contract"]
    ):
        raise Unsupported("Rebuilt tool contract differs from signed state")
    if "session_items" not in context:
        raise Unsupported(
            "State predates session history support. Start a new conversation."
        )
    active = llm.ChatContext.from_dict({"items": context["items"]})
    rows = context["session_items"]
    distinct = iter(
        llm.ChatContext.from_dict(
            {"items": [row for row in rows if type(row) is not int]}
        ).items
    )
    history = [
        active.items[row] if type(row) is int else next(distinct) for row in rows
    ]
    instructions = state["instructions"]
    await agent.update_instructions(
        llm.chat_context.Instructions(**instructions)
        if isinstance(instructions, dict)
        else instructions
    )
    return agent, data, active, history


class RequireModel(llm.LLM):
    """A custom llm_node may implement every reply without calling a model."""

    def chat(self, **kwargs):
        raise Unsupported("Configure credentials for the worker's inference model")


class Media:
    """Accept unused voice construction without loading a speech model."""

    def __init__(self, *args, **kwargs):
        pass

    @classmethod
    def from_model_string(cls, *args, **kwargs):
        return cls()

    @classmethod
    def load(cls, *args, **kwargs):
        return cls()


async def open_worker(
    file,
    request,
    prior,
    model_factory,
    config_key,
    codec=None,
    unavailable=(),
    *,
    allow_pending=False,
):
    # These bindings exist only inside this single-request child process.
    os.environ["LIVETXT_REQUEST_ID"] = request["id"]
    os.environ["LIVETXT_CHANNEL"] = "text"
    event_fd = os.environ.pop("LIVETXT_EVENTS_FD", None)
    stream = os.fdopen(int(event_fd), "w", buffering=1) if event_fd else None
    policy = {}
    if isinstance(unavailable, dict):
        policy = unavailable["policy"]
        unavailable = unavailable["deferred"]
    omitted = set(policy.get("omit", ()))
    guidance = policy.get("guidance", "")

    routes = policy.get("escalate", {})

    def escalation(source):
        @llm.function_tool(name="request_" + source)
        async def request():
            """Request human follow-up through the caller. No live transfer takes place."""
            return "Human follow-up requested. No live transfer took place."

        return request

    def visible(tools):
        if any(t.id in {"request_" + k for k in routes} for t in tools):
            raise Unsupported("Escalation tool ID collision")
        return [t for t in tools if t.id not in omitted]

    if omitted:
        original_update = agents.Agent.update_tools

        async def filter_update(agent, tools):
            return await original_update(agent, visible(tools))

        agents.Agent.update_tools = filter_update
    from livekit.agents.beta.workflows import WarmTransferTask

    def refuse_transfer(*args, **kwargs):
        errors.append("WarmTransferTask requires a live room")
        raise Unsupported(errors[-1])

    WarmTransferTask.__new__ = staticmethod(refuse_transfer)
    captured = []
    sessions = []
    handles = []
    errors = []
    watchers = []
    failure = _startup_failure.get()
    booting = True
    verify_startup = None

    class Unavailable:
        def __getattr__(self, operation):
            reason = "SIP, room control and recording require a live room: " + operation
            errors.append(reason)
            raise Unsupported(reason)

    class TextSession(agents.AgentSession[TypeVar("T")]):
        def __init__(self, **kwargs):
            if any(k in kwargs for k in ("tts", "stt", "vad")):
                warnings.warn(
                    "Text mode ignores speech configuration. No audio input or synthesis is available.",
                    stacklevel=2,
                )
            for key in (
                "stt",
                "tts",
                "vad",
                "turn_detection",
                "turn_handling",
                "stt_context_options",
                "expressive",
            ):
                kwargs.pop(key, None)
            if omitted and kwargs.get("tools"):
                kwargs["tools"] = visible(kwargs["tools"])
            if routes:
                kwargs["tools"] = [
                    *(kwargs.get("tools") or []),
                    *(escalation(k) for k in routes),
                ]
            model = kwargs.get("llm")
            if isinstance(model, (str, llm.RealtimeModel, llm.DuplexModel)):
                require_text(model)
            self.unconfigured = (
                isinstance(model, str)
                and not model_factory
                and not os.getenv("LIVEKIT_API_KEY")
            )
            if self.unconfigured:
                kwargs["llm"] = RequireModel()
            super().__init__(turn_handling={"turn_detection": None}, **kwargs)
            self.provider_failed = False
            self.on("error", self.observe_error)
            if unavailable:
                self.on("function_tools_executed", self.observe_transfer)

        def observe_transfer(self, event):
            if any(call.name in unavailable for call in event.function_calls):
                errors.append("WarmTransferTask requires a live room")

        def observe_error(self, event):
            if getattr(event.error, "recoverable", False) is not True:
                self.provider_failed = True

        def emit(self, event, arg):
            if (
                prior
                and booting
                and event == "conversation_item_added"
                and arg.item.type == "agent_handoff"
                and arg.item.old_agent_id is None
            ):
                return  # The SDK announces the restored agent as a new session.
            if stream and event in {
                "conversation_item_added",
                "function_tools_executed",
            }:
                from .state import events

                if event == "conversation_item_added":
                    items = [arg.item]
                else:
                    items = [
                        *arg.function_calls,
                        *(
                            item
                            for item in arg.function_call_outputs
                            if item is not None
                        ),
                    ]
                for item in events(items, policy):
                    if item.get("role") != "user":
                        print(json.dumps(item), file=stream)
            super().emit(event, arg)

        async def _update_activity(self, agent, **kw):
            if routes:
                visible(agent.tools)
            if omitted and any(t.id in omitted for t in agent.tools):
                await agent.update_tools(visible(agent.tools))
            if guidance:
                instructions = agent.instructions
                common = (
                    instructions
                    if isinstance(instructions, str)
                    else instructions.common
                )
                if not common.endswith("\n\n" + guidance):
                    common += "\n\n" + guidance
                    await agent.update_instructions(
                        common
                        if isinstance(instructions, str)
                        else llm.chat_context.Instructions(
                            common,
                            audio=instructions.audio,
                            text=instructions.text,
                            dynamic=instructions.dynamic,
                        )
                    )
            if isinstance(agent.llm, (llm.RealtimeModel, llm.DuplexModel)):
                require_text(agent.llm)
            if (
                self.unconfigured
                and type(agent).llm_node is agents.Agent.llm_node
                and agent.llm is agents.NOT_GIVEN
            ):
                raise Unsupported(
                    "Configure LiveKit inference credentials for the worker's model"
                )
            if id(agent) not in self.text_agents:
                self.text_agents[id(agent)] = (
                    agent,
                    agent_tag(agent, config_key, data_of(self), self.text_userdata),
                    {tool.id: tool for tool in agent.tools},
                )
            agent._stt = agent._tts = agent._vad = agents.NOT_GIVEN
            return await super()._update_activity(agent, **kw)

        def check_boundary(self):
            if errors:
                raise Unsupported(errors[0])
            if self.provider_failed:
                raise RuntimeError("Unrecoverable SDK error")
            # A nested task can switch agents while its parent speech is pending.
            if any(s.active and not s.until.done() for s in self._run_suspensions):
                if allow_pending:
                    return True
                raise Unsupported(
                    "A suspended AgentTask needs a live session across messages"
                )
            if isinstance(self.current_agent, agents.AgentTask):
                raise Unsupported(
                    "A standalone AgentTask cannot resume as a text agent"
                )

        async def start(self, agent, **options):
            nonlocal verify_startup
            if errors:
                raise Unsupported(errors[0])
            record = options.get("record", False)
            if record is not False and record is not agents.NOT_GIVEN:
                errors.append("Recording requires a live room")
                raise Unsupported(errors[-1])
            if sessions:
                raise Unsupported("Expected exactly one AgentSession")
            sessions.append(self)
            self.text_entry, self.text_job = agent, ctx
            self.text_agents, self.text_key = {}, config_key
            self.text_userdata = Codec(codec) if codec is not None else userdata
            self.text_resources = resources(data_of(self)) if codec is None else None
            if prior:
                try:
                    agent, self.userdata, active, history = await restore(
                        agent, data_of(self), prior, ctx, config_key, self.text_userdata
                    )
                except (KeyError, ValueError, TypeError, ImportError) as exc:
                    raise Unsupported(
                        "Cannot restore agent or userdata from state"
                    ) from exc
                enter = agent.on_enter
                agent.on_enter = noop
            result = await super().start(agent=agent, capture_run=True, record=False)
            if result is not None:
                await result
            self.check_boundary()
            if prior:
                agent.on_enter = enter
                # Replace the fresh startup handoff/config on both public contexts.
                await agent.update_chat_ctx(
                    active, exclude_invalid_function_calls=False
                )
                # The SDK renders instructions again on update, recreating
                # dynamic messages with a new timestamp. Resume the saved items.
                if agent.chat_ctx.items != active.items:
                    agent._chat_ctx.items[:] = active.items
                self.history.items[:] = history
                self.text_defaults = prior["chat_ctx"].get("defaults")
                verify_startup = startup_guard(self)
            return result if options.get("capture_run") else None

        def run(self, **kwargs):
            if prior and booting:
                errors.append("Entrypoint cannot start a second run while restoring")
                raise Unsupported(errors[-1])
            return super().run(**kwargs)

        def update_agent(self, agent):
            if prior and booting:
                errors.append(
                    "Entrypoint cannot switch the restored agent during startup"
                )
                raise Unsupported(errors[-1])
            return super().update_agent(agent)

        def _speech(self, method, *args, **kwargs):
            if prior and booting:
                done = asyncio.get_running_loop().create_future()
                done.set_result(None)
                return done
            handle = method(*args, **kwargs)
            handles.append(handle)
            return handle

        def say(self, *args, **kwargs):
            audio = kwargs.get("audio")
            if audio is not None and audio is not agents.NOT_GIVEN:
                errors.append("Audio output requires a live room")
                raise Unsupported(errors[-1])
            return self._speech(super().say, *args, **kwargs)

        async def watch_reply(self, run):
            try:
                await run
                self.check_boundary()
            except Exception as exc:
                if not failure.done():
                    failure.set_result(exc)

        def generate_reply(self, **kwargs):
            # Entrypoint replies after start() have no enclosing SDK run.
            # Their parent SpeechHandle alone never resolves at suspension.
            run = self._global_run_state
            if booting and not prior and (run is None or run.done()):
                self._global_run_state = agents.RunResult(
                    output_type=None, session=self
                )
                watchers.append(
                    asyncio.create_task(self.watch_reply(self._global_run_state))
                )
            return self._speech(super().generate_reply, **kwargs)

    def refuse_voice(cls, *args, **kwargs):
        errors.append("Realtime model unavailable in text mode. Select a text LLM.")
        raise Unsupported(errors[-1])

    # Reject inherited constructors before plugin credential or network setup.
    llm.RealtimeModel.__new__ = llm.DuplexModel.__new__ = staticmethod(refuse_voice)

    def require_text(model):
        if isinstance(model, (llm.RealtimeModel, llm.DuplexModel)) or voice_model(
            model
        ):
            reason = (
                "Realtime, duplex or translation model detected. Select a text LLM."
            )
            errors.append(reason)
            raise Unsupported(reason)

    resolve = agents.inference.llm_from_model_string
    if model_factory:
        factory = (
            model_factory
            if callable(model_factory)
            else runpy.run_path(model_factory)["create_model"]
        )

        class BoundLLM(agents.inference.LLM):
            def __new__(cls, *args, **kwargs):
                model = args[0] if args else kwargs.get("model")
                if isinstance(model, str):
                    require_text(model)
                return factory(*args, **kwargs)

        agents.inference.LLM = BoundLLM

    def resolve_text(model):
        require_text(model)
        if model_factory:
            return agents.inference.LLM.from_model_string(model)
        return resolve(model)

    agents.inference.llm_from_model_string = resolve_text
    agents.AgentSession = agents.voice.AgentSession = (
        agents.voice.agent_session.AgentSession
    ) = TextSession
    agents.cli.run_app = lambda server, **kw: captured.append(server)
    agents.inference.STT = agents.inference.TTS = agents.inference.TurnDetector = Media

    def refuse_background(cls, *args, **kwargs):
        errors.append("Background audio requires a live room")
        raise Unsupported(errors[-1])

    # Stop before the SDK constructor allocates an RTC audio source. This also
    # covers imports of the class from its defining module.
    agents.BackgroundAudioPlayer.__new__ = staticmethod(refuse_background)

    def guard_stream(prop, kind):
        def attach(device, stream):
            if stream is not None:
                errors.append(f"{kind} requires a live room")
                raise Unsupported(errors[-1])
            prop.fset(device, stream)

        return prop.setter(attach)

    from livekit.agents.voice import io

    for device in (io.AgentInput, io.AgentOutput):
        device.audio = guard_stream(device.audio, "Audio")
        device.video = guard_stream(device.video, "Video")

    def speech_adapter(adapter, field):
        class SpeechAdapter(adapter):
            def __new__(cls, *args, **kwargs):
                models = args[0] if args else kwargs.get(field, ())
                if isinstance(models, (list, tuple)) and any(
                    isinstance(m, Media) for m in models
                ):
                    warnings.warn(
                        f"Text mode ignores {field} fallback configuration.",
                        stacklevel=2,
                    )
                    return Media()
                return super().__new__(cls)

        return SpeechAdapter

    agents.stt.FallbackAdapter = speech_adapter(agents.stt.FallbackAdapter, "stt")
    agents.tts.FallbackAdapter = speech_adapter(agents.tts.FallbackAdapter, "tts")
    ctx = None

    def current_job(*, required=True):
        if ctx is None and required:
            raise RuntimeError("No active job")
        return ctx

    agents.get_job_context = agents.job.get_job_context = current_job
    if importlib.util.find_spec("livekit.plugins") is None:
        # The base SDK has no plugins namespace until the first plugin is installed.
        import livekit

        plugins = ModuleType("livekit.plugins")
        plugins.__path__ = []
        sys.modules[plugins.__name__] = livekit.plugins = plugins
    else:
        from livekit import plugins
    if importlib.util.find_spec("livekit.plugins.ai_coustics") is None:
        plugins.ai_coustics = NS(
            audio_enhancement=Media, EnhancerModel=NS(QUAIL_VF_S="")
        )
    for plugin in ("deepgram", "silero", "cartesia", "noise_cancellation"):
        if importlib.util.find_spec("livekit.plugins." + plugin) is None:
            setattr(
                plugins, plugin, NS(STT=Media, VAD=Media, TTS=Media, BVCTelephony=Media)
            )
    from .check import package_parts

    parts = package_parts(file.parent)
    if parts:
        sys.path.insert(0, str(file.parents[len(parts)]))
    sys.path.insert(0, str(file.parent))
    # Retain the worker module for restoring top-level agent classes.
    selected = policy.get("factory")
    module_name = "_livetxt_worker" if selected else "__main__"
    app = sys.modules[module_name] = ModuleType(module_name)
    app.__file__ = str(file)
    app.__package__ = ".".join(parts) or None
    sys.argv[:] = [str(file)]
    code = compile(file.read_bytes(), str(file), "exec")
    exec(code, vars(app))
    proc = NS(userdata={})
    if not selected:
        if len(captured) != 1:
            raise Unsupported("Expected one cli.run_app registration")
        server = captured[0]
        entry = getattr(server, "_entrypoint_fnc", None) or getattr(
            server, "entrypoint_fnc", None
        )
        if entry is None:
            raise Unsupported("Missing LiveKit entrypoint")
        prewarm = getattr(server, "setup_fnc", None) or getattr(
            server, "prewarm_fnc", None
        )
        if prewarm:
            prewarm(proc)
    metadata = json.dumps(request.get("metadata", {}))
    sender = NS(
        identity=request.get("from") or request["conversation"],
        kind=rtc.ParticipantKind.PARTICIPANT_KIND_STANDARD,
        attributes={},
    )

    async def set_attributes(attrs):
        warnings.warn(
            "Local participant attributes are turn-local in text mode.", stacklevel=2
        )
        for key, value in attrs.items():
            if value:
                local.attributes[key] = value
            else:
                local.attributes.pop(key, None)

    async def perform_rpc(*args, **kwargs):
        raise Unsupported("Participant RPC requires a live room")

    local = NS(
        kind=rtc.ParticipantKind.PARTICIPANT_KIND_AGENT,
        perform_rpc=perform_rpc,
        attributes={},
        set_attributes=set_attributes,
        register_rpc_method=lambda *a, **k: lambda fn: fn,
    )
    room = NS(
        isconnected=lambda: False,
        sid="",
        name=request["conversation"],
        metadata=metadata,
        local_participant=local,
        remote_participants={sender.identity: sender},
        on=lambda *a: lambda fn: fn,
    )

    async def participant(*args, **kwargs):
        return sender

    ctx = NS(
        # SDK inference would otherwise send the caller's arbitrary Unicode
        # request ID as an HTTP header. Keep job.id intact for application tools.
        inference_headers={
            "X-LiveKit-Job-ID": hmac.digest(
                config_key, b"inference:" + request["id"].encode(), "sha256"
            ).hex()
        },
        _telemetry_state=None,
        _redaction_enabled=True,
        log_context_fields={},
        room=room,
        api=Unavailable(),
        job=NS(metadata=metadata, room=room, id=request["id"]),
        proc=proc,
        connect=noop,
        wait_for_participant=participant,
        simulation_context=lambda: None,
        add_shutdown_callback=lambda fn: None,
    )
    if selected:
        from .factory import start_agent

        await start_agent(vars(app).get(selected), ctx, probe=bool(model_factory))
    else:
        await entry(ctx)
    if errors:
        raise Unsupported(errors[0])
    if not sessions:
        raise Unsupported("Entrypoint did not start an AgentSession")
    if not sessions[0].check_boundary():
        for handle in handles:
            await handle
        for watcher in watchers:
            await watcher
    session = sessions[0]
    session.check_boundary()
    if prior:
        if verify_startup is None:
            raise Unsupported("Entrypoint did not finish restoring the session")
        verify_startup()
    else:
        session.text_defaults = defaults_tag(data_of(session), config_key)
    booting = False
    session.text_handles = handles
    return session


def smoke_model(*args, **kwargs):
    """Emit one deterministic text chunk for the standalone migration check."""

    return local_model(lambda ctx: "Ready.")


def local_model(decide):
    from uuid import uuid4

    class Local(llm.LLM):
        def chat(self, *, chat_ctx, tools=None, **options):
            return Stream(
                self,
                chat_ctx=chat_ctx,
                tools=tools or [],
                conn_options=options.get("conn_options", agents.APIConnectOptions()),
            )

    class Stream(llm.LLMStream):
        async def _run(self):
            choice = decide(self.chat_ctx)
            if isinstance(choice, str):
                delta = llm.ChoiceDelta(role="assistant", content=choice)
            elif isinstance(choice, llm.FunctionToolCall):
                delta = llm.ChoiceDelta(role="assistant", tool_calls=[choice])
            else:
                raise TypeError("Return text or a tool_call from the scripted model")
            self._event_ch.send_nowait(llm.ChatChunk(id=uuid4().hex, delta=delta))

    return Local()
