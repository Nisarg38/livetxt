from dataclasses import asdict, is_dataclass, fields
from importlib.util import resolve_name
from enum import Enum, Flag
import typing
import types
import sys
from types import ModuleType
from urllib.parse import urlsplit, parse_qs


import builtins
import hashlib
import hmac
import inspect
import json
from types import SimpleNamespace as NS
from workers import WorkerEntrypoint, Response, fetch


# Set by the generated bundle before this module body.
DEV: bool
REVISION: str
PROGRAMS: dict
# A seeded first-turn retry can carry two signed states.
REQUEST_LIMIT = 1_100_000 if "SESSION_SQLITE" in globals() else 600_000


class Options(NS):
    def __init__(self, *args, **kw):
        super().__init__(**kw)
        if args:
            self.args = args

    @classmethod
    def __class_getitem__(cls, item):
        return cls


class ToolFlag(Flag):
    NONE = 0
    IGNORE_ON_ENTER = 1
    CANCELLABLE = 2


def function_tool(
    fn=None, *, name=None, description=None, raw_schema=None, flags=ToolFlag.NONE
):
    def decorate(f):
        # A registration owns its metadata, even when the callable is shared.
        if inspect.ismethod(f):
            return types.MethodType(decorate(f.__func__), f.__self__)
        if inspect.isfunction(f):
            original = f
            f = types.FunctionType(
                original.__code__,
                original.__globals__,
                original.__name__,
                original.__defaults__,
                original.__closure__,
            )
            f.__annotations__ = original.__annotations__
            f.__kwdefaults__ = original.__kwdefaults__
            f.__qualname__ = original.__qualname__
            f.__dict__.update(vars(original))
        if raw_schema:
            f.raw_schema = raw_schema
        f.tool_name = name or (raw_schema or {}).get("name") or f.__name__
        f.id = f.tool_name
        f.flags = flags
        f.description = description or inspect.getdoc(f) or ""
        return f

    return decorate(fn) if fn else decorate


def provider_config(env):
    """Only server bindings can select a provider. Never forward a default API key."""
    base = getattr(env, "LIVETXT_BASE_URL", "")
    if not base:
        return None
    base = base.rstrip("/")
    parts = urlsplit(base)
    local = parts.hostname in ("127.0.0.1", "localhost", "::1")
    if (
        not parts.hostname
        or parts.username is not None
        or parts.password is not None
        or parts.query
        or parts.fragment
        or any(c.isspace() or c == "\\" for c in base)
        or (parts.scheme != "https" and not (local and parts.scheme == "http"))
    ):
        raise Failure("Provider URL requires HTTPS or loopback HTTP", 503)
    model = getattr(env, "LIVETXT_MODEL", None)
    key = getattr(env, "LIVETXT_PROVIDER_KEY", None)
    if not model or (not local and not key):
        raise Failure(
            "Configure LIVETXT_MODEL and a dedicated LIVETXT_PROVIDER_KEY", 503
        )
    return base, model, key or "local"


class NotGiven:
    __slots__ = ()

    def __bool__(self):
        return False

    def __repr__(self):
        return "NOT_GIVEN"


NOT_GIVEN = NotGiven()
NotGivenOr = typing.Union[typing.TypeVar("T"), NotGiven]


class ToolType(type):
    def __instancecheck__(cls, obj):
        return (
            hasattr(obj, "tool_name")
            and bool(getattr(obj, "raw_schema", None)) == cls.raw
        )


class FunctionTool(metaclass=ToolType):
    raw = False

    @classmethod
    def __class_getitem__(cls, item):
        return cls


class RawFunctionTool(FunctionTool):
    raw = True


def parse_call(name, arguments):
    if not isinstance(name, str) or not name:
        raise Failure("Invalid provider tool name", 502)
    try:
        args = json.loads(arguments or "{}")
        encode(args)
    except (TypeError, ValueError):
        args = None
    return dict(name=name, args=args)


class DefaultModel:
    def __init__(self, agent, chat_ctx, tools, tool_choice=None):
        self.tool_choice = tool_choice
        self.agent, self.chat_ctx, self.tools = agent, chat_ctx, tools

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass

    async def __aiter__(self):
        turn = self.agent.session.turn
        frame = await turn.infer(
            self.agent,
            {t.tool_name: t for t in self.tools},
            None,
            context=self.chat_ctx,
            tool_choice=self.tool_choice,
        )
        delta = Options(content=None, tool_calls=[])
        if isinstance(frame, str):
            delta.content = frame
        else:
            delta.content = frame.get("content")
            delta.tool_calls = [
                Options(
                    name=call["name"],
                    arguments=encode(call["args"]),
                    call_id=turn.call_id() + str(index),
                )
                for index, call in enumerate(frame.get("calls", [frame]))
            ]
        yield Options(id=turn.call_id(), delta=delta)


class Agent(Options):
    default = NS(
        llm_node=lambda agent, chat_ctx, tools, model_settings: DefaultModel(
            agent, chat_ctx, tools, getattr(model_settings, "tool_choice", None)
        )
    )

    def __init__(self, *, instructions, tools=(), **kw):
        super().__init__(
            instructions=getattr(instructions, "text", instructions),
            **{k: v for k, v in kw.items() if v is not NOT_GIVEN},
        )
        self.tools = list(tools or ())
        for key in dir(type(self)):
            if hasattr(getattr(type(self), key), "tool_name"):
                self.tools.append(getattr(self, key))
        if getattr(self, "chat_ctx", None) is not None:
            self.chat_ctx = self.chat_ctx.copy(tools=self.tools)
        else:
            self.chat_ctx = History()

    @property
    def llm(self):
        return vars(self).get(
            "llm", getattr(getattr(self, "session", None), "llm", None)
        )

    @llm.setter
    def llm(self, model):
        vars(self)["llm"] = model

    async def update_instructions(self, instructions):
        self.instructions = instructions

    async def update_tools(self, tools):
        if not getattr(self, "session", None):
            self.tools = list(tools or ())
            return
        self.tools = await session_tools(
            self.session.turn,
            tools or (),
            function_tool,
            ToolError,
            existing=getattr(self.session, "tools", ()) or (),
        )

    async def update_chat_ctx(self, chat_ctx, **kw):
        self.chat_ctx = chat_ctx.copy(tools=self.tools)

    async def on_enter(self):
        pass

    async def on_exit(self):
        pass

    async def on_user_turn_completed(self, turn_ctx, new_message):
        pass


class CloseReason(str, Enum):
    USER_INITIATED = "user_initiated"
    ERROR = "error"
    JOB_SHUTDOWN = "job_shutdown"
    PARTICIPANT_DISCONNECTED = "participant_disconnected"
    TASK_COMPLETED = "task_completed"


class Toolset:
    class ToolCalledEvent(Options):
        pass

    class ToolCompletedEvent(Options):
        pass


class EndCallTool(Toolset):
    @property
    def tools(self):
        return [self]

    id = "end_call"
    tool_name = "end_call"
    # LiveKit Agents 1.8.11 beta/tools/end_call.py, Apache-2.0 (see NOTICE).
    description = """
Ends the current call and disconnects immediately.

Call when:
- The user clearly indicates they are done (e.g., “that’s all, bye”).

Do not call when:
- The user asks to pause, hold, or transfer.
- Intent is unclear.

This is the final action the agent can take.
Once called, no further interaction is possible with the user.
Don't generate any other text or response when the tool is called.
"""

    def __init__(
        self,
        *,
        extra_description="",
        delete_room=True,
        end_instructions="say goodbye to the user",
        ignore_on_enter=False,
        on_tool_called=None,
        on_tool_completed=None,
    ):
        self.extra_description = extra_description
        self.delete_room = delete_room
        self.end_instructions = end_instructions
        self.flags = ToolFlag.IGNORE_ON_ENTER if ignore_on_enter else ToolFlag.NONE
        self.on_tool_called = on_tool_called
        self.on_tool_completed = on_tool_completed
        self.description += "\n" + extra_description

    async def __call__(self, ctx):
        turn = ctx.session.turn
        turn.begin_text_close()
        try:
            if self.on_tool_called:
                await self.on_tool_called(
                    Toolset.ToolCalledEvent(ctx=ctx, arguments={})
                )
            event = Toolset.ToolCompletedEvent(ctx=ctx, output=self.end_instructions)
            if self.on_tool_completed:
                await self.on_tool_completed(event)
            return turn.finish_close_tool(event.output, Agent)
        except Failure as exc:
            turn.reject(exc)
        except Exception:
            turn.reject(Failure("EndCallTool callback failed", 409))


class Server(Options):
    def rtc_session(self, fn=None, **kw):
        def register(f):
            if hasattr(self, "entrypoint_fnc"):
                raise Failure("Only one RTC entrypoint per AgentServer is supported")
            self.entrypoint_fnc = f
            return f

        return register(fn) if fn is not None else register


class Failure(Exception):
    def __init__(self, message, status=422):
        self.status = status
        super().__init__(message)


class HTTPToolFailure(Failure):
    """A tool may handle an upstream status without losing the current turn."""


class StopResponse(Exception):
    pass


class ToolError(Exception):
    pass


def encode(obj):
    return json.dumps(obj, sort_keys=True, allow_nan=False, separators=(",", ":"))


def digest(value):
    return hashlib.sha256(encode(value).encode()).hexdigest()


async def resolve(value):
    return await value if inspect.isawaitable(value) else value


class Message(Options):
    type = "message"

    def __init__(self, role, content, **extra):
        if extra.pop("type", "message") != "message":
            raise Failure("Invalid chat message type")
        super().__init__(
            type="message",
            role=role,
            content=[content] if isinstance(content, str) else content,
            **extra,
        )

    @property
    def text_content(self):
        return "\n".join(x for x in self.content if isinstance(x, str))


class History:
    def __init__(self, items=None):
        self.items = items or []

    def get_by_id(self, item_id):
        return next(
            (item for item in self.items if getattr(item, "id", None) == item_id), None
        )

    async def _summarize(self, llm_v, keep_last_turns=0):
        if keep_last_turns:
            raise Failure("Partial context summaries unsupported")
        if not self.items:
            return self
        context = self.copy(exclude_instructions=True)
        context.items.insert(
            0,
            Message(
                "system",
                "Summarize the conversation faithfully. Preserve decisions and facts, including information from tools.",
            ),
        )
        async with llm_v.chat(chat_ctx=context) as stream:
            summary = "".join(
                [chunk.delta.content or "" async for chunk in stream if chunk.delta]
            ).strip()
        if not summary:
            raise Failure("Empty workflow summary", 502)
        result = History()
        result.add_message(role="assistant", content=summary)
        return result

    def messages(self):
        return [item for item in self.items if item.type == "message"]

    def index_by_id(self, item_id):
        return next(
            (
                i
                for i, item in enumerate(self.items)
                if getattr(item, "id", None) == item_id
            ),
            None,
        )

    def insert(self, item):
        for value in item if isinstance(item, (list, tuple)) else [item]:
            at = getattr(value, "created_at", None)
            index = len(self.items)
            if at is not None:
                while index and getattr(self.items[index - 1], "created_at", at) > at:
                    index -= 1
            self.items.insert(index, value)

    def merge(self, other_chat_ctx, **filters):
        for item in other_chat_ctx.copy(**filters).items:
            if not getattr(item, "id", None) or self.index_by_id(item.id) is None:
                self.insert(item)
        return self

    def truncate(self, *, max_items):
        if max_items < 0:
            raise ValueError("max_items must be non-negative")
        if len(self.items) <= max_items:
            return self
        lead = []
        for item in self.items[:2]:
            if getattr(item, "role", None) not in ("system", "developer"):
                break
            lead.append(item)
        tail = self.items[len(lead) :][-max_items:] if max_items else []
        while tail and tail[0].type in ("function_call", "function_call_output"):
            tail.pop(0)
        self.items[:] = lead + tail
        return self

    def add_message(self, **kw):
        if "id" not in kw:
            index = len(self.items)
            while self.get_by_id(f"msg_{index}") is not None:
                index += 1
            kw["id"] = f"msg_{index}"
        item = Message(**kw)
        self.insert(item)
        return item

    def to_dict(self, **kw):
        return {"items": [vars(i) for i in self.items]}

    @classmethod
    def from_dict(cls, data):
        def load(type, **kw):
            return Message(**kw) if type == "message" else Options(type=type, **kw)

        return cls([load(**i) for i in data["items"]])

    @classmethod
    def empty(cls):
        return cls()

    def copy(
        self,
        *,
        exclude_function_call=False,
        exclude_instructions=False,
        exclude_empty_message=False,
        exclude_handoff=False,
        exclude_config_update=False,
        tools=None,
    ):
        names = {
            t if isinstance(t, str) else t.tool_name
            for t in tools or []
            if not isinstance(t, MCPToolset)
        }

        def include(i):
            if i.type in ("function_call", "function_call_output"):
                return not exclude_function_call and (tools is None or i.name in names)
            if i.type == "message":
                return not (
                    (exclude_instructions and i.role in ("system", "developer"))
                    or (exclude_empty_message and not i.content)
                )
            return not (
                (exclude_handoff and i.type == "agent_handoff")
                or (exclude_config_update and i.type == "agent_config_update")
            )

        import copy

        kept = []
        for index, item in enumerate(self.items):
            if not include(item):
                continue
            fields = copy.deepcopy(vars(item))
            if fields.get("mixed"):
                following = (
                    self.items[index + 1] if index + 1 < len(self.items) else None
                )
                if (
                    not following
                    or following.type != "function_call"
                    or not include(following)
                ):
                    fields.pop("mixed")
            kept.append(fields)
        return self.from_dict({"items": kept})


class Handle:
    def __init__(self, work):
        self.work = work
        self.done = self.interrupted = False

    def interrupt(self):
        self.interrupted = True

    async def wait_for_playout(self):
        if not self.done and not self.interrupted:
            self.done = True
            await self.work()
        return self

    def __await__(self):
        return self.wait_for_playout().__await__()


class RunContext(Options):
    @property
    def userdata(self):
        return self.session.userdata

    async def wait_for_playout(self):
        return None


class EventEmitter(Options):
    def on(self, event, callback=None):
        def register(fn):
            self.__dict__.setdefault("_handlers", {}).setdefault(event, []).append(fn)
            return fn

        return register(callback) if callback else register

    def once(self, event, callback=None):
        def register(fn):
            def invoke(*args):
                self._handlers[event].remove(invoke)
                return fn(*args)

            self.on(event, invoke)
            return fn

        return register(callback) if callback else register

    async def emit(self, kind, **kw):
        for f in list(getattr(self, "_handlers", {}).get(kind, [])):
            await resolve(f(Options(type=kind, **kw)))


