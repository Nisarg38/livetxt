"""Isolated, roomless SDK execution. Appended to native CPython bundles only."""

import subprocess
import asyncio
import os
import sys


def sdk_asset_reader(turn):
    # Resolve only declared inputs against the child start directory. Serve
    # immutable bundle bytes even if application code changes the disk copy.
    import io

    base = os.getcwd()

    def read(
        file,
        mode="r",
        buffering=-1,
        encoding=None,
        errors=None,
        newline=None,
        closefd=True,
        opener=None,
    ):
        if mode not in ("r", "rt", "rb") or opener is not None or not closefd:
            turn.fail(Failure("Only read-only SDK assets can be opened", 409))
        name = os.path.relpath(os.path.abspath(file), base)
        if name not in SDK_ASSETS:
            turn.fail(Failure("Undeclared SDK asset. Include it with --asset", 409))
        data = io.BytesIO(SDK_ASSETS[name].encode("utf-8"))
        data.name = os.fspath(file)
        if mode == "rb":
            return data
        return io.TextIOWrapper(
            data, encoding=encoding or "utf-8", errors=errors, newline=newline
        )

    return read


# Local simulation only. Rebuild server-local memory by replaying the same
# requests in a new process. Never run this transport against a real backend.
STDIO_BOOT = """
import os, runpy, sys
sys.path[:0] = [os.getcwd(), *sys.argv[2:]]
name = sys.argv[1]
sys.argv[:] = [name]
marker = os.open(".refused", os.O_APPEND | os.O_WRONLY | os.O_CREAT, 0o600)
def audit(event, args):
    if event == "open":
        if isinstance(args[0], int) or not args[2] & (
            os.O_CREAT | os.O_WRONLY | os.O_RDWR | os.O_TRUNC | os.O_APPEND
        ):
            return
    elif event not in {
        "socket.getaddrinfo", "socket.connect", "socket.sendto", "socket.bind",
        "os.system", "os.remove", "os.rename", "os.truncate", "os.rmdir",
        "os.mkdir", "os.symlink", "os.link", "os.exec", "os.posix_spawn",
        "subprocess.Popen", "sqlite3.connect"
    }:
        return
    if event == "socket.bind" and args[1] == ("::1", 0):
        # urllib3 probes IPv6 by binding an ephemeral loopback socket.
        # Deny the bind but let it handle missing IPv6 normally.
        raise OSError("IPv6 unavailable in local MCP simulation")
    os.write(marker, event.encode())
    os._exit(73)
sys.addaudithook(audit)
try:
    runpy.run_module(name, run_name="__main__", alter_sys=True)
except Exception as exc:
    os.write(marker, b"startup:" + type(exc).__name__.encode("ascii", "replace")[:40])
    raise
"""


def track_mcp_tasks(turn):
    # App-created tasks can finish an MCP request concurrently with inference.
    # Keep their recorded effects on the same side of the model/turn boundary
    # across cold processes. SDK and transport housekeeping run independently.
    pending = set()

    def schedule(coro, **kwargs):
        code = getattr(coro, "cr_code", None)
        if code and (
            code.co_filename,
            code.co_qualname,
            code.co_firstlineno,
        ) in globals().get("OMIT_VOICE_TIMERS", ()):
            task = asyncio.create_task(coro, **kwargs)
            task.cancel()
            return task
        task = asyncio.create_task(coro, **kwargs)
        pending.add(task)
        return task

    async def settle_children():
        deadline = asyncio.get_running_loop().time() + 5
        while pending:
            batch = pending.copy()
            done, unfinished = await asyncio.wait(
                batch, timeout=max(0, deadline - asyncio.get_running_loop().time())
            )
            if unfinished:
                failure = Failure("SDK application tasks did not settle", 409)
                if DEV:
                    # Use only bundle code names. Task reprs can expose arguments,
                    # local paths or application-supplied secrets.
                    modules = {path: name for name, path in FILES.items()}
                    functions = set()
                    for task in unfinished:
                        code = getattr(task.get_coro(), "cr_code", None)
                        if code and code.co_filename in modules:
                            module = modules[code.co_filename]
                            functions.add(f"{module}:{code.co_qualname}")
                    if functions:
                        names = ", ".join(sorted(functions)[:4])[:240]
                        failure.detail = f"Still running after 5 seconds: {names}"
                turn.reject(failure)
            pending.difference_update(done)
            for task in done:
                if not task.cancelled() and task.exception() is not None:
                    if isinstance(task.exception(), Failure):
                        turn.reject(task.exception())
                    turn.reject(Failure("SDK application task failed", 409))

    turn.background_tasks = pending
    turn.settle_children = settle_children
    turn.modules["asyncio"].create_task = schedule