class SessionBase(EventEmitter):
    def __init__(self, *, userdata=None, llm=None, max_tool_steps=5, **kw):
        super().__init__(
            userdata=userdata,
            llm=self.turn.text_model(model=llm) if isinstance(llm, str) else llm,
            max_tool_steps=max_tool_steps,
            history=History(),
            pending=[],
            usage={},
            **kw,
        )

    def shutdown(self, *, drain=True, **kwargs):
        if not drain:
            self.abort_generation = True
            self.interrupt()
        self.turn.journal.request["end"] = True

    async def aclose(self):
        self.shutdown()

    async def start(self, agent, **kw):
        turn = self.turn
        if hasattr(turn, "session"):
            raise Failure("Only one session per turn is supported")
        if getattr(self, "tools", None):
            self.tools = await session_tools(turn, self.tools, function_tool, ToolError)
        turn.session = self
        self.participant = await turn.ctx.wait_for_participant()
        if kw.get("room") is turn.ctx.room:
            self.room_io = NS(linked_participant=self.participant)
        if turn.previous:
            # Finish setup on disposable data. Apply the committed graph only
            # after the entrypoint returns, including its post-start assignments.
            self.entry_agent = self.current_agent = agent
            agent.session = self
            if getattr(agent, "chat_ctx", None) is None:
                agent.chat_ctx = History()
        else:
            if getattr(agent, "chat_ctx", None) is not None:
                self.history = agent.chat_ctx.copy()
            await self.activate(agent)
        turn.post_start = True

    async def restore_entry(self):
        turn = self.turn
        agent = self.entry_agent
        del self.entry_agent
        old = turn.previous
        turn.ctx.tagger.tags = set(old["snapshot"].get("tags", []))
        turn.ctx.tagger.outcome_reason = old["snapshot"].get("outcome_reason")
        turn.ctx.room.local_participant.attributes.clear()
        turn.ctx.room.local_participant.attributes.update(old["snapshot"]["attributes"])
        self.history = History.from_dict(old["history"])
        agent, self.userdata = Snapshot(turn, self).restore(old["snapshot"], agent)
        agent.chat_ctx = History.from_dict(old.get("active_history", old["history"]))
        self.current_agent = None
        await self.activate(agent, resume=True)

    async def activate(self, agent, resume=False):
        if realtime_model(agent.llm) or realtime_model(self.llm):
            raise Failure("Realtime model requires a text LLM before activation", 422)
        previous = getattr(self, "current_agent", None)
        if previous and hasattr(previous, "on_exit"):
            await previous.on_exit()
            await self.drain()
        await bind_agent_tools(self.turn, self, agent)
        self.current_agent = agent
        agent.session, agent.chat_ctx = (
            self,
            getattr(agent, "chat_ctx", None) or History(),
        )
        if not resume:
            self.turn.event("agent_changed", agent=type(agent).__name__)
            await self.emit(
                "agent_state_changed", old_state="initializing", new_state="listening"
            )
            if hasattr(agent, "on_enter"):
                self.entering = agent
                try:
                    await agent.on_enter()
                finally:
                    self.entering = None
            await self.drain()

    def update_agent(self, agent):
        if getattr(self.turn, "ending_text", False):
            self.turn.reject(Failure("Cannot hand off during text closure", 409))
        if getattr(self, "in_tool", False):
            self.next_agent = agent
            return Handle(lambda: resolve(None))
        return self.schedule(lambda: self.activate(agent))

    def schedule(self, work):
        async def scheduled():
            self.turn.scheduled_depth += 1
            try:
                await work()
            finally:
                self.turn.scheduled_depth -= 1

        handle = Handle(scheduled)
        if self.turn.booting and self.turn.previous:
            handle.done = True
            return handle
        self.pending.append(handle)
        return handle

    def interrupt(self, **kw):
        for handle in self.pending:
            handle.interrupt()
        self.turn.event("interrupted")
        return Handle(lambda: resolve(None))

    async def drain(self):
        while self.pending:
            await self.pending.pop(0)

    async def append(self, item):
        if not getattr(item, "id", None):
            item.id = "item_" + self.turn.call_id() + "_" + str(len(self.history.items))
        self.history.items.append(item)
        if self.current_agent.chat_ctx is not self.history:
            self.current_agent.chat_ctx.items.append(item)
        await self.emit("conversation_item_added", item=item)

    async def send(self, text, add=True, *, mixed=False):
        if hasattr(text, "__aiter__"):
            text = "".join([part async for part in text])
        if not isinstance(text, str):
            raise Failure("Only text output supported")
        if add:
            msg = Message("assistant", text)
            if mixed:
                msg.mixed = True
            await self.append(msg)
        self.turn.event("message", text=text)

    def say(self, text, *, add_to_chat_ctx=True, **kw):
        return self.schedule(lambda: self.send(text, add_to_chat_ctx))

    def generate_reply(self, *, instructions=None, user_input=None, **kw):
        entering = getattr(self, "entering", None) is self.current_agent
        return self.schedule(
            lambda: self.reply(
                user_input,
                instructions,
                tool_choice=kw.get("tool_choice"),
                allowed=kw.get("tools", NOT_GIVEN),
                entering=entering,
                chat_ctx=kw.get("chat_ctx"),
            )
        )

    async def reply(self, *args, **kwargs):
        await self._reply(*args, **kwargs)
        if hasattr(self, "next_agent") and not getattr(self, "in_tool", False):
            target = self.next_agent
            del self.next_agent
            await self.activate(target)

    async def _reply(
        self,
        text=None,
        instructions=None,
        *,
        budget=None,
        incoming=False,
        allowed=NOT_GIVEN,
        entering=False,
        chat_ctx=None,
        tool_choice=None,
    ):
        transient = (
            chat_ctx.copy()
            if chat_ctx is not None and chat_ctx is not NOT_GIVEN
            else None
        )
        cursor = len(self.current_agent.chat_ctx.items)
        if budget is None:
            budget = self.max_tool_steps
        if text is not None:
            msg = text if isinstance(text, Message) else Message("user", text)
            if not getattr(msg, "id", None):
                msg.id = "msg_" + self.turn.call_id()
            if incoming and hasattr(self.current_agent, "on_user_turn_completed"):
                try:
                    ctx = self.current_agent.chat_ctx.copy()
                    before = ctx.to_dict()
                    await self.current_agent.on_user_turn_completed(ctx, msg)
                    if ctx.to_dict() != before:
                        transient = ctx
                except StopResponse:
                    return
            await self.append(msg)
            if transient is not None:
                transient.items.append(msg)
                cursor = len(self.current_agent.chat_ctx.items)
        for step in range(budget + 1):
            if getattr(self, "abort_generation", False):
                return
            agent = self.current_agent
            if transient is not None:
                transient.items.extend(agent.chat_ctx.items[cursor:])
                cursor = len(self.current_agent.chat_ctx.items)

            def permitted(candidates):
                return {
                    t.tool_name: t
                    for t in candidates
                    if (allowed is NOT_GIVEN or t.tool_name in allowed)
                    and not (
                        entering
                        and getattr(t, "flags", ToolFlag.NONE)
                        & ToolFlag.IGNORE_ON_ENTER
                    )
                }

            tools = permitted([*(getattr(self, "tools", None) or ()), *agent.tools])
            choice = (
                "none"
                if step == budget
                else ((tool_choice or "auto") if step == 0 else "auto")
            )
            resp = None
            if hasattr(agent, "llm_node"):
                context = (transient or agent.chat_ctx).copy()
                context.items.insert(0, Message("system", agent.instructions))
                if instructions:
                    context.add_message(role="system", content=instructions)
                offered = list(tools.values())
                resp = await resolve(
                    agent.llm_node(context, offered, Options(tool_choice=choice))
                )
                if resp is None:
                    return
                if isinstance(resp, DefaultModel):
                    tools = permitted(resp.tools)
                    if choice != "none":
                        choice = resp.tool_choice or choice
                    frame = await self.turn.infer(
                        agent,
                        tools,
                        None,
                        context=resp.chat_ctx,
                        tool_choice=choice,
                    )
                else:
                    frame = await self.turn.collect(resp)
                    tools = permitted(offered)
            else:
                context = None
                if transient is not None:
                    context = transient.copy()
                    context.items.insert(0, Message("system", agent.instructions))
                frame = await self.turn.infer(
                    agent, tools, instructions, context=context, tool_choice=choice
                )
            if frame == "":
                return
            if isinstance(frame, str):
                if not hasattr(agent, "llm_node") or isinstance(resp, DefaultModel):
                    self.turn.event("delta", text=frame)
                await self.send(frame)
                return
            if choice == "none":
                raise Failure("Model ignored tool_choice=none", 502)
            if frame.get("content"):
                self.turn.event("delta", text=frame["content"])
                await self.send(frame["content"], mixed=True)
            calls = frame.get("calls", [frame])
            if not isinstance(calls, list) or not calls or len(calls) > 16:
                raise Failure("Invalid tool batch", 502)
            if getattr(self.turn, "ending_text", False):
                self.turn.reject(Failure("Tool requested after text closure", 409))
            if len(calls) > 1 and any(
                isinstance(c, dict)
                and isinstance(tools.get(c.get("name")), EndCallTool)
                for c in calls
            ):
                self.turn.reject(
                    Failure("EndCallTool must be the only tool in its batch", 409)
                )
            stop = True
            for call in calls:
                if not await self.invoke(call, tools):
                    stop = False
                if hasattr(self, "next_agent"):
                    break
                if agent is not self.current_agent or getattr(
                    self, "abort_generation", False
                ):
                    return
            if stop:
                return
            await self.drain()
        raise Failure("No reply")

    def bind_tool(self, name, args, tools, call_id):
        if name not in tools or not isinstance(args, dict):
            raise Failure("Unknown tool or invalid arguments")
        tool = tools[name]
        params = inspect.signature(tool, eval_str=True).parameters
        injected = {k for k, p in params.items() if is_context(p)}
        if not getattr(tool, "raw_schema", None) and injected.intersection(args):
            raise Failure("Cannot inject RunContext")
        if getattr(tool, "raw_schema", None):
            supplied = {"raw_arguments": args}
        else:
            supplied = args
        converted = {}
        for k, value in supplied.items():
            if k not in params:
                raise Failure("Unexpected tool argument")
            converted[k] = coerce(params[k].annotation, value)
        ctx = RunContext(
            session=self,
            function_call=Options(name=name, call_id=call_id),
            idempotency_key=call_id,
            speech_handle=Options(input_details=Options(modality="text")),
        )
        bound = dict(converted, **dict.fromkeys(injected, ctx))
        try:
            inspect.signature(tool).bind(**bound)
        except TypeError:
            raise Failure("Invalid tool arguments")
        return tool, bound

    async def invoke(self, frame, tools):
        if (
            not isinstance(frame, dict)
            or not isinstance(frame.get("name"), str)
            or "args" not in frame
        ):
            raise Failure("Expected tool name and arguments")
        name, args = frame["name"], frame["args"]
        call_id = self.turn.call_id()
        problem = None
        try:
            tool, bound = self.bind_tool(name, args, tools, call_id)
        except Failure as exc:
            problem = str(exc)
        call = Options(
            type="function_call", name=name, call_id=call_id, arguments=encode(args)
        )
        self.turn.journal.record("tool", [name, args, call_id])
        await self.append(call)
        target = None
        follow_up = False
        error = False
        try:
            if problem:
                raise ToolError(problem)
            previous = getattr(self, "in_tool", False)
            self.in_tool = True
            try:
                result = await resolve(tool(**bound))
            finally:
                self.in_tool = previous
            if (
                isinstance(result, tuple)
                and len(result) == 2
                and isinstance(result[1], Agent)
            ):
                result = result[::-1]
            if isinstance(result, Agent):
                target, result = result, ""
            elif (
                isinstance(result, tuple)
                and len(result) == 2
                and isinstance(result[0], Agent)
            ):
                target, result = result
                follow_up = result is not None
        except StopResponse:
            result = None
        except ToolError as exc:
            result, error = str(exc), True
        except HTTPToolFailure as exc:
            if exc.status == 504 or not hasattr(exc, "response"):
                raise
            result, error = str(exc), True
        except Failure:
            raise
        except Exception:
            result, error = "An internal error occurred while executing the tool.", True
        if isinstance(result, (tuple, set, frozenset)):
            result = list(result)
        if not valid_output(result):
            result, error = "the tool returned an invalid output", True
        output = "" if result is None else str(result)
        item = Options(
            type="function_call_output",
            name=name,
            call_id=call_id,
            output=output,
            is_error=error,
        )
        await self.append(item)
        self.turn.event(
            "tool", name=name, args=args, output=output, call_id=call_id, is_error=error
        )
        await self.emit(
            "function_tools_executed",
            function_calls=[call],
            function_call_outputs=[item],
        )
        if target:
            await self.drain()
            if follow_up:
                await self.reply(budget=0)
            await self.activate(target)
            return True
        return result is None


def valid_output(value):
    scalar = (str, int, float, complex, type(None))
    if isinstance(value, dict):
        return all(isinstance(k, scalar) and valid_output(v) for k, v in value.items())
    if isinstance(value, (list, tuple, set, frozenset)):
        return all(valid_output(v) for v in value)
    return isinstance(value, scalar)


def is_context(p):
    return "RunContext" in str(p.annotation) or (
        p.name in ("context", "ctx") and p.annotation is inspect.Parameter.empty
    )


def arg_schema(t):
    if t is object:
        return {}
    origin, args = typing.get_origin(t), typing.get_args(t)
    if origin is typing.Annotated:
        if any(hasattr(field, "metadata") for field in args[1:]):
            from pydantic import TypeAdapter

            return TypeAdapter(t).json_schema()
        result = arg_schema(args[0])
        for field in args[1:]:
            if getattr(field, "description", None):
                result["description"] = field.description
        return result
    if origin in (types.UnionType, typing.Union):
        return {"anyOf": [arg_schema(a) for a in args]}
    if origin is typing.Literal:
        return {"enum": list(args)}
    if inspect.isclass(t) and issubclass(t, Enum):
        return {"enum": [a.value for a in t]}
    if t in (typing.Any, inspect.Parameter.empty):
        return {}
    if origin is dict:
        return {
            "type": "object",
            "additionalProperties": arg_schema(args[1]) if args else {},
        }
    if origin is list:
        return {"type": "array", "items": arg_schema(args[0]) if args else {}}
    if is_dataclass(t):
        hints = typing.get_type_hints(t, include_extras=True)
        params = inspect.signature(t).parameters
        return dict(
            type="object",
            properties={k: arg_schema(hints[k]) for k in params},
            required=[k for k, p in params.items() if p.default is p.empty],
        )
    if hasattr(t, "model_json_schema"):
        return t.model_json_schema()
    kinds = {
        str: "string",
        int: "integer",
        float: "number",
        bool: "boolean",
        type(None): "null",
        dict: "object",
        list: "array",
    }
    if t not in kinds:
        raise Failure(f"Unsupported tool annotation {t}")
    return {"type": kinds[t]}


def coerce(t, value):
    if t is object:
        return value
    origin, args = typing.get_origin(t), typing.get_args(t)
    if origin is typing.Annotated:
        if any(hasattr(field, "metadata") for field in args[1:]):
            from pydantic import TypeAdapter

            try:
                return TypeAdapter(t).validate_python(value)
            except ValueError:
                raise Failure("Tool argument violates constraints") from None
        return coerce(args[0], value)
    if origin in (types.UnionType, typing.Union):
        for a in args:
            try:
                return coerce(a, value)
            except Failure:
                pass
    elif origin is typing.Literal:
        if any(type(value) is type(a) and value == a for a in args):
            return value
    elif inspect.isclass(t) and issubclass(t, Enum):
        try:
            return t(value)
        except ValueError:
            pass
    elif origin is dict and isinstance(value, dict):
        return (
            {coerce(args[0], k): coerce(args[1], v) for k, v in value.items()}
            if args
            else value
        )
    elif origin is list and isinstance(value, list):
        return [coerce(args[0], a) for a in value] if args else value
    elif is_dataclass(t) and isinstance(value, dict):
        hints = typing.get_type_hints(t, include_extras=True)
        try:
            return t(**{k: coerce(hints[k], v) for k, v in value.items()})
        except (KeyError, TypeError, ValueError):
            pass
    elif hasattr(t, "model_validate"):
        try:
            return t.model_validate(value)
        except ValueError:
            pass
    elif t in (typing.Any, inspect.Parameter.empty) or type(value) is t:
        return value
    elif t is float and type(value) is int:
        return float(value)
    raise Failure("Tool arguments do not match the declared schema")


def schema(tool):
    if getattr(tool, "raw_schema", None):
        return {"type": "function", "function": tool.raw_schema}
    props = {}
    required = []
    for name, p in inspect.signature(tool, eval_str=True).parameters.items():
        if is_context(p):
            continue
        props[name] = arg_schema(p.annotation)
        if p.default is p.empty:
            required.append(name)
    # LiveKit's OpenAI plugin sends closed schemas for required scalar
    # arguments. Keep optional defaults and open/nested schemas permissive.
    strict = len(required) == len(props) and all(
        field.get("type") in ("string", "integer", "number", "boolean")
        for field in props.values()
    )
    parameters = {"properties": props}
    if required:
        parameters["required"] = required
    parameters["type"] = "object"
    function = {"name": tool.tool_name}
    if strict:
        function["strict"] = True
        parameters["additionalProperties"] = False
    function.update(description=tool.description, parameters=parameters)
    return {"type": "function", "function": function}