def local_stdio_modules(turn, proxy):
    from contextlib import asynccontextmanager
    import mcp.client.stdio as stdio
    import mcp

    sources = {}

    class BoundSession(mcp.ClientSession):
        def __init__(self, read_stream, write_stream, *args, **kwargs):
            super().__init__(read_stream, write_stream, *args, **kwargs)
            self._source_module, self._active = sources.get(
                (id(read_stream), id(write_stream)), (None, {})
            )
            self._discovered = {}

        async def list_tools(self, *args, **kwargs):
            result = await super().list_tools(*args, **kwargs)
            for tool in result.tools:
                self._discovered[tool.name] = tool.model_dump(by_alias=True)[
                    "inputSchema"
                ]
            return result

        async def call_tool(self, name, arguments=None, *args, **kwargs):
            if self._source_module in STDIO_SERVICES:
                if self._active:
                    turn.reject(
                        Failure("Overlapping MCP service calls are unsupported", 409)
                    )
                self._active["name"] = (
                    name
                    if name in self._discovered and not name.startswith("_")
                    else None
                )
                try:
                    return await super().call_tool(name, arguments, *args, **kwargs)
                finally:
                    self._active.clear()
            if not STDIO_ACTION:
                return await super().call_tool(name, arguments, *args, **kwargs)
            if not self._source_module and name == STDIO_ACTION.partition(":")[2]:
                turn.reject(Failure("Unknown local action stream", 409))
            if f"{self._source_module}:{name}" != STDIO_ACTION:
                return await super().call_tool(name, arguments, *args, **kwargs)
            if name not in self._discovered:
                turn.reject(Failure("Local action requires tool discovery", 409))
            if not turn.journal.request.get("_text_session") or turn.in_setup():
                turn.reject(Failure("Local action requires a signed text turn", 403))
            url = turn.env.LIVETXT_ACTION_URL
            endpoint = urlsplit(url or "")
            if endpoint.scheme not in ("http", "https") or endpoint.hostname not in (
                "127.0.0.1",
                "::1",
            ):
                turn.reject(
                    Failure("Local MCP actions require a loopback action URL", 503)
                )
            if args or set(kwargs) - {"meta"}:
                turn.reject(Failure("Local actions support plain MCP calls only", 409))
            from jsonschema import validate
            from referencing import Registry

            if arguments is None:
                arguments = {}
            try:
                validate(arguments, self._discovered[name], registry=Registry())
            except Exception:
                turn.reject(Failure("Invalid local action arguments or schema", 422))
            async with http_adapter(turn).AsyncClient() as client:
                response = await client.post(
                    url,
                    json={
                        "module": self._source_module,
                        "name": name,
                        "arguments": arguments or {},
                    },
                )
            try:
                result = mcp.types.CallToolResult.model_validate(response.json())
                if not result.model_dump(by_alias=True).get("isError"):
                    validate_result = (
                        getattr(self, "validate_tool_result", None)
                        or self._validate_tool_result
                    )
                    await validate_result(name, result)
                return result
            except (ValueError, RuntimeError):
                turn.reject(Failure("Invalid MCP action receipt", 502))

    @asynccontextmanager
    async def connect(params, *args, **kw):
        if (
            params.command != sys.executable
            or len(params.args) != 2
            or params.args[0] != "-m"
            or params.args[1] not in LOCAL_STDIO
            or params.cwd is not None
        ):
            turn.reject(Failure("Unrecognized local MCP command", 409))
        name = params.args[1]
        changes = {"args": list(turn.stdio_commands[name][1:])}
        if name in STDIO_OVERRIDES:
            env = dict(params.env or {})
            for key, value in STDIO_OVERRIDES[name].items():
                if value is None:
                    env.pop(key, None)
                else:
                    env[key] = value
            changes["env"] = env
        child = params.model_copy(update=changes)
        active = {}
        if name in STDIO_READS:
            transport = read_transport(turn, child, name, active, *args, **kw)
        else:
            transport = stdio.stdio_client(child, *args, **kw)
        async with transport as streams:
            key = (id(streams[0]), id(streams[1]))
            sources[key] = (name, active)
            try:
                yield streams
            finally:
                sources.pop(key, None)

    session = BoundSession if STDIO_ACTION or STDIO_SERVICES else mcp.ClientSession
    turn.modules["mcp"] = proxy(
        mcp,
        ClientSession=session,
        client=proxy(
            mcp.client,
            ClientSession=session,
            session=proxy(mcp.client.session, ClientSession=session),
            stdio=proxy(stdio, stdio_client=connect),
        ),
    )


def run_sdk_child(*args, **kwargs):
    if "SDK_ASSETS" not in globals() and "LOCAL_STDIO" not in globals():
        return subprocess.run(*args, **kwargs)
    # The parent owns cleanup even when the child times out or uses os._exit.
    from pathlib import Path
    from tempfile import TemporaryDirectory

    with TemporaryDirectory() as directory:
        for name, content in (
            globals().get("STDIO_FILES", globals().get("SDK_ASSETS", {})).items()
        ):
            file = Path(directory) / name
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_bytes(content.encode("utf-8"))
        result = subprocess.run(*args, cwd=directory, **kwargs)
        marker = Path(directory) / ".refused"
        if "LOCAL_STDIO" in globals() and marker.exists() and marker.stat().st_size:
            with marker.open("rb") as f:
                reason = f.read(50).decode("ascii", "ignore")
            if reason.startswith("startup:"):
                raise Failure(
                    "Local MCP server failed. Check module dependencies and required configuration ("
                    + reason.removeprefix("startup:")
                    + ")",
                    409,
                )
            raise Failure("Unrecorded I/O in local MCP simulation: " + reason, 409)
        return result


async def native_request(data, previous, identity):
    # Only the parent verifies and signs state. A new interpreter owns every
    # SDK task, import and callback. No session can outlive this invocation.
    start = (
        "import sys; sys.path.insert(0,sys.argv[1]); import main; main.native_main()"
    )
    env = {
        k: v
        for k, v in os.environ.items()
        if k
        not in (
            "LIVETXT_KEY",
            "LIVETXT_TOKEN",
            "LIVETXT_DEV_KEY",
            "LIVETXT_SESSION_KEY",
            "LIVETXT_ACTION_KEY",
        )
    }
    try:
        child = await asyncio.to_thread(
            run_sdk_child,
            [
                sys.executable,
                "-B",
                "-c",
                start,
                os.path.abspath(os.path.dirname(__file__)),
            ],
            input=encode(
                [data, previous, identity, os.environ.get("LIVETXT_ACTION_KEY")]
            ),
            text=True,
            capture_output=True,
            timeout=90,
            env=env,
        )
        result = json.loads(child.stdout)
    except subprocess.TimeoutExpired:
        raise Failure("SDK turn timed out", 504)
    except ValueError:
        raise Failure("SDK subprocess failed", 502)
    if "error" in result:
        exc = Failure(result["error"], result["status"])
        if DEV and "detail" in result:
            exc.detail = result["detail"]
        raise exc
    return result["state"], result["events"]


def native_main():
    # Discard user stdout on the protocol pipe. Terminate at the boundary
    # without running application shutdown handlers on a suspended task.
    turn = None
    channel = os.dup(1)
    os.dup2(2, 1)
    try:
        data, previous, identity, action_key = json.load(sys.stdin)
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        turn = Turn(data, NS(LIVETXT_ACTION_KEY=action_key), previous, identity, None)
        result = loop.run_until_complete(asyncio.wait_for(turn._run(), 80))
        if turn.fault:
            raise turn.fault
        if getattr(turn, "mcp_pending", False) or (
            hasattr(turn, "http_slot") and turn.http_slot.locked()
        ):
            turn.reject(Failure("HTTP outcome unknown. Retry the same input ID.", 503))
        if data.get("require_mcp_tool") and not getattr(
            turn, "required_mcp_ack", False
        ):
            turn.reject(
                Failure(
                    "Required MCP tool did not acknowledge this turn. Check the service before retrying.",
                    409,
                )
            )
        turn.verify_appends()
        if hasattr(turn, "sqlite_export"):
            result["sqlite_image"] = turn.sqlite_export()
        if DEV and SIMULATION and "model_frames" in data:
            result["_unused_frames"] = sum(1 for _ in turn.frames)
        payload = encode(dict(state=result, events=turn.events))
    except Exception as exc:
        fault = getattr(turn, "fault", None) or exc
        if isinstance(fault, ModuleNotFoundError):
            missing = fault.name
            fault = Failure(
                "SDK dependency unavailable. Check the application bundle and requirements.",
                503,
            )
            if DEV and missing:
                fault.detail = f"Missing module: {missing[:160]}"
        body, status = error(fault)
        payload = encode(dict(body, status=status))
    if getattr(turn, "read_children", None):
        reap_read_children(turn.read_children)
    with os.fdopen(channel, "w") as dest:
        dest.write(payload)
    os._exit(0)