def public_data(value):
    try:
        if hasattr(type(value), "__pydantic_fields__"):
            return value.model_dump(mode="json")
        from datetime import date, time
        from uuid import UUID

        def supported(item):
            if isinstance(item, (date, time)):
                return item.isoformat()
            if isinstance(item, UUID):
                return str(item)
            if isinstance(item, Enum):
                return item.value
            if is_dataclass(item):
                return asdict(item)
            raise TypeError("Unsupported userdata type")

        return json.loads(json.dumps(value, default=supported, allow_nan=False))
    except (TypeError, ValueError, RecursionError):
        return None


class NeedsReplay(Failure):
    """No safe object graph encoding exists for this state."""


class Snapshot:
    """Encode data and references only. Never deserialize code or import a class from state."""

    def __init__(self, turn, session):
        self.turn, self.session = turn, session
        self.ids, self.nodes = {}, []
        self.types = {
            c.__name__: c
            for c in (
                Agent,
                Options,
                OpenAI,
                Realtime,
                EndCallTool,
                History,
                Message,
                ToolFlag,
                CloseReason,
            )
        }
        if hasattr(turn, "text_model"):
            self.types["TextModel"] = turn.text_model
        for name, mod in turn.modules.items():
            if name in PROGRAMS:
                for cls in vars(mod).values():
                    if (
                        inspect.isclass(cls)
                        and cls.__module__ == name
                        and (
                            issubclass(cls, (Agent, Enum))
                            or is_dataclass(cls)
                            or hasattr(cls, "__pydantic_fields__")
                        )
                    ):
                        self.types[name + "." + cls.__qualname__] = cls

    def tool_ref(self, agent, tool):
        # Resolve identity at save time. Display names are scoped to a toolset.
        if isinstance(tool, EndCallTool):
            if tool.end_instructions is not None and not isinstance(
                tool.end_instructions, str
            ):
                raise NeedsReplay("Rebind dynamic closing instructions")
            if tool.on_tool_called or tool.on_tool_completed:
                raise NeedsReplay("Rebind EndCallTool callbacks through replay")
            return [
                "builtin",
                [
                    tool.extra_description,
                    tool.delete_room,
                    tool.end_instructions,
                    bool(tool.flags & ToolFlag.IGNORE_ON_ENTER),
                ],
                tool.tool_name,
            ]
        if inspect.ismethod(tool) and tool.__self__ is agent:
            for key in dir(type(agent)):
                if getattr(type(agent), key) is tool.__func__:
                    return ["method", key, tool.tool_name]
        if inspect.isfunction(tool):
            for key in dir(type(agent)):
                if (
                    inspect.getattr_static(type(agent), key, None).__class__
                    is staticmethod
                    and getattr(type(agent), key) is tool
                ):
                    return ["method", key, tool.tool_name]
        if inspect.isfunction(tool) and not tool.__closure__:
            module = tool.__module__
            if module in PROGRAMS and module in self.turn.modules:
                for key, fn in vars(self.turn.modules[module]).items():
                    if fn is tool:
                        return [module, key, tool.tool_name, "function"]
        raise NeedsReplay("Cannot rebind runtime-created tool " + tool.tool_name)

    def resolve_tool(self, agent, ref):
        module, key, expected = ref[:3]
        if len(ref) == 4:
            tool = getattr(self.turn.modules[module], key, None)
        elif module == "method":
            tool = getattr(agent, key, None)
        else:
            tool = EndCallTool(
                extra_description=key[0],
                delete_room=key[1],
                end_instructions=key[2],
                ignore_on_enter=key[3],
            )
        if getattr(tool, "tool_name", None) != expected:
            raise Failure("Snapshot tool binding changed", 409)
        return tool

    def pack(self, value):
        if type(value) in (str, int, float, bool, type(None)):
            return value
        if value is NOT_GIVEN:
            return {"not_given": True}
        if value is self.session:
            return {"session": True}
        if value is self.turn.ctx:
            return {"job_context": True}
        if value is self.session.history:
            return {"history": True}
        if id(value) in self.ids:
            return {"ref": self.ids[id(value)]}
        idx = len(self.nodes)
        self.ids[id(value)] = idx
        node = {}
        self.nodes.append(node)
        from datetime import datetime, date
        from uuid import UUID

        if type(value) in (date, datetime, UUID):
            if (
                type(value) is datetime
                and value.tzinfo
                and hasattr(value.tzinfo, "key")
            ):
                raise NeedsReplay("Named timezone requires replay")
            node.update(
                kind=type(value).__name__,
                data=str(value),
                fold=getattr(value, "fold", 0),
            )
        elif type(value) is set:
            node.update(kind="set", data=[self.pack(v) for v in value])
        elif type(value) is list:
            node.update(kind="list", data=[self.pack(v) for v in value])
        elif type(value) is tuple:
            node.update(kind="tuple", data=[self.pack(v) for v in value])
        else:
            kind = (
                "dict"
                if type(value) is dict
                else next((n for n, c in self.types.items() if c is type(value)), None)
            )
            if not kind:
                raise NeedsReplay(
                    "Cannot persist state type " + type(value).__qualname__
                )
            if isinstance(value, Enum):
                node.update(kind="enum", cls=kind, data=value.name)
                return {"ref": idx}
            if isinstance(value, Agent):
                if (
                    value is not self.session.current_agent
                    and getattr(value, "chat_ctx", None) is not None
                ):
                    node["prior_context"] = value.chat_ctx.to_dict()
                node["tools"] = [self.tool_ref(value, t) for t in value.tools]
                data = {
                    k: v
                    for k, v in vars(value).items()
                    if k not in ("tools", "session", "chat_ctx")
                }
            elif hasattr(type(value), "__pydantic_fields__"):
                if getattr(value, "__pydantic_private__", None) or getattr(
                    value, "__pydantic_extra__", None
                ):
                    raise NeedsReplay("Private or extra Pydantic data")
                node["fields_set"] = sorted(value.model_fields_set)
                data = vars(value)
            elif is_dataclass(value):
                data = {
                    **getattr(value, "__dict__", {}),
                    **{
                        f.name: getattr(value, f.name)
                        for f in fields(value)
                        if hasattr(value, f.name)
                    },
                }
            else:
                data = value if kind == "dict" else vars(value)
            for k in data:
                if kind == "dict" and not isinstance(k, str):
                    continue
                if (
                    not isinstance(k, str)
                    or k.startswith("__")
                    or (
                        data[k] is not None
                        and not (type(data[k]) is str and not data[k])
                        and type(data[k]) is not bool
                        and any(
                            word in k.lower()
                            and not (
                                (
                                    word in ("password", "authorization")
                                    and k.lower().endswith(
                                        ("_status", "_requested", "_enabled")
                                    )
                                )
                                or k.lower()
                                in (
                                    "prior_authorization",
                                    "authorization_code",
                                    "authorization_number",
                                )
                            )
                            for word in (
                                "api_key",
                                "password",
                                "secret",
                                "access_token",
                                "authorization",
                                "credential",
                            )
                        )
                    )
                ):
                    raise Failure(
                        "Unsafe state field. Keep credentials outside serialized data."
                    )
            if kind == "dict" and any(type(k) is not str for k in data):
                node.update(
                    kind="mapping",
                    data=[[self.pack(k), self.pack(v)] for k, v in data.items()],
                )
            else:
                node.update(kind=kind, data={k: self.pack(v) for k, v in data.items()})
        return {"ref": idx}

    def save(self):
        root = self.pack([self.session.current_agent, self.session.userdata])
        return {
            "format": 2,
            **(
                {
                    "tags": sorted(self.turn.ctx.tagger.tags),
                    "outcome_reason": self.turn.ctx.tagger.outcome_reason,
                }
                if self.turn.ctx.tagger.tags or self.turn.ctx.tagger.outcome_reason
                else {}
            ),
            "attributes": dict(self.turn.ctx.room.local_participant.attributes),
            "root": root,
            "nodes": self.nodes,
            "modules": [k for k in self.turn.modules if k in PROGRAMS],
        }

    def restore(self, graph, entry):
        memo = {}

        def unpack(item):
            if not isinstance(item, dict):
                return item
            if "not_given" in item:
                return NOT_GIVEN
            if "session" in item:
                return self.session
            if "job_context" in item:
                return self.turn.ctx
            if "history" in item:
                return self.session.history
            i = item["ref"]
            if i in memo:
                return memo[i]
            node = graph["nodes"][i]
            kind, data = node["kind"], node["data"]
            if kind in ("datetime", "date", "UUID"):
                from datetime import datetime, date
                from uuid import UUID

                if kind == "datetime":
                    result = datetime.fromisoformat(data).replace(fold=node["fold"])
                else:
                    result = date.fromisoformat(data) if kind == "date" else UUID(data)
                memo[i] = result
            elif kind == "enum":
                result = memo[i] = self.types[node["cls"]][data]
            elif kind == "set":
                result = memo[i] = set(unpack(v) for v in data)
            elif kind == "list":
                result = memo[i] = []
                result.extend(unpack(v) for v in data)
            elif kind == "tuple":
                result = memo[i] = tuple(unpack(v) for v in data)
            elif kind == "mapping":
                result = memo[i] = {}
                result.update((unpack(k), unpack(v)) for k, v in data)
            elif kind == "dict":
                result = memo[i] = {}
                result.update({k: unpack(v) for k, v in data.items()})
            else:
                cls = self.types.get(kind)
                if cls is None:
                    raise Failure("Unavailable state class " + kind)
                if "fields_set" in node:
                    # Register the shell before descending into cyclic model fields.
                    result = memo[i] = object.__new__(cls)
                    object.__setattr__(
                        result, "__pydantic_fields_set__", set(node["fields_set"])
                    )
                    object.__setattr__(result, "__pydantic_extra__", None)
                    object.__setattr__(result, "__pydantic_private__", None)
                    object.__setattr__(
                        result, "__dict__", {k: unpack(v) for k, v in data.items()}
                    )
                    return result
                result = memo[i] = (
                    NS.__new__(cls) if issubclass(cls, NS) else object.__new__(cls)
                )
                for k, v in data.items():
                    object.__setattr__(result, k, unpack(v))
                if isinstance(result, Agent):
                    result.session, result.chat_ctx = (
                        self.session,
                        History.from_dict(node.get("prior_context", {"items": []})),
                    )
                    result.tools = [
                        self.resolve_tool(result, ref) for ref in node["tools"]
                    ]
            return result

        return unpack(graph["root"])


class Realtime(Options):
    @classmethod
    def with_azure(cls, **kwargs):
        return cls(**kwargs)


def realtime_model(model):
    import re

    if isinstance(model, Realtime):
        return True
    if isinstance(model, OpenAI):
        model = getattr(model, "model", None)
    return isinstance(model, str) and bool(re.search(REALTIME_ID, model, re.I))


class UsageCollector:
    def get_summary(self):
        return {"available": False}


async def unsupported_room_delete(turn, *args, **kwargs):
    # A resumed SDK entrypoint can attempt cleanup in its finally block
    # after the virtual room has already disconnected. Still raise,
    # but let that entrypoint handle the already-disconnected condition.
    if (
        ENGINE == "sdk"
        and turn.journal.request.get("end") is True
        and getattr(turn, "virtual_room_disconnected", False)
        and getattr(turn, "disconnect_latch", None) is not None
        and turn.disconnect_latch.is_set()
        and getattr(turn, "entry_task", None) is asyncio.current_task()
        and len(args) == 1
        and not kwargs
        and getattr(args[0], "room", None) == turn.ctx.room.name
    ):
        turn.event("room_cleanup_skipped", virtual=True, deleted=False)
        raise Failure("Virtual room already disconnected. No room was deleted.", 409)
    turn.reject(Failure("Voice room deletion unavailable", 409))


def action_routes(env):
    raw = getattr(env, "LIVETXT_ACTION_URLS", None)
    if raw is None:
        return {}
    invalid = Failure(
        "Configure distinct exact HTTPS or loopback LIVETXT_ACTION_URLS", 503
    )
    try:
        urls = json.loads(raw)
        if (
            not isinstance(urls, list)
            or not 1 <= len(urls) <= 32
            or getattr(env, "LIVETXT_ACTION_URL", None)
        ):
            raise invalid
        routes = {}
        for item in urls:
            if isinstance(item, dict) and set(item) == {"url", "slot"}:
                url, slot = item["url"], _route_slot(item["slot"])
            else:
                url, slot = item, "default"
            if not isinstance(url, str) or not url.isascii() or url in routes:
                raise invalid
            routes[url] = slot
            parts = urlsplit(url)
            if (
                not parts.hostname
                or parts.username is not None
                or parts.password is not None
                or parts.scheme not in ("https", "http")
                or (
                    parts.scheme == "http"
                    and parts.hostname not in ("127.0.0.1", "::1")
                )
                or parts.port == 0
                or any(c in url for c in ("?", "#", "%", "\\", "{", "}"))
                or any(ord(c) <= 32 or ord(c) == 127 for c in url)
                or not parts.path.startswith("/")
                or "//" in parts.path
                or any(s in (".", "..") for s in parts.path.split("/"))
                or url
                in (
                    getattr(env, "LIVETXT_SETUP_URL", None),
                    getattr(env, "LIVETXT_MCP_RECEIPT_URL", None),
                    getattr(env, "LIVETXT_MCP_URL", None),
                    getattr(env, "LIVETXT_EVENT_URL", None),
                )
            ):
                raise invalid
    except (ValueError, TypeError):
        raise invalid from None
    return routes


def http_adapter(turn, *, mcp=False, discovery=False):
    """A request-scoped HTTPX subset. Replayed responses never call fetch."""
    if not hasattr(turn, "action_routes"):
        turn.action_routes = action_routes(turn.env)

    class HTTPError(HTTPToolFailure):
        pass

    class RequestError(HTTPError):
        pass

    class Client:
        def __init__(self, *args, **kwargs):
            turn.fail(
                Failure("Synchronous HTTP is unavailable. Use httpx.AsyncClient.")
            )

    class TransportError(RequestError):
        pass

    class NetworkError(TransportError):
        pass

    class TimeoutException(TransportError):
        pass

    class ConnectError(NetworkError):
        pass

    class HTTPStatusError(HTTPError):
        def __init__(self, response):
            super().__init__(f"HTTP tool returned {response.status_code}", 502)
            self.response = response

    class Headers(dict):
        def __getitem__(self, key):
            return super().__getitem__(key.lower())

        def get(self, key, default=None):
            return super().get(key.lower(), default)

        def __contains__(self, key):
            return super().__contains__(key.lower())

    class Reply:
        def __init__(self, status, text, headers, encoded):
            self.status_code = status
            import base64

            self.headers = Headers(headers)
            self.content = (
                base64.b64decode(encoded) if encoded is not None else text.encode()
            )
            self.text = text
            self.is_success = 200 <= status < 300

        def json(self):
            return json.loads(self.text)

        def raise_for_status(self):
            if not self.is_success:
                raise HTTPStatusError(self)
            return self

    class Timeout:
        def __init__(self, timeout=30, *, read=..., connect=..., write=..., pool=...):
            self.limit = timeout if read is ... else read

    class AsyncClient:
        def __init__(
            self, *, base_url="", headers=None, timeout=30, follow_redirects=False
        ):
            self.follow_redirects = follow_redirects
            self.timeout = timeout
            self.base = str(base_url)
            self.headers = headers or {}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def aclose(self):
            pass

        async def request(self, *args, **kw):
            slot = getattr(turn, "http_slot", None)
            if slot is not None and not slot.acquire(blocking=False):
                turn.reject(Failure("Overlapping SDK HTTP calls cannot be replayed", 409))
            try:
                return await self._request(*args, **kw)
            except Failure as exc:
                if mcp and isinstance(exc, HTTPToolFailure):
                    # The RPC layer distinguishes failed discovery from a
                    # lost acknowledgement on a signed tool call.
                    raise
                turn.fail(exc)
            finally:
                if slot is not None:
                    slot.release()

        async def _request(
            self,
            method,
            url,
            *,
            json=None,
            data=None,
            headers=None,
            params=None,
            content=None,
            timeout=...,
            follow_redirects=None,
        ):
            from urllib.parse import urlencode

            if getattr(turn, "fault", None):
                raise turn.fault
            method = method.upper()
            url = str(url)
            if self.base and not urlsplit(url).scheme:
                url = self.base.rstrip("/") + "/" + url.lstrip("/")
            if params:
                url += ("&" if "?" in url else "?") + urlencode(params, doseq=True)
            if urlsplit(url).scheme not in ("http", "https"):
                raise Failure("Expected HTTP(S) tool URL")
            h = {k.lower(): v for k, v in {**self.headers, **(headers or {})}.items()}
            body = content
            if data is not None:
                if body is not None or json is not None:
                    raise Failure("Ambiguous HTTP body")
                body = urlencode(data, doseq=True)
                h.setdefault("content-type", "application/x-www-form-urlencoded")
            if json is not None:
                if content is not None:
                    raise Failure("Ambiguous HTTP body")
                h.setdefault("content-type", "application/json")
                body = encode(json)
            if body is not None and not isinstance(body, str):
                raise Failure("Only text and JSON HTTP payloads supported")
            tape = turn.journal
            setup = turn.in_setup()
            follow = (
                self.follow_redirects if follow_redirects is None else follow_redirects
            )
            key = digest(
                [
                    method,
                    url,
                    h,
                    body,
                    follow,
                    getattr(turn, "post_start", False) if setup else None,
                ]
            )

            setup_action = method not in ("GET", "HEAD") and url == getattr(
                turn.env, "LIVETXT_SETUP_URL", None
            )
            routed = url in turn.action_routes
            if routed:
                if mcp or not tape.request.get("_text_session"):
                    turn.reject(Failure("Routed writes require a signed text session", 403))
                key = digest(["route.v1", turn.action_routes[url], key])
            elif turn.action_routes and not (setup_action or mcp or method in ("GET", "HEAD")):
                turn.reject(Failure("Undeclared HTTP write in routed action mode", 409))
            action = routed or setup_action or url == getattr(turn.env, "LIVETXT_ACTION_URL", None)

            def reject_action(message, status):
                turn.reject(Failure(message, status))

            if action:
                endpoint = urlsplit(url)
                if (
                    (
                        endpoint.scheme != "https"
                        and endpoint.hostname not in ("127.0.0.1", "::1")
                    )
                    or endpoint.username
                    or endpoint.password
                    or endpoint.fragment
                    or follow
                ):
                    reject_action(
                        "Actions require HTTPS or loopback and no redirects", 422
                    )
                if setup_action:
                    if url in (
                        getattr(turn.env, "LIVETXT_ACTION_URL", None),
                        getattr(turn.env, "LIVETXT_MCP_RECEIPT_URL", None),
                    ):
                        reject_action("Use a distinct session setup endpoint", 503)
                    if not tape.request.get("_text_session"):
                        reject_action("Setup requires a signed text session", 403)
                    if (
                        not setup
                        or hasattr(turn, "session")
                        or getattr(turn, "initialized_backend", False)
                    ):
                        reject_action(
                            "Only one setup POST before session start is allowed", 409
                        )
                    # An ordinary POST cannot become a signed initializer on replay.
                    key = digest(["setup.v1", key])
                    turn.initialized_backend = True
                if (
                    setup != setup_action
                    or method != "POST"
                    or not isinstance(json, dict)
                ):
                    reject_action("Actions require a JSON POST during a turn", 422)

            def restore(value):
                if discovery and isinstance(value, dict) and "catalog_z" in value:
                    value = unpack_catalog(value["catalog_z"], turn)
                if action:
                    if isinstance(value, dict):
                        reject_action(
                            "Action outcome unknown. Retry the same input ID.", 503
                        )
                    if value[0] in (401, 403):
                        reject_action("Action authorization denied", 403)
                    if value[0] == 409:
                        reject_action(
                            "Action conflicts with a committed operation", 409
                        )
                    if value[0] != 200:
                        reject_action(
                            "Action backend did not confirm the operation", 502
                        )
                    import json as codec

                    try:
                        result = codec.loads(value[1])
                        encode(result)
                    except ValueError:
                        result = None
                    if value[3] or not isinstance(result, dict):
                        reject_action(
                            "Invalid action receipt. Retry the same input ID.", 502
                        )
                if isinstance(value, dict) and "failure" in value:
                    if value["failure"] == 504:
                        raise TimeoutException("HTTP tool timed out", 504)
                    raise ConnectError("Upstream connection failed", 502)
                return Reply(*value)

            # Signed MCP discovery is read-only and can interleave with
            # application setup. Keep both sequences strict within their lane.
            catalog_setup = setup and discovery and json.get("method") in (
                "initialize", "notifications/initialized", "ping", "tools/list"
            )

            def remember(value):
                stored = value
                if (
                    discovery
                    and json.get("method") == "tools/list"
                    and isinstance(value, list)
                ):
                    stored = pack_catalog(value, turn)
                if setup:
                    entries.append([key, stored])
                else:
                    tape.record("http", key, stored)
                return restore(value)

            if setup:
                if catalog_setup:
                    entries = turn.mcp_setup
                    n = turn.mcp_setup_index
                    turn.mcp_setup_index += 1
                else:
                    entries = turn.setup
                    n = turn.setup_index
                    turn.setup_index += 1
                if turn.restore_setup:
                    if n >= len(entries) or entries[n][0] != key:
                        turn.reject(Failure("Setup HTTP replay diverged", 409))
                    return restore(entries[n][1])
            elif tape.replaying:
                return restore(await tape.replay_result("http", key))
            elif turn.booting and turn.previous:
                turn.reject(Failure("Unexpected post-start HTTP during resume", 409))
            elif turn.suspended:
                turn.reject(Failure("HTTP after task suspension is not replayable", 409))
            else:
                n = tape.cursor
            # Sign only fresh calls. A rotated key must not change the replay key.
            if action:
                try:
                    auth = action_headers(
                        getattr(turn.env, "LIVETXT_ACTION_KEY", None),
                        tape.request,
                        body.encode(),
                        setup_endpoint=url if setup_action else None,
                        endpoint=url if routed else None,
                        slot=turn.action_routes.get(url, "default"),
                    )
                except ValueError:
                    reject_action("Configure a dedicated action signing key", 503)
                h.pop("x-livetxt-session-id", None)
                h.update(auth)
            if mcp and isinstance(json, dict) and json.get("method") == "tools/call":
                h.update(mcp_receipt_headers(turn, url, body.encode()))
            elif discovery:
                h.update(
                    action_headers(
                        turn.env.LIVETXT_ACTION_KEY,
                        tape.request,
                        _discovery_body(url, body.encode()),
                    )
                )
            if method not in ("GET", "HEAD"):
                scope = "setup" if setup else ["input", tape.request["id"]]
                h.setdefault("idempotency-key", digest([turn.identity, scope, n, key]))
            import asyncio

            limit = self.timeout if timeout is ... else timeout
            if isinstance(limit, Timeout):
                limit = limit.limit
            if limit is not None and (type(limit) not in (int, float) or limit <= 0):
                raise Failure("Expected positive HTTP timeout or None")
            try:
                response = await asyncio.wait_for(
                    fetch(
                        url,
                        method=method,
                        headers=h,
                        body=body,
                        redirect="follow" if follow else "manual",
                        **({} if TARGET == "workers" else {"timeout": limit}),
                    ),
                    timeout=limit,
                )
            except TimeoutError:
                return remember({"failure": 504})
            except Failure as exc:
                if action or exc.status in (502, 504):
                    return remember({"failure": exc.status})
                raise
            except Exception:
                return remember({"failure": 502})
            import base64

            headers = {
                k.lower(): v
                for k, v in response.headers.items()
                if k.lower()
                not in (
                    "set-cookie",
                    "authorization",
                    "proxy-authorization",
                    "x-api-key",
                )
            }
            if TARGET == "workers":
                raw = bytes(await response.bytes())
                text = raw.decode(errors="replace")
            else:
                raw = response.content
                text = await response.text()
            encoded = None if text.encode() == raw else base64.b64encode(raw).decode()
            value = [response.status, text, headers, encoded]
            if len(raw) > 100000:
                if action:
                    reject_action("Action receipt exceeds replay budget", 413)
                raise Failure("HTTP result exceeds replay budget", 413)
            return remember(value)

        async def head(self, url, **kwargs):
            return await self.request("HEAD", url, **kwargs)

        async def get(self, url, **kwargs):
            return await self.request("GET", url, **kwargs)

        async def post(self, url, **kwargs):
            return await self.request("POST", url, **kwargs)

        async def put(self, url, **kwargs):
            return await self.request("PUT", url, **kwargs)

        async def patch(self, url, **kwargs):
            return await self.request("PATCH", url, **kwargs)

        async def delete(self, url, **kwargs):
            return await self.request("DELETE", url, **kwargs)

    return NS(
        Timeout=Timeout,
        AsyncClient=AsyncClient,
        Client=Client,
        TransportError=TransportError,
        NetworkError=NetworkError,
        Response=Reply,
        HTTPError=HTTPError,
        RequestError=RequestError,
        ConnectError=ConnectError,
        TimeoutException=TimeoutException,
        HTTPStatusError=HTTPStatusError,
    )


class Waiting(BaseException):
    """Internal stop at a user-input boundary. No coroutine is serialized."""


class Journal:
    """Re-run just the interval since the last restorable graph."""

    def __init__(self, data, previous, reject):
        self.reject = reject
        old = (previous or {}).get("journal")
        self.base = (
            old["base"]
            if old
            else (
                {
                    name: previous[name]
                    for name in ("history", "active_history", "snapshot")
                }
                if previous
                else None
            )
        )
        self.steps = list(old["steps"]) if old else []
        if len(self.steps) >= 256:
            raise Failure("Replay window exceeded", 413)
        self.steps.append(
            {
                "request": {k: v for k, v in data.items() if k != "model_frames"},
                "records": [],
            }
        )
        self.index = 0
        self.cursor = 0
        self.consumed = False

    @property
    def replaying(self):
        return self.index < len(self.steps) - 1

    @property
    def request(self):
        return self.steps[self.index]["request"]

    def record(self, kind, payload, value=None):
        records = self.steps[self.index]["records"]
        key = digest([kind, payload])
        if self.replaying:
            if self.cursor >= len(records) or records[self.cursor][0] != key:
                self.reject(Failure("Replay diverged at " + kind, 409))
            value = records[self.cursor][1]
        else:
            records.append([key, value])
        self.cursor += 1
        if getattr(self, "_progress", None) is not None:
            self._progress.set()
            self._progress = None
        return value

    async def replay_result(self, kind, payload):
        # A recorded model/HTTP result is immediate on replay. If speech is
        # still pending, its callbacks may need to consume earlier records
        # first. Never skip a record or execute a fresh request to catch up.
        import asyncio

        pending = getattr(self, "pending_speech", None)
        if self.replaying and pending and pending():
            records = self.steps[self.index]["records"]
            key = digest([kind, payload])
            target = next(
                (i for i in range(self.cursor, len(records)) if records[i][0] == key),
                None,
            )
            if target is not None and target > self.cursor:
                index = self.index
                try:
                    async with asyncio.timeout(5):
                        while self.index == index and self.cursor < target:
                            if getattr(self, "_progress", None) is None:
                                self._progress = asyncio.Event()
                            await self._progress.wait()
                except TimeoutError:
                    self.reject(Failure("Missing speech callbacks before " + kind, 409))
                if self.index != index or self.cursor != target:
                    self.reject(Failure("Speech callbacks crossed replay boundary", 409))
        return self.record(kind, payload)

    def advance(self):
        if not self.replaying:
            return False
        if self.cursor != len(self.steps[self.index]["records"]):
            self.reject(Failure("Replay diverged before next input", 409))
        self.index += 1
        self.cursor = 0
        self.consumed = False
        return True

    def save(self):
        if self.replaying:
            self.reject(Failure("Replay ended before reaching current input", 409))
        return {"base": self.base, "steps": self.steps}


class SilentAudio(Options):
    # Plugin instances are tracked by identity in job-scoped weak sets.
    __hash__ = object.__hash__
    __eq__ = object.__eq__
    __ne__ = object.__ne__

    def prewarm(self):
        pass

    async def start(self, *args, **kwargs):
        pass

    async def aclose(self):
        pass

    def play(self, *args, **kwargs):
        return Options(stop=lambda: None)


def load_workflows(task, llm):
    # The SDK sources run in private namespaces. Only text variants are rendered.
    import logging

    class Instructions:
        def __init__(self, audio="", *, text=None):
            self.text = audio if text is None else text

        def __str__(self):
            return self.text

        @staticmethod
        def resolve_template(template, **values):
            return template.format(
                **{
                    k: str(v) if isinstance(v, Instructions) else v
                    for k, v in values.items()
                }
            )

    public = NS(Instructions=Instructions)
    for name, code in WORKFLOW_PROGRAMS.items():
        scope = dict(globals(), **vars(public))
        scope.update(
            Instructions=Instructions,
            AgentTask=task,
            llm=llm,
            logger=logging.getLogger("livetxt.workflows"),
            is_given=lambda value: value is not NOT_GIVEN,
            Field=lambda **kw: Options(**kw),
        )
        exec(code, scope)
        for key, value in scope.items():
            if key.startswith("Get") or key in (
                "TaskGroup",
                "TaskGroupResult",
                "TaskCompletedEvent",
                "WorkflowInstructions",
            ):
                setattr(public, key, value)
    return public


class TextTask(Agent):
    @property
    def _chat_ctx(self):
        return self.chat_ctx

    _completed = False

    def done(self):
        return self._completed

    def complete(self, result):
        if self.done():
            raise Failure("Task already completed")
        self._result = result
        self._completed = True

    def cancel(self):
        self.complete(ToolError("Task cancelled"))

    def __await__(self):
        return self._execute().__await__()

    async def _execute(self):
        turn = self._turn
        session = turn.session
        parent = session.current_agent
        await bind_agent_tools(turn, session, self)
        session.current_agent = self
        self.session, self.chat_ctx = (
            session,
            getattr(self, "chat_ctx", None) or History(),
        )
        turn.event("task_started", agent=type(self).__name__)
        inherited = {id(item): item for item in self.chat_ctx.items}
        previous = getattr(session, "entering", None)
        session.entering = self
        try:
            await self.on_enter()
        finally:
            session.entering = previous
        await session.drain()
        while not self.done():
            if not await turn.consume():
                turn.event("task_waiting", agent=type(self).__name__)
                turn.journal.record(
                    "checkpoint",
                    [session.history.to_dict(), public_data(session.userdata)],
                )
                if not turn.journal.advance():
                    turn.suspended = True
                    raise Waiting()
        await self.on_exit()
        await session.drain()
        # Merge only new dialogue. Inherited messages and task-local tools stay private.
        parent.chat_ctx.items.extend(
            item
            for item in self.chat_ctx.items
            if id(item) not in inherited
            and item.type == "message"
            and item.role in ("user", "assistant")
        )
        session.current_agent = parent
        turn.event("task_completed", agent=type(self).__name__)
        if isinstance(self._result, Exception):
            raise self._result
        return self._result


def validate_mcp_endpoint(turn, url):
    if getattr(turn, "fault", None):
        raise turn.fault
    if url != getattr(turn.env, "LIVETXT_MCP_RECEIPT_URL", None):
        return False
    endpoint = urlsplit(url)
    if (
        endpoint.scheme != "https"
        and not (
            endpoint.scheme == "http" and endpoint.hostname in ("127.0.0.1", "::1")
        )
        or endpoint.username
        or endpoint.password
        or endpoint.fragment
        or url == getattr(turn.env, "LIVETXT_ACTION_URL", None)
    ):
        turn.reject(
            Failure("Use a separate HTTPS or loopback MCP receipt endpoint", 503)
        )
    return True