def sdk_modules(turn):
    import livekit
    from livekit import agents
    from livekit.agents import llm

    turn.fault = None

    async def wait_for_close(session, event):
        room_wait = session is turn.ctx.room
        if (
            not room_wait
            and session is not getattr(turn, "session", None)
            or not isinstance(event, asyncio.Event)
            or event.is_set()
        ):
            return await event.wait()
        if room_wait:
            if not hasattr(turn, "session"):
                turn.reject(Failure("Room disconnect wait before session start", 409))
            turn.disconnect_latch = event
        if not turn.close_ready.done():
            turn.close_ready.set_result(None)
        return await event.wait()

    turn.wait_for_close = wait_for_close
    turn.env.LIVETXT_ACTION_URLS = os.environ.get("LIVETXT_ACTION_URLS")
    turn.env.LIVETXT_EVENT_URL = os.environ.get("LIVETXT_EVENT_URL")
    turn.env.LIVETXT_SETUP_URL = os.environ.get("LIVETXT_SETUP_URL")
    turn.env.LIVETXT_ACTION_URL = os.environ.get("LIVETXT_ACTION_URL")
    turn.env.LIVETXT_MCP_RECEIPT_URL = os.environ.get("LIVETXT_MCP_RECEIPT_URL")
    turn.env.LIVETXT_MCP_PROGRESS = os.environ.get("LIVETXT_MCP_PROGRESS")
    turn.env.LIVETXT_MCP_URL = os.environ.get("LIVETXT_MCP_URL")
    turn.action_routes = action_routes(turn.env)
    turn.env.LIVETXT_WARM_TRANSFER = os.environ.get("LIVETXT_WARM_TRANSFER")
    custom = (
        None
        if SIMULATION
        else provider_config(
            NS(**{k: v for k, v in os.environ.items() if k.startswith("LIVETXT_")})
        )
    )

    if (
        not SIMULATION
        and not custom
        and os.getenv("OPENAI_API_KEY")
        and os.getenv("LIVETXT_MODEL")
    ):
        custom = (
            "https://api.openai.com/v1",
            os.environ["LIVETXT_MODEL"],
            os.environ["OPENAI_API_KEY"],
        )
    turn.override_provider = bool(custom)
    if custom:
        # OpenAI builds its user agent lazily. Cache Python's platform probe
        # (which may run uname) before installing the project process guard.
        import platform

        platform.platform()

    # This process executes exactly one trusted project request. The audit
    # hook lives only until _exit and does not modify the HTTP server.
    fixture = DEV and SIMULATION and TARGET == "python" and "SDK_FIXTURE" in globals()

    offline = globals().get("OFFLINE_SDK", False)

    local_stdio = "LOCAL_STDIO" in globals()
    mapped_stdio = "MCP_HTTP_MODULE" in globals()
    http_clients = "install_requests" in globals() or "install_aiohttp" in globals()
    if local_stdio:
        turn.stdio_commands = {
            name: (
                sys.executable,
                "-I",
                "-B",
                "-c",
                read_boot(STDIO_BOOT) if name in STDIO_READS else STDIO_BOOT,
                name,
                *sys.path,
            )
            for name in LOCAL_STDIO
        }

    def replay_guard(event, args):
        if mapped_stdio and event in {
            "subprocess.Popen",
            "os.system",
            "os.exec",
            "os.posix_spawn",
        }:
            turn.reject(
                Failure("Subprocess unavailable for HTTP-bound MCP agents", 409)
            )
        if local_stdio and event == "subprocess.Popen":
            if (
                args[0] == sys.executable
                and tuple(args[1]) in turn.stdio_commands.values()
            ):
                return
            turn.reject(Failure("Unrecognized local MCP command", 409))
        if "SESSION_SQLITE" in globals() and event in (
            "os.mkdir",
            "sqlite3.enable_load_extension",
            "sqlite3.load_extension",
        ):
            turn.reject(
                Failure("Unsupported operation with session SQLite: " + event, 409)
            )
        if event == "sqlite3.connect" and "SESSION_SQLITE" in globals():
            if getattr(turn, "sqlite_uri", None) and args[0] == turn.sqlite_uri:
                return
            turn.reject(Failure("Undeclared SQLite connection", 409))
        replay = turn.journal.replaying
        if not replay and not fixture and not offline:
            return
        if offline and event in {
            "socket.getaddrinfo",
            "socket.gethostbyname",
            "socket.gethostbyaddr",
            "socket.getnameinfo",
        }:
            turn.fail(Failure("DNS is unavailable in offline SDK mode", 409))
        if fixture and event in {"socket.connect", "socket.getaddrinfo"}:
            address = args[1][0] if event == "socket.connect" else args[0]
            if address not in ("127.0.0.1", "::1"):
                turn.fail(Failure("Local fixture denied non-loopback access", 409))
            if not replay:
                return
        if event == "open":
            if isinstance(args[0], int) or not (
                args[2]
                & (os.O_CREAT | os.O_WRONLY | os.O_RDWR | os.O_TRUNC | os.O_APPEND)
            ):
                return
        elif event not in {
            "sqlite3.connect",
            "socket.connect",
            "socket.sendto",
            "subprocess.Popen",
            "os.system",
            "os.remove",
            "os.rename",
            "os.truncate",
            "os.rmdir",
            "os.link",
            "os.symlink",
            "os.exec",
            "os.posix_spawn",
        }:
            return
        scope = (
            "offline SDK" if offline else ("SDK replay" if replay else "local fixture")
        )
        turn.fault = Failure(f"Unrecorded I/O during {scope}: {event}", 409)
        raise turn.fault

    if (
        turn.journal.replaying
        or fixture
        or offline
        or local_stdio
        or mapped_stdio
        or "SESSION_SQLITE" in globals()
    ):
        sys.addaudithook(replay_guard)

    def fault(exc):
        turn.fault = turn.fault or exc

    def proxy(module, **overrides):
        view = ModuleType(module.__name__)
        vars(view).update(vars(module))
        vars(view).update(overrides)
        return view

    if "SESSION_SQLITE" in globals():
        install_session_database(turn, proxy, SESSION_SQLITE, Failure)

    class Stream(llm.LLMStream):
        async def _run(self):
            model = self._llm
            if turn.fault or getattr(turn, "abort_generation", False):
                return
            try:
                if local_stdio or mapped_stdio or http_clients:
                    await turn.settle_children()
                context = [
                    [
                        item.type,
                        getattr(item, "role", None),
                        getattr(item, "text_content", None),
                        getattr(item, "name", None),
                        getattr(item, "arguments", None),
                        getattr(item, "output", None),
                    ]
                    for item in self._chat_ctx.items
                ]
                key = [
                    context,
                    [
                        getattr(getattr(t, "info", t), "name", type(t).__qualname__)
                        for t in self._tools
                    ],
                ]
                if turn.journal.replaying:
                    chunks = await turn.journal.replay_result("sdk.model", key)
                elif DEV and SIMULATION:
                    frame = next(turn.frames, None)
                    if isinstance(frame, str):
                        delta = llm.ChoiceDelta(content=frame)
                    elif isinstance(frame, dict):
                        batch = frame.get("calls", [frame])
                        if not isinstance(batch, list) or not 1 <= len(batch) <= 16:
                            raise Failure("Invalid tool batch")
                        delta = llm.ChoiceDelta(
                            content=frame.get("content"),
                            tool_calls=[
                                llm.FunctionToolCall(
                                    name=call["name"],
                                    arguments=encode(call["args"]),
                                    call_id=turn.call_id() + str(i),
                                )
                                for i, call in enumerate(batch)
                            ],
                        )
                    else:
                        raise Failure("Missing SDK model frame")
                    chunks = [
                        llm.ChatChunk(
                            id=str(turn.journal.cursor), delta=delta
                        ).model_dump(mode="json")
                    ]
                    turn.journal.record("sdk.model", key, chunks)
                else:
                    if custom and not getattr(model, "overridden", False):
                        try:
                            from livekit.plugins.openai import LLM as Provider
                        except ImportError:
                            raise Failure(
                                "Install livekit-plugins-openai for a custom SDK provider",
                                503,
                            )
                        base, name, provider_key = custom
                        model.source = Provider(
                            model=name,
                            base_url=base,
                            api_key=provider_key,
                            **(
                                {"temperature": 0}
                                if urlsplit(base).hostname
                                in ("127.0.0.1", "localhost", "::1")
                                else {}
                            ),
                            timeout=60.0,
                            parallel_tool_calls=False,
                        )
                        model.overridden = True
                    if isinstance(model.source, str):
                        model.source = agents.inference.llm_from_model_string(
                            model.source
                        )
                    if model.source is None:
                        raise Failure("No SDK model configured", 503)
                    # Reserve the journal slot at dispatch. Background callbacks
                    # can read the clock while the provider is streaming. A cold
                    # replay has no network wait, so completion order is unstable.
                    chunks = []
                    turn.journal.record("sdk.model", key, chunks)
                    async with model.source.chat(
                        chat_ctx=self._chat_ctx,
                        tools=self._tools,
                        conn_options=self._conn_options,
                        **self.options,
                    ) as upstream:
                        async for chunk in upstream:
                            chunks.append(chunk.model_dump(mode="json"))
                for chunk in chunks:
                    self._event_ch.send_nowait(llm.ChatChunk.model_validate(chunk))
            except agents.APIError:
                fault(Failure("SDK provider failed", 502))
            except Exception as exc:
                fault(exc)

    class Model(llm.LLM):
        def __init__(self, source):
            super().__init__()
            if (DEV and SIMULATION) or custom:
                source = None
            elif source is not None and not isinstance(source, (llm.LLM, str)):
                raise Failure("Unsupported native model type")
            self.source = source

        def chat(
            self,
            *,
            chat_ctx,
            tools=None,
            conn_options=agents.APIConnectOptions(),
            **opts,
        ):
            stream = Stream(
                self, chat_ctx=chat_ctx, tools=tools or [], conn_options=conn_options
            )
            stream.options = opts
            return stream

    def options(kw, session=False):
        model = kw.get("llm")
        if realtime_model(model) or isinstance(model, llm.RealtimeModel):
            turn.fail(
                Failure("Realtime model requires a text LLM before activation", 422)
            )
        for attr in (
            "expressive",
            "stt_context_options",
            "vad",
            "tts",
            "stt",
            "turn_detection",
            "turn_handling",
        ):
            kw.pop(attr, None)
        if kw.get("llm") is agents.NOT_GIVEN:
            kw.pop("llm")
        if session or "llm" in kw:
            kw["llm"] = Model(kw.get("llm"))
        return kw

    def guard_close_node(node):
        # Inspect the final node output. A custom node can add, split or remove
        # provider calls. The SDK starts tools while chunks are still arriving.
        from functools import wraps

        @wraps(node)
        def checked(chat_ctx, tools, model_settings):
            response = node(chat_ctx, tools, model_settings)
            if asyncio.iscoroutine(response):

                async def awaited():
                    result = await response
                    return (
                        stream(result, tools)
                        if hasattr(result, "__aiter__")
                        else result
                    )

                return awaited()
            return (
                stream(response, tools) if hasattr(response, "__aiter__") else response
            )

        async def stream(response, tools):
            buffered = []
            names = []
            try:
                async for chunk in response:
                    delta = getattr(chunk, "delta", None)
                    calls = getattr(delta, "tool_calls", None) or ()
                    if calls and getattr(turn, "ending_text", False):
                        turn.reject(Failure("Tool requested after text closure", 409))
                    names.extend(c.name for c in calls)
                    if (
                        len(names) > 1
                        and "end_call" in names
                        and any(
                            isinstance(
                                getattr(getattr(t, "_func", None), "__self__", None),
                                TextEndCall,
                            )
                            for t in tools
                        )
                    ):
                        turn.reject(
                            Failure(
                                "EndCallTool must be the only tool in its batch", 409
                            )
                        )
                    if not names:
                        yield chunk
                    elif len(buffered) >= 4096:
                        turn.reject(
                            Failure("Too many chunks after tool selection", 413)
                        )
                    else:
                        buffered.append(chunk)
                for chunk in buffered:
                    yield chunk
            finally:
                if hasattr(response, "aclose"):
                    await resolve(response.aclose())

        return checked

    class TextHistory:
        def __init__(self, **kw):
            self._text_servers = kw.pop("mcp_servers", agents.NOT_GIVEN)
            tools = list(kw.get("tools") or [])
            self._text_toolsets = [t for t in tools if isinstance(t, MCPToolset)]
            if tools:
                kw["tools"] = [t for t in tools if not isinstance(t, MCPToolset)]
            super().__init__(**kw)
            # Wrap inherited nodes and any later instance-level replacement.
            if "llm_node" not in vars(self):
                self.llm_node = self.llm_node

        def __setattr__(self, name, value):
            if name == "llm_node" and callable(value):
                value = guard_close_node(value)
            super().__setattr__(name, value)

        async def update_tools(self, tools):
            if self._activity is None:
                self._text_toolsets = [t for t in tools if isinstance(t, MCPToolset)]
                self._text_bound = False
                return await super().update_tools(
                    [t for t in tools if not isinstance(t, MCPToolset)]
                )
            expanded = await session_tools(
                turn,
                tools,
                llm.function_tool,
                llm.ToolError,
                existing=self.session.tools,
            )
            await super().update_tools(expanded)

        @property
        def chat_ctx(self):
            # Resuming after a task appends a configuration record to the SDK
            # context. Keep it in session.history, outside the dialogue view.
            ctx = super().chat_ctx
            return type(ctx)(
                [item for item in ctx.items if item.type != "agent_config_update"]
            )

    class Agent(TextHistory, agents.Agent):
        def __init__(self, **kw):
            super().__init__(**options(kw))

    Result = typing.TypeVar("Result")

    class Task(TextHistory, agents.AgentTask[Result]):
        def __init__(self, **kw):
            super().__init__(**options(kw))

    UserData = typing.TypeVar("UserData")

    class Session(agents.AgentSession[UserData]):
        def __init__(self, **kw):
            self._text_servers = kw.pop("mcp_servers", None)
            super().__init__(**options(kw, True))
            self._text_handles = []
            self._text_pending = []
            self._pending_say = set()
            turn.journal.pending_speech = lambda: any(
                not h.done() for h in self._pending_say
            )
            self._text_activations = {}

            @self.on("conversation_item_added")
            def remember_activation(ev):
                if ev.item.type == "agent_handoff":
                    # SDK agent IDs can be customized or reused. Capture the
                    # actual class now and emit in history order at turn end.
                    self._text_activations[ev.item.id] = type(self.current_agent).__name__

            self._turn_context = None

        def emit(self, event, arg):
            if event == "tool_execution_updated" and hasattr(turn, "event_clock"):
                # Application listeners can include SDK-generated timestamps in
                # signed audit events. Restore them before dispatch to listeners.
                stamp = sample("sdk.tool_time", lambda: arg.created_at, arg.update.type)
                arg = arg.model_copy(update={"created_at": stamp})
            return super().emit(event, arg)

        def generate_reply(self, **kwargs):
            if self._turn_context is not None:
                kwargs.setdefault("chat_ctx", self._turn_context)
                self._turn_context = None
            handle = super().generate_reply(**kwargs)
            self._text_handles.append(handle)
            return handle

        async def flush_text(self):
            # Detached greetings and hook speech may outlive the captured run.
            # A parent waiting on an AgentTask must stay suspended instead.
            for handle in self._text_handles:
                if (
                    isinstance(self.current_agent, agents.AgentTask)
                    and not self.current_agent.done()
                ):
                    break
                if not handle.done():
                    await handle
            if turn.fault:
                raise turn.fault
            entered = getattr(self._activity, "_on_enter_task", None)
            if entered and entered.done() and not entered.cancelled():
                entered.result()

        def say(self, text, **kwargs):
            pieces = []
            if isinstance(text, str):
                pieces.append(text)
            elif hasattr(text, "__aiter__") and not kwargs.get("add_to_chat_ctx", True):

                async def capture(source):
                    async for part in source:
                        pieces.append(part)
                        yield part

                text = capture(text)
            handle = super().say(text, **kwargs)
            self._pending_say.add(handle)
            handle.add_done_callback(self._pending_say.discard)
            self._text_handles.append(handle)
            if not kwargs.get("add_to_chat_ctx", True):

                def delivered(done):
                    if not done.interrupted:
                        self._text_pending.append(
                            (len(self.history.items), "message", {"text": "".join(pieces)})
                        )

                handle.add_done_callback(delivered)
            return handle

        async def drain(self):
            # A tool cannot await its own completion. sdk_finish drains the run.
            if getattr(self, "_closing_text", False):
                await super().drain()

        def update_agent(self, agent):
            if getattr(turn, "ending_text", False):
                turn.reject(Failure("Cannot hand off during text closure", 409))
            return super().update_agent(agent)

        def shutdown(self, *, drain=True):
            if not drain:
                turn.abort_generation = True
                for handle in self._text_handles:
                    if not handle.done():
                        handle.interrupt(force=True)
            turn.journal.request["end"] = True

        async def aclose(self):
            self.shutdown()

        async def finish_text(self):
            self._closing_text = True
            await super().aclose()

        async def _update_activity(self, agent, **kwargs):
            if not getattr(agent, "_text_bound", False):
                servers = getattr(agent, "_text_servers", agents.NOT_GIVEN)
                if servers is agents.NOT_GIVEN:
                    servers = self._text_servers
                extra = [*getattr(agent, "_text_toolsets", ()), *legacy_tools(servers)]
                if extra or any(getattr(t, "_livetxt_mcp", False) for t in self.tools):
                    agent._tools = await session_tools(
                        turn,
                        [*agent.tools, *extra],
                        llm.function_tool,
                        llm.ToolError,
                        existing=self.tools,
                    )
                    agent._text_bound = True
            return await super()._update_activity(agent, **kwargs)

        @property
        def room_io(self):
            if hasattr(self, "_text_room_io"):
                return self._text_room_io
            return super().room_io

        async def start(self, agent, **kwargs):
            if hasattr(turn, "session"):
                raise Failure("Multiple sessions per turn unsupported")
            self._tools = await session_tools(
                turn, self.tools, llm.function_tool, llm.ToolError
            )
            turn.verify_setup()
            if kwargs.get("room") is turn.ctx.room:
                self._text_room_io = NS(
                    linked_participant=await turn.ctx.wait_for_participant()
                )
            turn.session = self

            @self.on("error")
            def failed(ev):
                fault(Failure("SDK provider failed", 502))

            turn.start_result = await super().start(
                agent=agent, capture_run=True, record=False
            )
            return turn.start_result if kwargs.get("capture_run") else None

    def register(server, **kwargs):
        entry = getattr(server, "_entrypoint_fnc", None) or getattr(
            server, "entrypoint_fnc", None
        )
        if not entry:
            raise Failure("No registered SDK job")
        turn.server = NS(
            entrypoint_fnc=entry,
            job_executor_type=getattr(server, "job_executor_type", None)
            or getattr(server, "_job_executor_type", None),
            prewarm_fnc=getattr(server, "prewarm_fnc", None)
            or getattr(server, "setup_fnc", None),
        )

    sim = DEV and SIMULATION
    inference = proxy(
        agents.inference, STT=Options, TTS=Options, VAD=Options, TurnDetector=Options
    )

    from livekit.agents import beta

    class TextEndCall(beta.EndCallTool):
        # Keep the SDK's model-facing schema, flags and custom instructions.
        # Only the actual room operation is unavailable to a text session.
        async def _end_call(self, ctx: agents.RunContext):
            turn.begin_text_close()
            try:
                output = await super()._end_call(ctx)
                return turn.finish_close_tool(output, agents.Agent)
            except Failure as exc:
                turn.reject(exc)
            except Exception:
                turn.reject(Failure("EndCallTool callback failed", 409))

        def _on_session_close(self, ev):
            # The text runner owns shutdown callbacks. Never register the
            # SDK's room deletion callback or terminate a LiveKit process.
            pass

    class TextTransfer:
        def __init__(self, *args, **kwargs):
            pass

        def __await__(self):
            return turn.transfer().__await__()

    class MCPNamespace(NS):
        def __getattr__(self, key):
            if key == "MCPToolResultContext":
                return agents.mcp.MCPToolResultContext
            raise AttributeError(key)

    text_mcp = MCPNamespace(
        MCPToolOptions=dict,
        MCPToolset=MCPToolset,
        MCPServerHTTP=MCPServerHTTP,
        MCPServerStdio=MCPServerStdio,
    )
    interface = proxy(
        agents,
        mcp=text_mcp,
        llm=proxy(llm, mcp=text_mcp),
        beta=proxy(
            beta,
            workflows=proxy(
                beta.workflows,
                warm_transfer=proxy(
                    beta.workflows.warm_transfer,
                    WarmTransferTask=TextTransfer,
                    TwilioConnectorWarmTransferTask=TextTransfer,
                ),
                WarmTransferTask=TextTransfer,
                TwilioConnectorWarmTransferTask=TextTransfer,
            ),
            EndCallTool=TextEndCall,
            tools=proxy(
                beta.tools,
                EndCallTool=TextEndCall,
                end_call=proxy(beta.tools.end_call, EndCallTool=TextEndCall),
            ),
        ),
        stt=proxy(agents.stt, FallbackAdapter=Options),
        tts=proxy(agents.tts, FallbackAdapter=Options),
        BackgroundAudioPlayer=SilentAudio,
        Agent=Agent,
        AgentSession=Session,
        AgentTask=Task,
        get_job_context=lambda required=True: turn.ctx,
        cli=proxy(agents.cli, run_app=register),
        inference=inference,
        job=proxy(agents.job, get_job_context=lambda required=True: turn.ctx),
    )
    # Keep request types available to mixed voice/text projects. Never give
    # application imports the client that can perform room or SIP operations.
    from livekit import api

    class InactiveClient:
        # No retained arguments, credentials, transport or service handles.
        __slots__ = ()

        async def aclose(self):
            pass

        def __getattr__(self, name):
            turn.reject(Failure("LiveKit server API unavailable in text mode", 409))

    def deny_client(*args, **kwargs):
        if globals().get("GUARD_IO") and turn.booting and not hasattr(turn, "session"):
            return InactiveClient()
        turn.reject(Failure("LiveKit server API unavailable in text mode", 409))

    def gather(*items, return_exceptions=False):
        # Joining already scheduled work introduces no new tasks. Permit
        # asynchronous closers only for explicit best-effort cleanup.
        def supported(item):
            return isinstance(item, asyncio.Future) or (
                return_exceptions is True
                and inspect.iscoroutine(item)
                and item.cr_code.co_name == "aclose"
            )

        # A single best-effort update has no sibling effects to reorder.
        # Keep this exception within network-disabled offline simulation.
        if (
            offline
            and len(items) == 1
            and return_exceptions is True
            and inspect.iscoroutine(items[0])
        ):
            return asyncio.gather(*items, return_exceptions=True)
        if not all(map(supported, items)):
            for item in items:
                if (
                    inspect.iscoroutine(item)
                    and inspect.getcoroutinestate(item) == inspect.CORO_CREATED
                ):
                    item.close()
            turn.reject(
                Failure(
                    "Concurrent coroutine scheduling unavailable in SDK replay", 409
                )
            )
        return asyncio.gather(*items, return_exceptions=return_exceptions)

    turn.modules["asyncio"] = proxy(asyncio, gather=gather)
    api_view = proxy(api, LiveKitAPI=deny_client)
    api_view.livekit_api = proxy(api.livekit_api, LiveKitAPI=deny_client)
    turn.modules["livekit"] = proxy(livekit, agents=interface, api=api_view)
    # Only imports made by bundled application modules use this clock.
    # The SDK, network timeouts and event loop must keep real time.
    import datetime
    import time
    import uuid

    def sample(kind, generate, *args):
        if hasattr(turn, "event_clock") and kind in ("time.time", "datetime.now"):
            try:
                task = asyncio.current_task()
            except RuntimeError:  # Synchronous application thread
                task = None
            if task in turn.event_clock:
                return turn.sample_event_clock(task, kind, args, generate)
        try:
            return turn.journal.record(
                kind, list(args), None if turn.journal.replaying else generate()
            )
        except Failure as exc:
            turn.reject(exc)

    last_tick = None
    offset = None
    reads = 0

    def clock_read(monotonic, kind="time.monotonic"):
        nonlocal reads, last_tick, offset
        if not turn.journal.replaying:
            reads += 1
            if reads > 1024:
                turn.reject(Failure("Too many application clock reads", 413))
        if not monotonic:
            return sample("time.time", time.time)

        def live_tick():
            nonlocal offset
            raw, wall = time.monotonic(), time.time()
            if offset is None:
                # Monotonic epochs can differ across hosts. Bridge the idle
                # interval once, then use only the local monotonic clock.
                offset = 0.0
                if last_tick is not None:
                    previous, at = last_tick
                    offset = previous + max(0.0, wall - at) - raw
            return [raw + offset, wall]

        last_tick = sample(kind, live_tick)
        return last_tick[0]

    turn.modules["time"] = proxy(
        time,
        time=lambda: clock_read(False),
        monotonic=lambda: clock_read(True),
        perf_counter=(
            (lambda: clock_read(True, "time.perf_counter"))
            if turn.env.LIVETXT_EVENT_URL
            else time.perf_counter
        ),
    )

    class Clock(datetime.datetime):
        @classmethod
        def now(cls, tz=None):
            stamp = sample(
                "datetime.now",
                lambda: datetime.datetime.now(datetime.timezone.utc).timestamp(),
                str(tz),
            )
            return cls.fromtimestamp(stamp, tz)

        @classmethod
        def utcnow(cls):
            return cls.fromisoformat(
                sample(
                    "datetime.utcnow",
                    lambda: (
                        datetime.datetime.now(datetime.timezone.utc)
                        .replace(tzinfo=None)
                        .isoformat()
                    ),
                )
            )

    def new_uuid():
        return uuid.UUID(hex=sample("uuid.uuid4", lambda: uuid.uuid4().hex))

    turn.modules["uuid"] = proxy(uuid, uuid4=new_uuid)
    turn.modules["datetime"].datetime = Clock
    if offline:
        import secrets

        def recorded(kind, make):
            def sample(*args, **kw):
                return turn.journal.record(
                    kind,
                    [args, kw],
                    None if turn.journal.replaying else make(*args, **kw),
                )

            return sample

        interface.utils = proxy(
            agents.utils, shortuuid=recorded("sdk.id", agents.utils.shortuuid)
        )
        turn.modules["secrets"] = proxy(
            secrets, choice=recorded("secrets.choice", secrets.choice)
        )
        import random

        class RecordedRandom(random.Random):
            def seed(self, a=None, version=2):
                if a is None:
                    a = recorded("random.seed", secrets.randbits)(128)
                return super().seed(a, version)

        turn.modules["random"].Random = RecordedRandom

        if any("apsw" in s.co_names for s in PROGRAMS.values()):
            import apsw

            class MemoryConnection(apsw.Connection):
                def __init__(self, filename, *args, **kwargs):
                    if filename != ":memory:":
                        turn.fail(Failure("Offline SDK requires in-memory SQLite", 409))
                    super().__init__(filename, *args, **kwargs)
                    self.set_authorizer(self._authorize)

                def _authorize(self, op, *rest):
                    return (
                        apsw.SQLITE_DENY if op == apsw.SQLITE_ATTACH else apsw.SQLITE_OK
                    )

                def deserialize(self, *args, **kwargs):
                    # SQLite implements deserialize through an internal ATTACH.
                    self.set_authorizer(None)
                    try:
                        return super().deserialize(*args, **kwargs)
                    finally:
                        self.set_authorizer(self._authorize)

            turn.modules["apsw"] = proxy(apsw, Connection=MemoryConnection)
    if sim or custom:

        class DirectModel(Model):
            def __init__(self, *args, **kwargs):
                if realtime_model(kwargs.get("model", args[0] if args else None)):
                    turn.fail(
                        Failure(
                            "Realtime model requires a text LLM before activation", 422
                        )
                    )
                super().__init__(None)

            @classmethod
            def with_ollama(cls, **kwargs):
                return cls(**kwargs)

            with_groq = with_ollama
            with_openrouter = with_ollama

        inference.LLM = DirectModel
        if sim:
            turn.voice_plugins.aws = NS(LLM=DirectModel)
            turn.voice_plugins.baseten = NS(LLM=DirectModel)
        for name in ("openai", "anthropic", "google", "groq"):
            getattr(turn.voice_plugins, name).LLM = DirectModel
        turn.modules["livekit"].plugins = turn.voice_plugins
    interface.voice = proxy(
        agents.voice,
        Agent=Agent,
        AgentSession=Session,
        AgentTask=Task,
        agent=proxy(agents.voice.agent, Agent=Agent, AgentTask=Task),
        agent_session=proxy(agents.voice.agent_session, AgentSession=Session),
    )

    if local_stdio or mapped_stdio or http_clients or globals().get("OMIT_VOICE_TIMERS"):
        track_mcp_tasks(turn)
    if globals().get("GUARD_IO"):

        def deny_aws(name):
            if name.startswith("__"):
                raise AttributeError(name)
            turn.reject(Failure("AWS access is unavailable under --guard-io", 409))

        aws = ModuleType("boto3")
        aws.__getattr__ = deny_aws
        turn.modules["boto3"] = aws
    if "install_requests" in globals():
        install_requests(turn)
    if "install_aiohttp" in globals():
        install_aiohttp(turn)
    if mapped_stdio:
        install_mcp_http(turn, proxy)
    elif local_stdio:
        local_stdio_modules(turn, proxy)
    if "APPEND_EVENT" in globals():
        turn.modules["aiofiles"] = append_adapter(turn, APPEND_EVENT)
    if fixture:
        scope = {"__name__": "__livetxt_fixture__", "Failure": Failure}
        exec(compile(SDK_FIXTURE, "<local SDK fixture>", "exec"), scope)
        scope["install"](turn)