def mcp_receipt_headers(turn, url, body):
    if not validate_mcp_endpoint(turn, url):
        return {}
    req = turn.journal.request
    if not req.get("_text_session") or turn.in_setup():
        turn.reject(Failure("MCP receipts require an authenticated text turn", 403))
    try:
        return action_headers(
            getattr(turn.env, "LIVETXT_ACTION_KEY", None), req, _mcp_body(body)
        )
    except ValueError:
        turn.reject(Failure("Configure a dedicated action signing key", 503))


def check_mcp_status(turn, status):
    if status in (401, 403):
        turn.reject(Failure("MCP authorization denied", 403))
    if status == 409:
        turn.reject(Failure("MCP operation conflicts with a committed write", 409))
    if status != 200:
        turn.reject(Failure("MCP outcome unknown. Retry the same input ID.", 503))


class MCPServerHTTP:
    def __init__(
        self,
        url,
        transport_type=None,
        allowed_tools=None,
        headers=None,
        timeout=5,
        sse_read_timeout=300,
        client_session_timeout_seconds=5,
        *,
        tool_result_resolver=None,
    ):
        if tool_result_resolver is not None and ENGINE != "sdk":
            raise Failure("Custom MCP result resolvers require the SDK engine")
        self.resolver = tool_result_resolver
        if transport_type not in (None, "sse", "streamable_http"):
            raise Failure("Unknown MCP transport")
        self.url = url
        self.transport = transport_type or (
            "streamable_http"
            if urlsplit(url).path.lower().rstrip("/").endswith("/mcp")
            else "sse"
        )
        self.headers = headers or {}
        if allowed_tools is not None and (
            not isinstance(allowed_tools, (tuple, list))
            or not all(isinstance(n, str) for n in allowed_tools)
        ):
            raise Failure("MCP allowed_tools must be a list of tool names")
        self.allowed = list(allowed_tools) if allowed_tools is not None else None
        self.timeout = client_session_timeout_seconds or timeout
        self.connect_timeout = timeout
        self.read_timeout = sse_read_timeout


async def mcp_catalog(page):
    tools = []
    seen = set()
    cursor = None
    for _ in range(32):
        result = await page(cursor)
        batch = result.get("tools")
        if not isinstance(batch, list) or len(tools) + len(batch) > 512:
            raise Failure("Invalid or oversized MCP tool catalog", 502)
        for spec in batch:
            if (
                not isinstance(spec, dict)
                or not isinstance(spec.get("name"), str)
                or not spec["name"]
                or not isinstance(spec.get("inputSchema"), dict)
            ):
                raise Failure("Invalid MCP tool schema", 502)
        tools.extend(batch)
        cursor = result.get("nextCursor")
        if cursor is None:
            return tools
        if not isinstance(cursor, str) or not cursor or cursor in seen:
            raise Failure("Invalid MCP pagination cursor", 502)
        seen.add(cursor)
    raise Failure("MCP pagination limit exceeded", 502)


def mcp_payload(resp, number, updates=None):
    if "text/event-stream" not in resp.headers.get("content-type", "").lower():
        return resp.json()
    # A Streamable HTTP POST may return a finite SSE response with notifications.
    matches = []
    for block in resp.text.replace("\r\n", "\n").replace("\r", "\n").split("\n\n"):
        lines = [
            line[5:].lstrip(" ")
            for line in block.splitlines()
            if line.startswith("data:")
        ]
        if lines:
            value = json.loads("\n".join(lines))
            if (
                updates is not None
                and isinstance(value, dict)
                and value.get("method") == "notifications/progress"
            ):
                params = value.get("params") or {}
                if isinstance(params, dict) and params.get("progressToken") == str(
                    number
                ):
                    updates.append(
                        [
                            params.get("progress"),
                            params.get("total"),
                            params.get("message"),
                        ]
                    )
            if isinstance(value, dict) and value.get("id") == number:
                matches.append(value)
    if len(matches) != 1:
        raise ValueError()
    return matches[0]


def mcp_rpc(turn, client, url, headers, *, discovery=False):
    async def rpc(method, params, number, updates=None):
        body = dict(jsonrpc="2.0", method=method, params=params)
        if number is not None:
            body["id"] = number
        signed = method == "tools/call" and validate_mcp_endpoint(turn, url)
        try:
            resp = await client.post(
                url,
                headers=headers,
                json=body,
                follow_redirects=False,
            )
        except HTTPToolFailure:
            if signed:
                turn.reject(
                    Failure("MCP outcome unknown. Retry the same input ID.", 503)
                )
            raise
        except Failure as exc:
            turn.reject(exc)
        except Exception:
            if signed:
                turn.reject(
                    Failure("MCP outcome unknown. Retry the same input ID.", 503)
                )
            raise
        if discovery and resp.status_code in (401, 403):
            turn.reject(Failure("MCP authorization denied", 403))
        if signed:
            check_mcp_status(turn, resp.status_code)
        if not resp.is_success or "mcp-session-id" in resp.headers:
            turn.reject(Failure("Expected a stateless MCP HTTP endpoint", 502))
        if number is None:
            return
        try:
            payload = mcp_payload(resp, number, updates)
            if (
                payload["jsonrpc"] != "2.0"
                or type(payload["id"]) is not int
                or payload["id"] != number
                or not isinstance(payload["result"], dict)
            ):
                raise ValueError()
            return payload["result"]
        except (ValueError, TypeError, KeyError):
            if signed:
                turn.reject(
                    Failure("MCP outcome unknown. Retry the same input ID.", 503)
                )
            turn.reject(Failure("Invalid MCP JSON-RPC response", 502))

    return rpc


class MCPToolset:
    def __init__(self, *, id, mcp_server, tool_options=None):
        self.server = mcp_server
        self.options = tool_options or {}
        self.id = id

    async def resolve(self, turn, decorate, error):
        server = self.server
        # Explicit, credential-free migration from a legacy URL. Never forward
        # authorization headers to a different server.
        override = getattr(turn.env, "LIVETXT_MCP_URL", None)
        if override:
            if (
                not isinstance(server, MCPServerHTTP)
                or server.headers
                or urlsplit(server.url).username
                or urlsplit(server.url).query
            ):
                raise Failure("Cannot redirect authenticated or local MCP servers")
            if getattr(turn, "overridden_mcp", server) is not server:
                raise Failure("An MCP URL override requires a single server")
            turn.overridden_mcp = server
        if not isinstance(server, MCPServerHTTP) and ENGINE != "sdk":
            raise Failure("This MCP transport needs the SDK engine")
        if isinstance(server, MCPServerHTTP) and validate_mcp_endpoint(
            turn, override or server.url
        ):
            if not override and server.transport != "streamable_http":
                turn.reject(Failure("MCP receipts require Streamable HTTP", 409))
        if not override and ENGINE == "sdk":
            catalog, call = await native_mcp(turn, self)
            return self.bind(turn, catalog, call, decorate, error)
        url = override or server.url
        # Scope changes must diverge even when endpoint and tool names match.
        if not turn.in_setup():
            turn.journal.record("mcp.scope", [self.id, url, server.allowed])
        if not override and server.transport == "sse":
            raise Failure("Legacy MCP SSE requires the SDK engine")
        headers = {**server.headers, "accept": "application/json, text/event-stream"}
        client = http_adapter(turn, mcp=True).AsyncClient(timeout=server.timeout)

        rpc = mcp_rpc(turn, client, url, headers)

        init = await rpc(
            "initialize",
            dict(
                protocolVersion="2025-06-18",
                capabilities={},
                clientInfo=dict(name="livetxt", version="2"),
            ),
            1,
        )
        if init.get("protocolVersion") != "2025-06-18":
            raise Failure("Unsupported MCP protocol version")
        headers["mcp-protocol-version"] = init["protocolVersion"]
        await rpc("notifications/initialized", {}, None)
        next_id = 1

        async def page(cursor):
            nonlocal next_id
            next_id += 1
            return await rpc(
                "tools/list", {"cursor": cursor} if cursor else {}, next_id
            )

        async def call(spec, args):
            nonlocal next_id
            # A replayed catalog may have been revoked. Every call validates
            # the current tool before dispatch, including its complete schema.
            catalog = await mcp_catalog(page)
            if [t for t in catalog if t["name"] == spec["name"]] != [spec]:
                turn.reject(Failure("MCP tool unavailable or schema changed", 409))
            next_id += 1
            params = dict(name=spec["name"], arguments=args)
            updates = None
            if (self.options.get(spec["name"]) or {}).get("report_progress"):
                params["_meta"] = {"progressToken": str(next_id)}
                updates = []
            result = await rpc("tools/call", params, next_id, updates)
            return result, updates

        return self.bind(turn, await mcp_catalog(page), call, decorate, error)

    def bind(self, turn, catalog, call, decorate, error):
        server = self.server

        def make_tool(spec):
            name = spec["name"]
            options = dict(self.options.get(name) or {})
            if (
                options.pop("report_progress", False)
                and getattr(turn.env, "LIVETXT_MCP_PROGRESS", None) != "events"
            ):
                raise Failure(
                    f"MCP tool {name} requires nonblocking progress. Set LIVETXT_MCP_PROGRESS=events to wait for completion and return progress events."
                )
            if ENGINE != "sdk":
                if options.pop("on_duplicate", "allow") != "allow":
                    raise Failure("MCP duplicate policies require the SDK engine")
                options.pop("duplicate_scope", None)
                if options.get("flags", ToolFlag.NONE) & ToolFlag.CANCELLABLE:
                    raise Failure("Cancellable MCP tools require the SDK engine")
            if options.keys() - {"flags", "on_duplicate", "duplicate_scope"}:
                raise Failure("Unsupported MCP tool options")

            async def invoke(raw_arguments: dict):
                if server.allowed is not None and name not in server.allowed:
                    turn.reject(Failure("MCP tool no longer allowed", 409))
                try:
                    result, updates = await call(spec, raw_arguments)
                    if updates:
                        if len(updates) > 64 or len(encode(updates)) > 16000:
                            raise Failure("MCP progress exceeds turn budget", 413)
                        for progress, total, message in updates:
                            if (
                                type(progress) not in (int, float)
                                or (
                                    total is not None
                                    and type(total) not in (int, float)
                                )
                                or (
                                    message is not None and not isinstance(message, str)
                                )
                            ):
                                raise Failure("Invalid MCP progress", 502)
                            turn.event(
                                "mcp_progress",
                                name=name,
                                toolset=self.id,
                                progress=progress,
                                total=total,
                                message=message,
                            )
                except Failure as exc:
                    turn.reject(exc)
                if server.resolver is not None and not result.get("isError"):
                    return await resolve_mcp_result(
                        server.resolver, name, raw_arguments, result
                    )
                content = result.get("content")
                if (
                    not content
                    or not isinstance(content, list)
                    or any(
                        not isinstance(c, dict)
                        or c.get("type") != "text"
                        or not isinstance(c.get("text"), str)
                        for c in content
                    )
                ):
                    raise error("MCP invocation failed or returned non-text data")
                if result.get("isError"):
                    raise error("\n".join(part["text"] for part in content))
                if len(content) == 1:
                    item = {
                        "type": "text",
                        "text": content[0]["text"],
                        "annotations": None,
                        "_meta": None,
                        **content[0],
                    }
                    return json.dumps(item, ensure_ascii=False, separators=(",", ":"))
                return json.dumps(content, ensure_ascii=False)

            return decorate(
                invoke,
                **options,
                raw_schema=dict(
                    name=name,
                    description=spec.get("description", ""),
                    parameters=spec["inputSchema"],
                ),
            )

        return [
            make_tool(spec)
            for spec in catalog
            if server.allowed is None or spec["name"] in server.allowed
        ]


async def session_tools(turn, tools, decorate, error, *, existing=()):
    result = []
    tools = list(tools)
    ids = {t._livetxt_mcp_id for t in existing if hasattr(t, "_livetxt_mcp_id")}
    for tool in tools:
        if isinstance(tool, MCPToolset):
            if not isinstance(tool.id, str) or not tool.id or tool.id in ids:
                turn.reject(Failure("Ambiguous or missing MCP toolset ID", 409))
            ids.add(tool.id)
    if (
        getattr(turn.env, "LIVETXT_MCP_URL", None)
        and sum(isinstance(t, MCPToolset) for t in tools) > 1
    ):
        turn.reject(Failure("An MCP URL override requires a single toolset"))
    for tool in tools:
        if isinstance(tool, MCPToolset):
            try:
                resolved = await tool.resolve(turn, decorate, error)
            except Failure as exc:
                turn.reject(exc)
            for item in resolved:
                item._livetxt_mcp = True
                item._livetxt_mcp_id = tool.id
            result.extend(resolved)
        else:
            result.append(tool)
    seen = {}
    for item in [*existing, *result]:
        name = getattr(item, "tool_name", None) or getattr(
            getattr(item, "info", None), "name", None
        )
        remote = getattr(item, "_livetxt_mcp", False)
        if name and name in seen and (seen[name] or remote):
            turn.reject(Failure(f"Ambiguous MCP tool name: {name}", 409))
        seen[name] = remote
    return result


async def bind_agent_tools(turn, session, agent):
    if getattr(agent, "_mcp_bound", False):
        return
    servers = getattr(agent, "mcp_servers", getattr(session, "mcp_servers", None)) or []
    if servers or any(isinstance(t, MCPToolset) for t in agent.tools):
        turn.agent_mcp = True
    elif not any(
        getattr(t, "_livetxt_mcp", False) for t in getattr(session, "tools", None) or ()
    ):
        return
    agent.tools = await session_tools(
        turn,
        [*agent.tools, *legacy_tools(servers)],
        function_tool,
        ToolError,
        existing=getattr(session, "tools", None) or (),
    )
    agent._mcp_bound = True


def legacy_tools(servers):
    return [
        MCPToolset(id="mcp_" + str(i), mcp_server=s)
        for i, s in enumerate(servers or ())
    ]


class TextResource:
    def __init__(self, entries, name=None):
        self.entries, self.name = entries, name

    def joinpath(self, name):
        return TextResource(self.entries, name)

    def iterdir(self):
        return (self.joinpath(name) for name in self.entries)

    def is_file(self):
        return self.name in self.entries

    def read_text(self, encoding="utf-8"):
        if not self.is_file():
            raise FileNotFoundError(self.name)
        return self.entries[self.name].encode().decode(encoding)


class TextTagger:
    """Expose job tags as caller-owned events. No telemetry service required."""

    def __init__(self, turn):
        self.turn = turn
        self.tags = set()
        self.outcome_reason = None

    def _emit(self, kind, **payload):
        if not (self.turn.previous and self.turn.booting):
            self.turn.event(kind, **payload)

    def add(self, tag, *, metadata=None):
        self.tags.add(tag)
        self._emit("tag", tag=tag, metadata=metadata)

    def remove(self, tag):
        if tag in self.tags:
            self.tags.remove(tag)
            self._emit("tag_removed", tag=tag)

    @property
    def outcome(self):
        if "lk.success" in self.tags:
            return "success"
        if "lk.fail" in self.tags:
            return "fail"

    def success(self, reason=None):
        self._outcome("success", "fail", reason)

    def fail(self, reason=None):
        self._outcome("fail", "success", reason)

    def _outcome(self, result, other, reason):
        self.tags.discard("lk." + other)
        self.tags.add("lk." + result)
        self.outcome_reason = reason
        self._emit("outcome", outcome=result, reason=reason)