async def sdk_finish(turn):
    session = turn.session
    emitted = set()

    async def settle(result):
        await result
        if turn.fault:
            raise turn.fault

    await settle(turn.start_result)
    await session.flush_text()
    while True:
        req = turn.journal.request
        if req["input"] and not hasattr(turn, "shutdown_reason"):
            from livekit.agents import StopResponse, llm

            active = session.current_agent
            message = llm.ChatMessage(role="user", content=[req["input"]])
            context = active.chat_ctx.copy()
            before = context.to_dict()
            try:
                await active.on_user_turn_completed(context, message)
            except StopResponse:
                update = session._update_activity_atask
                if update is not None:
                    await update
            else:
                if before != context.to_dict():
                    session._turn_context = context
                await settle(session.run(user_input=message.text_content or ""))
        await session.flush_text()
        if hasattr(turn, "settle_children"):
            await turn.settle_children()
        from livekit.agents import AgentTask

        waiting = (
            isinstance(session.current_agent, AgentTask)
            and not session.current_agent.done()
        )
        agent = type(session.current_agent).__name__
        if req.get("end"):
            if waiting:
                raise Failure("Task still pending", 409)
            await session.finish_text()
            await turn.disconnect_room()
            if hasattr(turn, "disconnect_latch") and not turn.disconnect_latch.is_set():
                turn.reject(
                    Failure("Room disconnect callback did not release the job", 409)
                )
        items = session.history.items
        calls = {item.call_id: item for item in items if item.type == "function_call"}
        pending = session._text_pending
        for index, item in enumerate(items):
            while pending and pending[0][0] <= index:
                _, kind, fields = pending.pop(0)
                turn.event(kind, **fields)
            if item.id in emitted:
                continue
            emitted.add(item.id)
            if item.id in session._text_activations:
                turn.event("agent_changed", agent=session._text_activations.pop(item.id))
            elif item.type == "message" and item.role == "assistant":
                turn.event("message", text=item.text_content)
            elif item.type == "function_call_output":
                call = calls.get(item.call_id)
                try:
                    args = json.loads(call.arguments) if call else {}
                except ValueError:
                    args = {}
                # Provider-generated call IDs may differ during replay.
                turn.event(
                    "tool",
                    name=item.name,
                    args=args,
                    output=item.output,
                    is_error=item.is_error,
                )
                if not turn.journal.replaying:
                    turn.events[-1]["call_id"] = item.call_id
        while pending:
            _, kind, fields = pending.pop(0)
            turn.event(kind, **fields)
        userdata = public_data(getattr(session, "_userdata", None))
        if hasattr(turn, "sqlite_checkpoint"):
            turn.sqlite_checkpoint()
        if hasattr(turn, "finish_events"):
            await turn.finish_events()
        turn.journal.record("sdk.boundary", [agent, userdata, waiting])
        if not turn.journal.advance():
            break
    history = session.history.to_dict()
    session._text_pending = None  # Shutdown callbacks emit directly.
    if req.get("end"):
        # Finish the worker's own cleanup before shutdown callbacks and state commit.
        await turn.entry_task
        for cb in turn.callbacks:
            await resolve(
                cb(turn.close_reason())
                if inspect.signature(cb).parameters
                else cb()
            )
        userdata = public_data(getattr(session, "_userdata", None))
        if hasattr(turn, "finish_events"):
            await turn.settle_children()
            await turn.finish_events()
        turn.event("closed")
    return dict(
        mode="replay",
        engine="sdk",
        setup=turn.setup,
        **({"mcp_setup": turn.mcp_setup} if turn.mcp_setup else {}),
        journal=turn.journal.save(),
        agent=agent,
        history=history,
        userdata=userdata,
        closed=bool(req.get("end")),
        waiting=waiting,
    )


async def sdk_entry(turn):
    # The child owns all entrypoint resources until the signed turn boundary.
    turn.close_ready = asyncio.get_running_loop().create_future()
    job = asyncio.create_task(turn.server.entrypoint_fnc(turn.ctx))
    await asyncio.wait((job, turn.close_ready), return_when=asyncio.FIRST_COMPLETED)
    if job.done():
        await job
    turn.verify_setup()
    if not hasattr(turn, "session"):
        raise Failure("Entrypoint did not start AgentSession")
    turn.booting = False
    turn.entry_task = job
    return await sdk_finish(turn)


def append_adapter(turn, filename):
    # Every open produces a self-contained fragment. The caller owns delivery.
    from contextlib import asynccontextmanager

    class Fragment:
        def __init__(self):
            self.data = []
            self.size = 0

        async def tell(self):
            return self.size

        async def write(self, text):
            self.size += len(text.encode("utf-8"))
            if self.size > 100000:
                turn.fail(Failure("File event exceeds 100 KB", 413))
            self.data.append(text)
            return len(text)

    @asynccontextmanager
    async def capture(path, mode, *, newline=None, encoding="utf-8"):
        if (
            str(path) != filename
            or mode != "a"
            or newline not in ("", None)
            or encoding != "utf-8"
        ):
            turn.fail(Failure("Unsupported file append destination or mode", 409))
        fragment = Fragment()
        yield fragment
        if fragment.size:
            req = turn.journal.request
            op = digest(
                [
                    conversation_scope(
                        req["channel"], req["conversation"], req["from"], req["to"]
                    ),
                    req["id"],
                    filename,
                ]
            )
            if op in emitted:
                turn.fail(Failure("Only one nonempty append fragment per input", 409))
            emitted.add(op)
            turn.event(
                "file_append", id=op, filename=filename, text="".join(fragment.data)
            )

    emitted = set()
    return NS(open=capture)