class Turn:
    def __init__(self, data, env, previous, identity, sink):
        self.data, self.env, self.previous, self.identity = (
            data,
            env,
            previous,
            identity,
        )
        self.action_routes = action_routes(env)
        self.restore_setup = previous is not None
        self.setup = (previous or {}).get("setup", [])
        self.setup_index = 0
        self.mcp_setup = (previous or {}).get("mcp_setup", [])
        self.mcp_setup_index = 0
        self.scheduled_depth = 0
        self.suspended = False
        self.journal = Journal(data, previous, self.reject)
        self.previous = self.journal.base
        self.data = self.journal.request
        self.events, self.callbacks, self.modules = [], [], {}
        self.sink = sink
        self.appended_values = []
        self.frames = iter(data.get("model_frames", []))

    def begin_text_close(self):
        if not globals().get("END_CALL_CLOSE"):
            self.reject(Failure("Voice termination unavailable", 409))
        if getattr(self, "ending_text", False):
            self.reject(Failure("Repeated EndCallTool invocation", 409))
        self.ending_text = True
        self.journal.request["end"] = True

    def finish_close_tool(self, output, agent_type):
        if any(isinstance(item, agent_type) for item in (output if isinstance(output, tuple) else (output,))):
            self.reject(Failure("Cannot hand off during text closure", 409))
        return output

    def close_reason(self):
        return getattr(self, "shutdown_reason", "user_initiated" if getattr(self, "ending_text", False) else "end")

    def verify_setup(self):
        if self.restore_setup and (
            self.setup_index != len(self.setup)
            or self.mcp_setup_index != len(self.mcp_setup)
        ):
            self.reject(Failure("Setup HTTP history incomplete", 409))

    def in_setup(self):
        return not hasattr(self, "session") or (
            self.booting
            and getattr(self, "post_start", False)
            and not self.journal.consumed
            and not self.scheduled_depth
        )

    def verify_appends(self):
        # Appending a reference to a list permits later edits. The caller can
        # only commit immutable records, so refuse any observed change.
        for value, original in self.appended_values:
            try:
                if encode(value) == original:
                    continue
            except (TypeError, ValueError, RecursionError):
                pass
            raise Failure("Collection record changed after append", 409)

    def deny_file(self):
        self.reject(Failure("Local file operation unavailable in text mode", 409))

    def deny_realtime(self):
        self.reject(Failure("Realtime model activated. Select the application's text model.", 409))

    def deny_participant_removal(self, *args, **kwargs):
        self.reject(Failure("Voice participant removal unavailable", 409))

    def deny_sip(self, *args, **kw):
        self.reject(Failure("SIP operations unavailable in text mode", 409))

    def reject(self, exc):
        # An application catching an adapter error cannot turn an ambiguous
        # external write or a denied tool binding into a successful turn.
        self.fault = getattr(self, "fault", None) or exc
        raise self.fault

    def fail(self, exc):
        # LiveKit converts tool exceptions into recoverable model outputs.
        # Protocol failures must also survive that conversion.
        if ENGINE == "sdk":
            self.fault = getattr(self, "fault", None) or exc
        raise exc

    def event(self, kind, **kw):
        if len(self.events) >= 512:
            raise Failure("Event limit exceeded")
        event = dict(type=kind, **kw)
        self.journal.record("event", event)
        if self.journal.replaying:
            return
        self.events.append(event)
        if self.sink and kind != "collection_append":
            self.sink(event)

    def call_id(self):
        return digest([self.identity, self.journal.request["id"], self.journal.cursor])[
            :32
        ]

    async def collect(self, resp):
        async def chunks():
            if hasattr(resp, "__aiter__"):
                async for part in resp:
                    yield part
            else:
                yield resp

        content = ""
        calls = []
        async for part in chunks():
            if isinstance(part, str):
                text = part
            else:
                delta = part.delta
                if not delta:
                    continue
                text = getattr(delta, "content", None) or ""
                for tool in getattr(delta, "tool_calls", []):
                    calls.append(parse_call(tool.name, tool.arguments))
            if text:
                self.event("delta", text=text)
                content += text
        if calls and content:
            await self.session.send(content, mixed=True)
        return {"calls": calls} if calls else content

    async def infer(self, agent, tools, instructions, context=None, tool_choice=None):
        signature = [
            agent.instructions,
            instructions,
            sorted(tools),
            tool_choice,
            (context or agent.chat_ctx).to_dict(),
        ]
        frame = (
            None
            if self.journal.replaying
            else await self._infer(agent, tools, instructions, context, tool_choice)
        )
        frame = self.journal.record("model", signature, frame)
        return frame

    async def _infer(self, agent, tools, instructions, context=None, tool_choice=None):
        if DEV and getattr(self.env, "SIMULATE", None) == "1":
            frame = next(self.frames, None)
            if not isinstance(frame, (str, dict)):
                raise Failure("Supply a model frame for each generation")
            return frame
        key = getattr(self.env, "OPENAI_API_KEY", None)
        model = getattr(self.env, "LIVETXT_MODEL", None)
        configured = getattr(agent, "llm", self.session.llm)
        if isinstance(configured, str):
            configured = self.text_model(model=configured)
        if isinstance(configured, Realtime):
            raise Failure("Realtime model requires a text adapter", 422)
        if not model and isinstance(configured, OpenAI):
            model = getattr(configured, "model", None)
            if isinstance(model, str) and model.startswith("openai/"):
                model = model.split("/", 1)[1]
            elif (
                isinstance(model, str)
                and "/" in model
                and not provider_config(self.env)
            ):
                raise Failure(
                    "Configure a compatible LIVETXT_BASE_URL for this provider", 503
                )
        url = "https://api.openai.com/v1/chat/completions"
        custom = provider_config(self.env)
        if getattr(configured, "provider", None) and not custom:
            raise Failure(
                "Configure a compatible LIVETXT_BASE_URL for this provider", 503
            )
        if custom:
            base, model, key = custom
            url = base + "/chat/completions"
        port = getattr(self.env, "LIVETXT_MOCK_PORT", None)
        if DEV and port:
            url = f"http://127.0.0.1:{int(port)}/v1/chat/completions"
            key, model = "offline", "mock"
        if not key or not model:
            raise Failure(
                "Configure OPENAI_API_KEY and LIVETXT_MODEL or supply llm_node", 503
            )
        messages = (
            [] if context else [{"role": "system", "content": agent.instructions}]
        )

        items = (context or agent.chat_ctx).items
        outputs = {i.call_id: i for i in items if i.type == "function_call_output"}
        mixed = False
        for item in items:
            if item.type == "message":
                messages.append(dict(role=item.role, content=item.text_content))
                mixed = getattr(item, "mixed", False)
            elif item.type == "function_call" and item.call_id in outputs:
                content = messages.pop()["content"] if mixed else None
                mixed = False
                messages.append(
                    dict(
                        role="assistant",
                        **({"content": content} if content else {}),
                        tool_calls=[
                            dict(
                                type="function",
                                id=item.call_id,
                                function=dict(name=item.name, arguments=item.arguments),
                            )
                        ],
                    )
                )
                item = outputs[item.call_id]
                messages.append(
                    dict(role="tool", tool_call_id=item.call_id, content=item.output)
                )
        if instructions:
            messages.append({"role": "system", "content": instructions})
        payload = dict(model=model, messages=messages)
        if custom and urlsplit(base).hostname in ("127.0.0.1", "localhost", "::1"):
            payload["temperature"] = 0
        if tools:
            payload.update(
                tools=[schema(t) for t in tools.values()], parallel_tool_calls=False
            )
            if tool_choice and tool_choice != "auto":
                payload["tool_choice"] = tool_choice
        response = await fetch(
            url,
            method="POST",
            headers={
                "Content-Type": "application/json",
                "Authorization": "Bearer " + key,
            },
            # Keep declaration order in the model-facing schema. Canonical
            # sorting is reserved for signatures and journal comparisons.
            body=json.dumps(payload, allow_nan=False, separators=(",", ":")),
        )
        if not response.ok:
            raise Failure(f"Provider HTTP {response.status}", 502)
        try:
            choice = json.loads(await response.text())["choices"][0]
            if choice.get("finish_reason") in ("length", "content_filter"):
                raise Failure("Incomplete provider response", 502)
            message = choice["message"]
            if message.get("tool_calls"):
                calls = [
                    parse_call(item["function"]["name"], item["function"]["arguments"])
                    for item in message["tool_calls"]
                ]
                return dict(calls=calls, content=message.get("content"))
            if (
                not isinstance(message["content"], str)
                or not message["content"].strip()
            ):
                raise ValueError()
            return message["content"]
        except (ValueError, KeyError, TypeError, IndexError, AttributeError):
            raise Failure("Invalid chat completion from provider", 502) from None

    def load(self):
        turn = self

        class Session(SessionBase):
            pass

        Session.turn = turn

        class TextModel(OpenAI):
            @classmethod
            def with_ollama(cls, **kw):
                return cls(provider="ollama", **kw)

            @classmethod
            def with_groq(cls, **kw):
                return cls(provider="groq", **kw)

            def chat(self, *, chat_ctx, tools=(), **kw):
                if (
                    self.__dict__.get("provider")
                    and not SIMULATION
                    and not provider_config(turn.env)
                ):
                    raise Failure(
                        "Configure a compatible LIVETXT_BASE_URL for this provider", 503
                    )
                return DefaultModel(
                    turn.session.current_agent,
                    chat_ctx,
                    tools or [],
                    kw.get("tool_choice"),
                )

        turn.text_model = TextModel
        llm = NS(
            mcp=NS(
                MCPToolset=MCPToolset, MCPServerHTTP=MCPServerHTTP, MCPToolOptions=dict
            ),
            ToolFlag=ToolFlag,
            Toolset=Toolset,
            function_tool=function_tool,
            ToolError=ToolError,
            ChatContext=History,
            ChatMessage=Message,
            FunctionCall=Options,
            FunctionCallOutput=Options,
            ChatRole=typing.Literal["system", "developer", "user", "assistant"],
            ChatChunk=Options,
            ChoiceDelta=Options,
            FunctionToolCall=Options,
            FunctionTool=FunctionTool,
            RawFunctionTool=RawFunctionTool,
            tool_context=NS(
                function_tool=function_tool,
                ToolError=ToolError,
                FunctionTool=FunctionTool,
                RawFunctionTool=RawFunctionTool,
            ),
            Tool=Options,
            LLM=Options,
        )

        class AgentTask(TextTask):
            _turn = turn

        workflow = (
            load_workflows(AgentTask, llm) if "WORKFLOW_PROGRAMS" in globals() else NS()
        )
        class JobExecutorType(Enum):
            PROCESS = "process"
            THREAD = "thread"

        class JobProcess:
            def __init__(self, *, executor_type, user_arguments, http_proxy):
                self.executor_type = executor_type
                self.user_arguments = user_arguments
                self.http_proxy = http_proxy
                self.userdata = {}
                self.pid = None
                if TARGET != "workers":
                    import os as process_os
                    self.pid = process_os.getpid()

        agents = NS(
            AgentTask=AgentTask,
            AudioConfig=Options,
            BackgroundAudioPlayer=SilentAudio,
            BuiltinAudioClip=NS(
                OFFICE_AMBIENCE="office",
                KEYBOARD_TYPING="typing",
                KEYBOARD_TYPING2="typing2",
            ),
            Agent=Agent,
            AgentServer=Server,
            AgentSession=Session,
            WorkerOptions=Options,
            RunContext=RunContext,
            JobContext=Options,
            JobProcess=JobProcess,
            JobExecutorType=JobExecutorType,
            ChatContext=History,
            FunctionTool=FunctionTool,
            ChatMessage=Message,
            NotGivenOr=NotGivenOr,
            NOT_GIVEN=NOT_GIVEN,
            types=NS(NOT_GIVEN=NOT_GIVEN, NotGivenOr=NotGivenOr),
            RoomInputOptions=Options,
            RoomOutputOptions=Options,
            voice=NS(
                room_io=NS(RoomOptions=Options, AudioInputOptions=Options),
                ModelSettings=Options,
                RunContext=RunContext,
                UserStateChangedEvent=Options,
                MetricsCollectedEvent=Options,
                agent_session=NS(AgentSession=Session),
                agent=NS(Agent=Agent, AgentTask=AgentTask),
                AgentSession=Session,
                Agent=Agent,
                AgentTask=AgentTask,
            ),
            job=NS(
                get_job_context=lambda required=True: turn.ctx,
                JobProcess=JobProcess,
                JobExecutorType=JobExecutorType,
                JobContext=Options,
            ),
            ModelSettings=Options,
            ToolError=ToolError,
            StopResponse=StopResponse,
            STTContextOptions=Options,
            AgentStateChangedEvent=Options,
            ConversationItemAddedEvent=Options,
            FunctionToolsExecutedEvent=Options,
            UserStateChangedEvent=Options,
            TurnHandlingOptions=Options,
            mcp=NS(
                MCPToolset=MCPToolset, MCPServerHTTP=MCPServerHTTP, MCPToolOptions=dict
            ),
            MetricsCollectedEvent=Options,
            cli=NS(run_app=lambda server: setattr(turn, "server", server)),
            inference=NS(LLM=TextModel, STT=Options, TTS=Options, TurnDetector=Options),
            room_io=NS(RoomOptions=Options, AudioInputOptions=Options),
            text_transforms=NS(replace=Options),
            metrics=NS(UsageCollector=UsageCollector),
            llm=llm,
            beta=NS(
                Instructions=getattr(workflow, "Instructions", Options),
                workflows=NS(
                    WarmTransferTask=self.transfer,
                    TwilioConnectorWarmTransferTask=self.transfer,
                    WarmTransferResult=Options,
                    TaskGroup=getattr(workflow, "TaskGroup", None),
                    TaskGroupResult=getattr(workflow, "TaskGroupResult", None),
                    TaskCompletedEvent=getattr(workflow, "TaskCompletedEvent", None),
                    GetEmailTask=getattr(workflow, "GetEmailTask", None),
                    GetNameTask=getattr(workflow, "GetNameTask", None),
                    GetAddressTask=getattr(workflow, "GetAddressTask", None),
                    GetPhoneNumberTask=getattr(workflow, "GetPhoneNumberTask", None),
                    GetDOBTask=getattr(workflow, "GetDOBTask", None),
                    GetCreditCardTask=getattr(workflow, "GetCreditCardTask", None),
                    WorkflowInstructions=getattr(
                        workflow, "WorkflowInstructions", None
                    ),
                ),
                EndCallTool=EndCallTool,
                tools=NS(EndCallTool=EndCallTool, end_call=NS(EndCallTool=EndCallTool)),
            ),
            SpeechCreatedEvent=Options,
            CloseEvent=Options,
            CloseReason=CloseReason,
            ErrorEvent=Options,
            function_tool=function_tool,
            get_job_context=lambda required=True: turn.ctx,
            AutoSubscribe=NS(AUDIO_ONLY="audio"),
        )
        voice = NS(STT=Options, TTS=Options)
        plugins = NS(
            openai=NS(
                realtime=NS(RealtimeModel=Realtime),
                LLM=TextModel,
                STT=Options,
                TTS=Options,
            ),
            anthropic=NS(LLM=lambda **kw: TextModel(provider="anthropic", **kw)),
            google=NS(
                LLM=lambda **kw: TextModel(provider="google", **kw),
                STT=Options,
                TTS=Options,
            ),
            groq=NS(LLM=lambda **kw: TextModel(provider="groq", **kw)),
            deepgram=NS(STT=SilentAudio, STTv2=SilentAudio, TTS=SilentAudio),
            hume=NS(TTS=SilentAudio, VoiceById=Options),
            assemblyai=NS(STT=SilentAudio),
            minimax=NS(TTS=SilentAudio),
            cartesia=voice,
            silero=NS(VAD=NS(load=Options)),
            elevenlabs=NS(
                STT=SilentAudio, TTS=SilentAudio, VoiceSettings=Options,
                tts=NS(PronunciationDictionaryLocator=Options),
                models=NS(
                    is_dialogue_model=lambda model: model.startswith(("eleven_v3", "eleven_v4"))
                ),
            ),
            krisp=NS(voice_isolation_telephony=Options, auth=NS(livekit_cloud=Options)),
            ai_coustics=NS(
                audio_enhancement=Options, EnhancerModel=NS(QUAIL_VF_S="QUAIL_VF_S")
            ),
            noise_cancellation=NS(BVC=Options, BVCTelephony=Options, NC=Options),
            turn_detector=NS(
                multilingual=NS(MultilingualModel=Options),
                english=NS(EnglishModel=Options),
            ),
        )
        # Postponed annotations normally require a globally registered module.
        # Resolve them in this request instead of writing to sys.modules.
        import dataclasses

        def local_dataclass(cls=None, **options):
            def decorate(c):
                mod = self.modules[c.__module__]
                hints = getattr(c, "__annotations__", {})
                for field, hint in list(hints.items()):
                    if isinstance(hint, str):
                        try:
                            hints[field] = eval(hint, vars(mod), {c.__name__: c})
                        except NameError:
                            hints[field] = typing.ForwardRef(hint)
                        if isinstance(hints[field], str):
                            hints[field] = typing.ForwardRef(hints[field])
                return dataclasses.dataclass(c, **options)

            return decorate(cls) if cls else decorate

        local_dc = ModuleType("dataclasses")
        vars(local_dc).update(vars(dataclasses))
        local_dc.dataclass = local_dataclass
        self.modules["dataclasses"] = local_dc
        if ENGINE == "portable":
            # Cloudflare bindings belong to the request, never process-wide os.environ.
            import os

            local_os = ModuleType("os")
            vars(local_os).update(vars(os))
            local_os.environ = {
                name: value
                for name in APP_ENV
                if not name.startswith("LIVETXT_")
                and isinstance(
                    (
                        value := getattr(self.env, name, None)
                        if TARGET == "workers"
                        else os.environ.get(name)
                    ),
                    str,
                )
            }
            local_os.getenv = lambda key, default=None: local_os.environ.get(
                key, default
            )
            if hasattr(os, "environb"):
                local_os.environb = {
                    os.fsencode(k): os.fsencode(v) for k, v in local_os.environ.items()
                }
                local_os.getenvb = lambda key, default=None: local_os.environb.get(
                    key, default
                )
            self.modules["os"] = local_os
        app_sys = ModuleType("sys")
        vars(app_sys).update(vars(sys))
        app_sys.argv = [FILES["__main__"]]
        self.modules.update(
            sys=app_sys,
            httpx=http_adapter(self),
            livekit=NS(
                agents=agents,
                api=NS(DeleteRoomRequest=Options, RoomParticipantIdentity=Options),
                plugins=plugins,
                rtc=NS(
                    DisconnectReason=NS(UNKNOWN_REASON=0),
                    RpcInvocationData=Options,
                    Room=Options,
                    Participant=Options,
                    RemoteParticipant=Options,
                    ParticipantKind=NS(
                        PARTICIPANT_KIND_SIP=3, PARTICIPANT_KIND_STANDARD=0
                    ),
                ),
            ),
            dotenv=NS(load_dotenv=lambda *a, **k: False),
        )

        # Each request owns its RNG. Replay draws from the signed transcript.
        import random

        rng = random.Random()
        local_random = ModuleType("random")
        vars(local_random).update(vars(random))

        def draw(name, source=None):
            def sample(*args, **kwargs):
                if turn.in_setup():
                    key = digest(
                        [
                            "setup.random",
                            name,
                            args,
                            kwargs,
                            getattr(turn, "post_start", False),
                        ]
                    )
                    index = turn.setup_index
                    turn.setup_index += 1
                    if turn.restore_setup:
                        if index >= len(turn.setup) or turn.setup[index][0] != key:
                            turn.reject(Failure("Setup random draw diverged", 409))
                        return turn.setup[index][1]
                    value = (source or getattr(rng, name))(*args, **kwargs)
                    turn.setup.append([key, value])
                    return value
                value = (
                    None
                    if turn.journal.replaying
                    else (source or getattr(rng, name))(*args, **kwargs)
                )
                return turn.journal.record("random." + name, [args, kwargs], value)

            return sample

        for name in ("randint", "random", "randrange", "uniform"):
            setattr(local_random, name, draw(name))

        def choice(seq):
            if not len(seq):
                raise IndexError("Cannot choose from an empty sequence")
            # Journal an index, never the object itself. A JSON round-trip
            # would lose references shared with the caller's input sequence.
            try:
                choices = digest(list(seq))
                index = draw("choice", lambda _: rng.randrange(len(seq)))(choices)
            except (TypeError, ValueError, RecursionError):
                turn.reject(
                    Failure("random.choice needs a JSON-compatible sequence", 409)
                )
            except Failure as exc:
                turn.reject(exc)
            return seq[index]

        local_random.choice = choice
        self.modules["random"] = local_random

        import datetime

        class LocalDate(datetime.date):
            @classmethod
            def today(cls):
                value = draw(
                    "calendar.today", lambda: datetime.date.today().isoformat()
                )()
                return datetime.date.fromisoformat(value)

        calendar = ModuleType("datetime")
        vars(calendar).update(vars(datetime))
        calendar.date = LocalDate
        self.modules["datetime"] = calendar
        if ENGINE == "sdk":
            self.voice_plugins = plugins
            sdk_modules(self)
        import importlib.resources

        def import_module(name, package=None):
            resolved = resolve_name(name, package)
            if ENGINE == "portable" and resolved == "os":
                return self.modules["os"]
            if (
                ENGINE == "sdk"
                and "requests" in self.modules
                and resolved.startswith("requests.")
            ):
                return imports(resolved, fromlist=("*",))
            if (
                ENGINE == "sdk"
                and resolved in ("requests", "aiohttp", "boto3")
                and resolved in self.modules
            ):
                return self.modules[resolved]
            if ENGINE == "sdk" and resolved == "asyncio":
                return self.modules["asyncio"]
            if ENGINE == "sdk" and resolved in (
                "livekit",
                "livekit.api",
                "livekit.api.livekit_api",
            ):
                return imports(resolved, fromlist=("*",))
            if resolved in PROGRAMS:
                return execute(resolved)
            return importlib.import_module(name, package)

        local_importlib = ModuleType("importlib")
        vars(local_importlib).update(vars(importlib))
        local_importlib.import_module = import_module
        if ENGINE == "sdk" and "SDK_ASSETS" in globals():
            from pathlib import Path
            asset_root = Path.cwd()
            resources = ModuleType("importlib.resources")
            vars(resources).update(vars(importlib.resources))

            def package_files(package):
                name = package if isinstance(package, str) else package.__name__
                if not name or not all(part.isidentifier() for part in name.split(".")):
                    self.reject(Failure("Invalid SDK resource package", 409))
                prefix = name.replace(".", "/") + "/"
                if any(path.startswith(prefix) for path in SDK_ASSETS):
                    return asset_root / prefix
                if name in PACKAGES:
                    self.reject(Failure("No SDK assets for package. Use --asset", 409))
                return importlib.resources.files(package)

            resources.files = package_files
            local_importlib.resources = resources
        self.modules["importlib"] = local_importlib

        def imports(name, globals=None, locals=None, fromlist=(), level=0):
            if level:
                name = resolve_name("." * level + name, globals["__package__"])
            root, *parts = name.split(".")
            if name in PROGRAMS:
                obj = execute(name)
                for part in fromlist or ():
                    child = name + "." + part
                    if child in PROGRAMS and not hasattr(obj, part):
                        execute(child)
                return obj if fromlist else self.modules[root]
            if root in PROGRAMS:
                # Missing package members must trigger the same import handler
                # as CPython, even if the package is still being initialized.
                raise ModuleNotFoundError(f"No module named {name!r}", name=name)
            if ENGINE == "sdk" and (
                name == "livekit.plugins" or name.startswith("livekit.plugins.")
            ):
                # Prefer text adapters for covered plugins. Leave other installed
                # SDK plugins available in this turn's isolated subprocess.
                requested = parts[1:2] or list(fromlist or ())
                # Project imports can mix pure audio and provider plugins.
                # Resolve per name without mutating the installed SDK namespace.
                audio_only = {
                    "hume", "assemblyai", "minimax", "silero", "cartesia",
                    "elevenlabs", "deepgram", "turn_detector", "noise_cancellation",
                    "krisp", "ai_coustics",
                }
                if not (SIMULATION or self.override_provider) and requested:
                    if len(parts) > 1 and requested[0] in audio_only and fromlist:
                        try:
                            return importlib.import_module(name)
                        except ModuleNotFoundError as exc:
                            if exc.name != "livekit.plugins." + requested[0]:
                                raise
                            obj = self.voice_plugins
                            for part in parts[1:]:
                                if not hasattr(obj, part):
                                    raise
                                obj = getattr(obj, part)
                            return obj
                    if name == "livekit.plugins" and any(part in audio_only for part in requested):
                        result = ModuleType(name)
                        for part in requested:
                            path = name + "." + part
                            try:
                                value = importlib.import_module(path)
                            except ModuleNotFoundError as exc:
                                if part not in audio_only or exc.name != path:
                                    raise
                                value = getattr(self.voice_plugins, part)
                            setattr(result, part, value)
                        return result
                if (SIMULATION or self.override_provider) and requested:
                    for part in requested:
                        if not hasattr(self.voice_plugins, part):
                            try:
                                plugin = importlib.import_module(
                                    "livekit.plugins." + part
                                )
                            except ImportError as exc:
                                raise Failure(
                                    "Install SDK plugin livekit.plugins." + part, 503
                                ) from exc
                            setattr(self.voice_plugins, part, plugin)
                    obj = self.modules[root]
                    if fromlist:
                        for part in parts:
                            obj = getattr(obj, part)
                    return obj
                mod = builtins.__import__(name, globals, locals, fromlist, 0)
                if fromlist:
                    return mod
                self.modules["livekit"].plugins = mod.plugins
                return self.modules["livekit"]
            if root not in self.modules:
                return builtins.__import__(name, globals, locals, fromlist, 0)
            obj = self.modules[root]
            if fromlist:
                for part in parts:
                    if (
                        ENGINE == "sdk"
                        and not hasattr(obj, part)
                        and isinstance(obj, ModuleType)
                        and obj.__name__.startswith("livekit.agents")
                    ):
                        setattr(
                            obj,
                            part,
                            importlib.import_module(obj.__name__ + "." + part),
                        )
                    obj = getattr(obj, part)
            return obj

        def append_record(value):
            request = self.journal.request
            if self.booting and ENGINE == "portable":
                self.reject(
                    Failure(
                        "Collection writes during portable startup are unsupported", 409
                    )
                )
            try:
                raw = encode(value)
                record = json.loads(raw)
                if record != value:
                    raise ValueError()
            except (TypeError, ValueError, RecursionError):
                self.reject(Failure("Collection records must be JSON data", 422))
            index = self.journal.index
            ordinal, size = appended.get(index, (0, 0))
            size += len(raw)
            if size > 100000 or ordinal >= 128:
                self.reject(Failure("Collection append limit exceeded", 413))
            appended[index] = (ordinal + 1, size)
            self.appended_values.append((value, raw))
            name = ".".join(SHARED_APPEND)
            scope = conversation_scope(
                request["channel"],
                request["conversation"],
                request["from"],
                request["to"],
            )
            operation = digest(["collection.v1", scope, request["id"], name, ordinal])
            try:
                self.event(
                    "collection_append", id=operation, collection=name, value=record
                )
            except Failure as exc:
                self.reject(exc)

        appended = {}

        def execute(name):
            # A package initializer can import the entrypoint as pkg.worker.
            # Both import paths must share its classes and registration.
            if name != "__main__" and FILES[name] == FILES["__main__"]:
                module = execute("__main__")
                self.modules[name] = module
                parent, _, attr = name.rpartition(".")
                if parent:
                    setattr(self.modules[parent], attr, module)
                return module
            if name in self.modules:
                return self.modules[name]
            parent, _, attr = name.rpartition(".")
            if parent:
                package = execute(parent)
                if name in self.modules:
                    return self.modules[name]
            module = self.modules[name] = ModuleType(name)
            if parent:
                setattr(package, attr, module)
            module.__builtins__ = dict(vars(builtins), __import__=imports)
            module.__livetxt_resource__ = TextResource
            if "SHARED_APPEND" in globals() and name == SHARED_APPEND[0]:
                module.__livetxt_append_sink__ = NS(append=append_record)
            if ENGINE == "sdk":
                if "SDK_ASSETS" in globals():
                    module.__builtins__["open"] = sdk_asset_reader(self)
                module.__livetxt_close_wait__ = self.wait_for_close
                module.__livetxt_deny_file__ = self.deny_file
                module.__livetxt_deny_sip__ = self.deny_sip
                module.__livetxt_deny_realtime__ = self.deny_realtime
                if hasattr(self, "sqlite_mkdir"):
                    module.__livetxt_sqlite_mkdir__ = self.sqlite_mkdir
                    module.__livetxt_sqlite_makedirs__ = self.sqlite_makedirs
            module.__package__ = PACKAGES[name]
            module.__file__ = FILES[name]
            if PACKAGES[name] == name:
                module.__path__ = [module.__file__.rsplit("/", 1)[0]]
            exec(PROGRAMS[name], vars(module))
            for cls in list(vars(module).values()):
                if (
                    inspect.isclass(cls)
                    and cls.__module__ == name
                    and is_dataclass(cls)
                ):
                    namespace = vars(module)
                    # TYPE_CHECKING-only names are valid in data containers.
                    # Resolve each declared field independently so a missing
                    # annotation does not hide resolvable tool parameters.
                    local = dict(namespace, **vars(cls))
                    declared = vars(cls).get("__annotations__", {})
                    for field in fields(cls):
                        if field.name in declared:
                            target = NS(__annotations__={field.name: declared[field.name]})
                            try:
                                hints = typing.get_type_hints(
                                    target, namespace, local, include_extras=True
                                )
                            except (NameError, AttributeError):
                                continue
                            cls.__annotations__[field.name] = field.type = hints[
                                field.name
                            ]
                            if field.init and "__init__" in vars(cls):
                                cls.__init__.__annotations__[field.name] = field.type
                if (
                    inspect.isclass(cls)
                    and cls.__module__ == name
                    and getattr(cls, "__pydantic_complete__", True) is False
                ):
                    cls.model_rebuild(_types_namespace=vars(module))
            return module

        if PACKAGES["__main__"]:
            execute(PACKAGES["__main__"])
        execute("__main__")
        if self.previous:
            for name in self.previous["snapshot"]["modules"]:
                execute(name)

    async def disconnect_room(self):
        # End of the virtual room does not imply a particular carrier outcome.
        self.virtual_room_disconnected = True
        callbacks = getattr(self.ctx.room, "_handlers", {}).get("disconnected", ())
        for fn in tuple(callbacks):
            params = inspect.signature(fn).parameters.values()
            accepts_arg = any(
                p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD, p.VAR_POSITIONAL)
                for p in params
            )
            unknown = self.modules["livekit"].rtc.DisconnectReason.UNKNOWN_REASON
            await resolve(fn(unknown) if accepts_arg else fn())

    async def consume(self):
        journal = self.journal
        if (
            journal.consumed
            or not journal.request["input"]
            or hasattr(self, "shutdown_reason")
        ):
            return False
        journal.consumed = True
        await self.session.reply(journal.request["input"], incoming=True)
        await self.session.drain()
        return True

    async def transfer(self, *args, **kwargs):
        # Telephony parameters stay in application code, never in the event.
        if getattr(self.env, "LIVETXT_WARM_TRANSFER", None) != "request":
            self.fault = Failure("Voice transfers unavailable. Route externally.", 409)
            raise self.fault
        req = self.journal.request
        request_id = digest([self.identity, req["id"], "human"])
        if getattr(self, "transfer_id", None) != request_id:
            self.transfer_id = request_id
            self.event("handoff_requested", id=request_id, connected=False)
        error = "Human follow-up requested. No phone connection was made."
        if ENGINE == "sdk":
            from livekit.agents.llm import ToolError as SDKToolError

            raise SDKToolError(error)
        raise ToolError(error)

    async def run(self):
        try:
            return await self._run()
        except Waiting:
            if REPLAY_RISKS:
                raise Failure("Unsafe replay: " + REPLAY_RISKS[0], 409)
            if self.journal.request.get("end"):
                raise Failure("Cannot close while waiting for task input", 409)
            return self.result(journal=self.journal.save())

    def result(self, **state):
        if getattr(self, "fault", None):
            raise self.fault
        s = self.session
        return dict(
            **state,
            setup=self.setup,
            mode="replay" if "journal" in state else "snapshot",
            waiting=isinstance(s.current_agent, TextTask)
            and not s.current_agent.done(),
            history=s.history.to_dict(),
            active_history=s.current_agent.chat_ctx.to_dict(),
            agent=type(s.current_agent).__name__,
            userdata=public_data(s.userdata),
            closed=bool(self.journal.request.get("end")),
        )

    async def _run(self):
        self.booting = True
        self.load()
        d = self.data
        room = EventEmitter(
            name=d["conversation"], metadata=encode(d.get("metadata", {}))
        )
        attrs = {}
        if d["channel"] in ("sms", "whatsapp"):
            attrs.update(
                {"sip.phoneNumber": d["from"], "sip.trunkPhoneNumber": d["to"]}
            )
        participant = Options(
            sid="txtp_" + digest([self.identity, "participant"])[:24],
            identity=d["from"],
            name=d["from"],
            kind=3 if attrs else 0,
            attributes=attrs,
            metadata=room.metadata,
        )

        async def set_attributes(attributes):
            room.local_participant.attributes.update(attributes)
            if self.previous and self.booting:
                return
            fields = {"attributes": dict(attributes), "virtual": True}
            if ENGINE == "sdk" and hasattr(self, "session"):
                pending = self.session._text_pending
                if pending is not None:
                    # SDK speech, tool results and activations are emitted from
                    # history later. Keep attributes at their original position.
                    pending.append(
                        (len(self.session.history.items), "participant_attributes", fields)
                    )
                    return
            self.event("participant_attributes", **fields)

        def skip_rpc(*args, **kw):
            return args[0] if args and callable(args[0]) else lambda fn: fn

        async def no_rpc(**kwargs):
            raise Failure("No RTC peer in text mode", 409)

        room.local_participant = Options(
            perform_rpc=no_rpc,
            attributes={},
            set_attributes=set_attributes,
            register_rpc_method=skip_rpc,
        )
        room.remote_participants = {participant.identity: participant}

        async def connect(**kw):
            self.event("connected", virtual=True)

        async def wait_for_participant(identity=None, **kw):
            if identity and identity != participant.identity:
                raise Failure("Unknown participant")
            return participant

        def shutdown(reason="user requested"):
            if not hasattr(self, "session"):
                self.reject(Failure("Job shut down before starting a text session", 409))
            if not hasattr(self, "shutdown_reason"):
                self.shutdown_reason = reason
                self.session.shutdown(drain=False)

        agents = self.modules["livekit"].agents
        executor = getattr(self.server, "job_executor_type", None)
        process = agents.JobProcess(
            executor_type=executor or agents.JobExecutorType.PROCESS,
            user_arguments=None,
            http_proxy=None,
        )
        self.ctx = Options(
            room=room,
            connect=connect,
            simulation_context=lambda: None,
            tagger=TextTagger(self),
            wait_for_participant=wait_for_participant,
            job=Options(
                id="txt_" + self.identity[:24],
                metadata=room.metadata,
                room=room,
            ),
            log_context_fields={},
            proc=process,
            shutdown=shutdown,
            api=NS(
                sip=NS(
                    create_sip_participant=self.deny_sip,
                    transfer_sip_participant=self.deny_sip,
                ),
                room=NS(
                    remove_participant=self.deny_participant_removal,
                    delete_room=lambda *a, **kw: unsupported_room_delete(self, *a, **kw),
                ),
            ),
            add_shutdown_callback=self.callbacks.append,
        )
        setup = getattr(self.server, "prewarm_fnc", None) or getattr(
            self.server, "setup_fnc", None
        )
        if setup:
            await resolve(setup(self.ctx.proc))
        if ENGINE == "sdk":
            return await sdk_entry(self)
        await self.server.entrypoint_fnc(self.ctx)
        if getattr(self, "fault", None):
            raise self.fault
        self.verify_setup()
        self.booting = False
        if not hasattr(self, "session"):
            raise Failure("Entrypoint did not start AgentSession")
        s = self.session
        if self.previous:
            await s.restore_entry()
        await s.drain()
        while True:
            await self.consume()
            if not self.journal.replaying:
                break
            self.settled()
            self.journal.advance()
        if self.journal.request.get("end"):
            if isinstance(s.current_agent, TextTask) and not s.current_agent.done():
                self.reject(Failure("Task still pending", 409))
            if hasattr(s.current_agent, "on_exit"):
                await s.current_agent.on_exit()
            await s.drain()
            await s.emit("close", reason=CloseReason.USER_INITIATED, error=None)
            await self.disconnect_room()
            for cb in self.callbacks:
                await resolve(
                    cb(self.close_reason())
                    if inspect.signature(cb).parameters
                    else cb()
                )
            await s.drain()
            self.event("closed")
        try:
            if getattr(self, "agent_mcp", False):
                raise NeedsReplay("Rebind scoped MCP tools through replay")
            graph = Snapshot(self, s).save()
        except NeedsReplay:
            if REPLAY_RISKS:
                raise Failure("Unsafe replay: " + REPLAY_RISKS[0], 409)
            self.settled()
            return self.result(journal=self.journal.save())
        return self.result(snapshot=graph)

    def settled(self):
        s = self.session
        self.journal.record(
            "settled",
            [
                type(s.current_agent).__qualname__,
                s.history.to_dict(),
                public_data(s.userdata),
            ],
        )