class MCPServerStdio:
    """Trusted local launch configuration. Never copied to the turn journal."""

    allowed = None

    def __init__(
        self,
        command,
        args,
        env=None,
        cwd=None,
        client_session_timeout_seconds=5,
        *,
        tool_result_resolver=None,
    ):
        self.resolver = tool_result_resolver
        self.command = command
        self.args = list(args)
        self.env = env
        self.cwd = str(cwd) if cwd is not None else None
        self.timeout = client_session_timeout_seconds


async def native_mcp(turn, toolset):
    """Recreate a transport for live work only. No session IDs survive a turn."""
    server = toolset.server
    if not isinstance(server, (MCPServerHTTP, MCPServerStdio)):
        raise Failure("Unsupported MCP server type")
    metadata = {k: v for k, v in vars(server).items() if k != "resolver"}
    identity = digest([toolset.id, type(server).__name__, metadata])
    journal = turn.journal

    async def exchange(spec=None, args=None):
        if turn.fault:
            raise turn.fault
        bound = isinstance(server, MCPServerHTTP) and server.url == getattr(
            turn.env, "LIVETXT_MCP_RECEIPT_URL", None
        )
        progress = bool(
            spec and (toolset.options.get(spec["name"]) or {}).get("report_progress")
        )
        key = [identity, spec, args, progress]
        kind = "mcp.invoke" if spec else "mcp.list"
        if journal.replaying:
            try:
                return journal.record(kind, key)
            except Failure as exc:
                turn.fail(exc)
        try:
            from mcp import ClientSession, types as protocol
            from livekit.agents import mcp as sdk
        except ImportError:
            turn.fail(Failure("Install the MCP SDK extra for this connection", 503))
        try:
            if isinstance(server, MCPServerStdio):
                remote = sdk.MCPServerStdio(
                    server.command, server.args, server.env, server.cwd
                )
            else:

                class Remote(sdk.MCPServerHTTP):
                    def _create_http_client(self, *args, **kwargs):
                        client = super()._create_http_client(*args, **kwargs)

                        if bound:
                            client.follow_redirects = False
                            client.max_redirects = 0

                            async def checked(response):
                                if "x-livetxt-signature" in response.request.headers:
                                    check_mcp_status(turn, response.status_code)

                            client.event_hooks["response"].append(checked)

                        async def attach(request):
                            if bound:
                                if (
                                    request.method == "POST"
                                    and json.loads(request.content).get("method")
                                    == "tools/call"
                                ):
                                    if str(request.url) != server.url:
                                        turn.reject(
                                            Failure("MCP receipt endpoint changed", 409)
                                        )
                                    request.headers.update(
                                        mcp_receipt_headers(
                                            turn, server.url, request.content
                                        )
                                    )
                                return
                            if (
                                spec is not None
                                and request.method == "POST"
                                and "idempotency-key" not in request.headers
                                and json.loads(request.content).get("method")
                                == "tools/call"
                            ):
                                request.headers["Idempotency-Key"] = digest(
                                    [
                                        turn.identity,
                                        journal.request["id"],
                                        journal.cursor,
                                        key,
                                    ]
                                )

                        client.event_hooks["request"].append(attach)
                        return client

                remote = Remote(
                    server.url,
                    transport_type=server.transport,
                    headers=dict(server.headers),
                    timeout=server.connect_timeout,
                    sse_read_timeout=server.read_timeout,
                )
            changed = False
            async with remote.client_streams() as streams:
                async with ClientSession(
                    *streams[:2], read_timeout_seconds=server.timeout
                ) as client:
                    await client.initialize()

                    async def page(cursor):
                        params = (
                            protocol.PaginatedRequestParams(cursor=cursor)
                            if cursor
                            else None
                        )
                        result = await client.list_tools(params=params)
                        return result.model_dump(
                            mode="json", by_alias=True, exclude_none=True
                        )

                    catalog = await mcp_catalog(page)
                    visible = [
                        t
                        for t in catalog
                        if server.allowed is None or t["name"] in server.allowed
                    ]
                    if spec is None:
                        value = visible
                    elif [t for t in visible if t["name"] == spec["name"]] != [spec]:
                        changed = True
                    else:
                        updates = []

                        async def collect_update(done, total=None, message=None):
                            if len(updates) <= 64:
                                updates.append([done, total, message])

                        result = await client.call_tool(
                            spec["name"],
                            args,
                            progress_callback=collect_update if progress else None,
                        )
                        value = [
                            result.model_dump(
                                mode="json", by_alias=True, exclude_none=True
                            ),
                            updates,
                        ]
        except Exception:
            if bound and spec:
                turn.reject(
                    Failure("MCP outcome unknown. Retry the same input ID.", 503)
                )
            turn.reject(Failure("MCP connection or request failed", 502))
        if changed:
            turn.fail(Failure("MCP tool unavailable or schema changed", 409))
        if len(encode(value)) > 100000:
            turn.fail(Failure("MCP result exceeds replay budget", 413))
        return journal.record(kind, key, value)

    return await exchange(), exchange


async def resolve_mcp_result(resolver, name, args, result):
    from livekit.agents import mcp
    from mcp.types import CallToolResult

    context = mcp.MCPToolResultContext(
        tool_name=name, arguments=args, result=CallToolResult.model_validate(result)
    )
    return await resolve(resolver(context))