class OpenAI(Options):
    pass


def normalize(data, route):
    if not isinstance(data, dict):
        raise Failure("Expected JSON object", 400)
    if route in ("sms", "whatsapp"):
        data["channel"] = route
        for key, alias in [
            ("from", "From"),
            ("to", "To"),
            ("id", "MessageSid"),
            ("input", "Body"),
        ]:
            if alias in data:
                data[key] = data.pop(alias)
        if not isinstance(data.get("from"), str) or not data["from"].strip():
            raise Failure("Sender required")
        if not isinstance(data.get("to"), str) or not data["to"].strip():
            raise Failure("Recipient required")
        data.setdefault("conversation", digest([data.get("from"), data["to"]]))
    else:
        data["channel"] = "webhook" if route == "webhook" else "http"
    for flag in ("end", "cancel"):
        if flag in data and not isinstance(data[flag], bool):
            raise Failure("Expected boolean " + flag)
    if not isinstance(data.get("metadata", {}), dict):
        raise Failure("Expected metadata object")
    if not isinstance(data.get("to", ""), str):
        raise Failure("Invalid recipient")
    data.setdefault("to", "")
    data.setdefault("from", data.get("conversation"))
    for key in ("conversation", "from", "id"):
        if (
            not isinstance(data.get(key), str)
            or not data[key].strip()
            or len(data[key]) > 256
        ):
            raise Failure("Missing or invalid " + key)
    if not isinstance(data.get("input"), str) or len(data["input"]) > 16384:
        raise Failure("Expected input string up to 16384 characters")
    if data.get("cancel") and data.get("end"):
        raise Failure("Conflicting cancel and end")
    if data.get("transfer"):
        raise Failure("Voice transfers unavailable. Route externally.", 409)
    if "require_mcp_tool" in data:
        required = data["require_mcp_tool"]
        if (
            not isinstance(required, str)
            or not required.strip()
            or len(required) > 128
            or data.get("cancel")
        ):
            raise Failure("Expected a mapped MCP tool name for a live turn", 400)
        if "MCP_HTTP_MODULE" not in globals() or route not in ("run", "sms", "whatsapp"):
            raise Failure("require_mcp_tool needs run, sms or whatsapp and --mcp-http", 409)
    fields = {
        "require_mcp_tool",
        "conversation",
        "channel",
        "from",
        "to",
        "input",
        "id",
        "metadata",
        "state",
        "cancel",
        "end",
        "model_frames",
        "sqlite_seed",
    }
    return {k: v for k, v in data.items() if k in fields}


def sign(key, payload):
    return hmac.new(key.encode(), encode(payload).encode(), hashlib.sha256).hexdigest()


def validate_request(data, key):
    previous = data.pop("state", None)
    parts = [REVISION, data["channel"], data["conversation"], data["from"], data["to"]]
    if "_text_session" in data:
        parts.append(data["_text_session"])
    identity = digest(parts)
    seen, version = {}, 0
    fingerprint = digest(
        dict(
            data,
            metadata=data.get(
                "metadata",
                (previous.get("metadata", {}) if isinstance(previous, dict) else {}),
            ),
        )
    )
    if previous is not None:
        if not isinstance(previous, dict):
            raise Failure("Invalid state", 409)
        mac = previous.pop("signature", "")
        if (
            not isinstance(mac, str)
            or not hmac.compare_digest(mac.encode(), sign(key, previous).encode())
            or previous["identity"] != identity
        ):
            raise Failure("State signature, source or identity mismatch", 409)
        seen, version = previous["seen"], previous["version"]
        if data["id"] in seen:
            if seen[data["id"]] != fingerprint:
                raise Failure("Request ID reused with different content", 409)
            return dict(
                duplicate=True,
                events=[],
                messages=[],
                state=dict(previous, signature=mac),
            )
        if previous["closed"]:
            raise Failure("Conversation closed", 409)
    if "sqlite_seed" in data:
        seed = data["sqlite_seed"]
        if (
            "SESSION_SQLITE" not in globals()
            or previous is not None
            or not isinstance(seed, dict)
            or seed.get("closed") is not True
            or seed.get("identity") != identity
            or not isinstance(seed.get("sqlite_image"), str)
        ):
            raise Failure(
                "Expected closed SQLite state for this identity and revision", 409
            )
        mac = seed.get("signature")
        if not isinstance(mac, str) or not hmac.compare_digest(
            mac.encode(),
            sign(key, {k: v for k, v in seed.items() if k != "signature"}).encode(),
        ):
            raise Failure("Invalid session SQLite signature", 409)
        data["sqlite_seed"] = seed["sqlite_image"]
    if previous and "metadata" in previous:
        if data.get("metadata", previous["metadata"]) != previous["metadata"]:
            raise Failure("Conversation metadata cannot change", 409)
        data["metadata"] = previous["metadata"]
    if len(seen) >= 256:
        raise Failure("Conversation limit reached", 413)
    return previous, identity, seen, version, fingerprint


async def process(data, env, key, sink=None, validated=None):
    checked = validated or validate_request(data, key)
    if isinstance(checked, dict):
        return checked
    previous, identity, seen, version, fingerprint = checked
    if data.get("cancel"):
        if not previous:
            raise Failure("Cancellation requires existing state", 409)
        result, events = previous, [dict(type="interrupted")]
    elif ENGINE == "sdk":
        result, events = await native_request(data, previous, identity)
    else:
        turn = Turn(data, env, previous, identity, sink)
        result = await turn.run()
        turn.verify_appends()
        events = turn.events
    if DEV and SIMULATION and not data.get("cancel") and "model_frames" in data:
        unused = (
            result.pop("_unused_frames", 0)
            if ENGINE == "sdk"
            else sum(1 for _ in turn.frames)
        )
        if unused:
            events.append(dict(type="unused_model_frames", count=unused))
    seen[data["id"]] = fingerprint
    state = dict(result, version=version + 1, seen=seen, identity=identity)
    state["metadata"] = data.get("metadata", {})
    if len(encode(state)) > 500000:
        raise Failure("State too large", 413)
    state["signature"] = sign(key, state)
    return dict(
        duplicate=False,
        events=events,
        state=state,
        messages=[e["text"] for e in events if e["type"] == "message"],
    )


def error(exc):
    if isinstance(exc, Failure):
        return {
            "error": str(exc),
            **({"detail": exc.detail} if DEV and hasattr(exc, "detail") else {}),
        }, exc.status
    info = {"error": type(exc).__name__}
    if DEV:
        info["detail"] = str(exc)[:300]
    return info, 500


class Default(WorkerEntrypoint):
    async def fetch(self, request):
        path = urlsplit(request.url).path
        if path == "/health":
            return Response.json(
                {
                    "revision": REVISION,
                    "engine": ENGINE,
                    "runtime": "python-workers" if TARGET == "workers" else "cpython",
                    "dev": DEV,
                }
            )
        if path not in (
            "/v1/run",
            "/v1/sms",
            "/v1/whatsapp",
            "/v1/webhook",
            "/v1/stream",
        ):
            return Response("Not found", status=404)
        if request.method != "POST":
            return Response("POST required", status=405)
        key = getattr(self.env, "LIVETXT_KEY", None)
        if not key:
            return Response("Configure LIVETXT_KEY", status=503)
        token = getattr(self.env, "LIVETXT_TOKEN", None)
        if not DEV and not token:
            return Response("Configure LIVETXT_TOKEN", status=503)
        if not DEV and not hmac.compare_digest(
            (request.headers.get("Authorization") or "").encode(),
            ("Bearer " + token).encode(),
        ):
            return Response("Unauthorized", status=401)
        try:
            length = request.headers.get("Content-Length")
            if length and (not length.isdecimal() or len(length) > 20):
                raise Failure("Invalid Content-Length", 400)
            if length and int(length) > REQUEST_LIMIT:
                raise Failure("Body too large", 413)
            raw = await request.text()
            if len(raw) > REQUEST_LIMIT:
                raise Failure("Body too large", 413)
            if (
                "application/x-www-form-urlencoded"
                in (request.headers.get("Content-Type") or "").lower()
            ):
                data = {
                    k: v[-1] for k, v in parse_qs(raw, keep_blank_values=True).items()
                }
                for field in ("state", "metadata", "cancel", "end", "transfer"):
                    if field in data:
                        data[field] = json.loads(data[field])
            else:
                data = json.loads(raw)
            try:
                encode(data)
            except (ValueError, OverflowError):
                raise Failure("Invalid JSON number", 400)
            session_key = getattr(self.env, "LIVETXT_SESSION_KEY", None)
            if "MCP_HTTP_MODULE" in globals() and session_key is None:
                raise Failure("Configure a dedicated text session key", 503)
            proof = request.headers.get("X-Livetxt-Session")
            session = None
            if session_key is not None:
                if (
                    not isinstance(session_key, str)
                    or len(session_key.encode()) < 32
                    or session_key
                    in (key, token, getattr(self.env, "LIVETXT_ACTION_KEY", None))
                ):
                    raise Failure("Configure a dedicated text session key", 503)
                try:
                    session = _verify_session(session_key, path, proof, data)
                except ValueError:
                    raise Failure("Missing, invalid or expired text session", 403)
            elif proof is not None:
                raise Failure("Text session verification is not configured", 503)
            data = normalize(data, path.split("/")[-1])
            if session is not None:
                data["_text_session"] = session
            if "model_frames" in data and not (
                DEV and getattr(self.env, "SIMULATE", None)
            ):
                raise Failure("Model simulation disabled", 403)
            if path == "/v1/stream":
                return self.stream(data, key, validate_request(data, key))
            return Response.json(await process(data, self.env, key))
        except json.JSONDecodeError:
            return Response.json({"error": "Malformed JSON"}, status=400)
        except Exception as exc:
            body, status = error(exc)
            return Response.json(body, status=status)

    def stream(self, data, key, validated):
        from js import TransformStream, TextEncoder

        pair = TransformStream.new()
        writer = pair.writable.getWriter()
        encoder = TextEncoder.new()

        def emit(event):
            writer.write(encoder.encode("data: " + encode(event) + "\n\n"))

        async def produce():
            try:
                result = await process(data, self.env, key, emit, validated)
                emit(dict(type="result", result=result))
            except Exception as exc:
                emit(dict(type="error", **error(exc)[0]))
            finally:
                await writer.close()

        self.ctx.waitUntil(produce())
        return Response(pair.readable, headers={"Content-Type": "text/event-stream"})
