"""Opt-in SDK simulation transport for local MCP reads and service adapters."""

import asyncio
import json
import os
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING

# Supplied by the generated SDK bundle.
if TYPE_CHECKING:
    from .runtime import Failure, encode, http_adapter  # noqa: TC004 - concatenated into the SDK bundle

    STDIO_READS: dict = {}
    STDIO_SERVICES: dict = {}


# Executed after the child's normal I/O guard is installed. Only bundled
# application imports see the HTTPX adapter. MCP itself keeps its own HTTPX.
_READ_CLIENT = r"""
import asyncio, base64, builtins, datetime, httpx, importlib.machinery, json, socket, threading, types, uuid
_channel = socket.socket(fileno=int(os.environ.pop("LIVETXT_READ_FD")))
_channel.set_inheritable(False)
_channel.settimeout(15)
_stream = _channel.makefile("rb")
_serial = threading.Lock()

def exchange(data, limit=8192):
    with _serial:
        if len(data) > limit:
            data = b'{"oversized":true}'
        _channel.sendall(data + b"\n")
        return json.loads(_stream.readline(160000))

_binding = exchange(b'{"binding":true}').get("service")
if _binding and _binding[0] in sys.modules:
    raise RuntimeError("Service module was already imported")

async def submit_action(payload):
    data=json.dumps({"action":payload},allow_nan=False,ensure_ascii=False,separators=(",",":")).encode()
    packet=await asyncio.to_thread(exchange,data,65536)
    if "receipt" not in packet:
        raise RuntimeError("Service request refused")
    return packet["receipt"]

def sample(kind, zone=None):
    return exchange(json.dumps(dict(sample=kind,zone=zone)).encode())["value"]

class Clock(datetime.datetime):
    @classmethod
    def now(cls,tz=None):
        return cls.fromtimestamp(sample("now",str(tz)),tz)
    @classmethod
    def utcnow(cls):
        return cls.fromtimestamp(sample("utcnow"),datetime.timezone.utc).replace(tzinfo=None)

async def send_read(req):
    data = json.dumps(dict(method=req.method, url=str(req.url),
        headers=list(req.headers.keys()), accept=req.headers.get("accept","*/*"),
        body=bool(await req.aread()))).encode()
    packet = await asyncio.to_thread(exchange, data)
    if "status" not in packet:
        raise httpx.RequestError("Local MCP read refused", request=req)
    return httpx.Response(packet["status"],headers=packet["headers"],
        content=base64.b64decode(packet["content"]),request=req)

def denied(*args,**kw):
    os.write(marker,b"unsupported HTTPX transport")
    os._exit(73)

class ReadClient(httpx.AsyncClient):
    def __init__(self, **kw):
        if any(kw.get(k) for k in ("transport","mounts","proxy","proxies")):
            denied()
        kw.update(transport=httpx.MockTransport(send_read),trust_env=False)
        super().__init__(**kw)

_http = types.ModuleType("httpx")
vars(_http).update(vars(httpx),AsyncClient=ReadClient,Client=denied)
_clock = types.ModuleType("datetime")
vars(_clock).update(vars(datetime),datetime=Clock)
_ids = types.ModuleType("uuid")
vars(_ids).update(vars(uuid),uuid4=lambda:uuid.UUID(hex=sample("uuid4")))
_modules = {"httpx":_http,"datetime":_clock,"uuid":_ids}
def app_import(module, globals=None, locals=None, fromlist=(), level=0):
    if not level and module in _modules:
        return _modules[module]
    return builtins.__import__(module,globals,locals,fromlist,level)

_scope = dict(vars(builtins),__import__=app_import)
class AppLoader(importlib.machinery.SourceFileLoader):
    def exec_module(self, module):
        module.__builtins__ = _scope
        if _binding and module.__name__==_binding[0]:
            module.submit_action=submit_action
            exec(compile(_binding[1],"<local service>","exec"),vars(module))
        else:
            super().exec_module(module)
class AppFinder:
    def find_spec(self, fullname, path, target=None):
        spec = importlib.machinery.PathFinder.find_spec(fullname,path)
        if (spec and isinstance(spec.loader,importlib.machinery.SourceFileLoader)
            and spec.origin.startswith(os.getcwd()+os.sep)):
            spec.loader=AppLoader(fullname,spec.origin)
            return spec
sys.meta_path.insert(0,AppFinder())
"""


def read_boot(boot):
    return boot.replace(
        "sys.addaudithook(audit)", "sys.addaudithook(audit)\n" + _READ_CLIENT
    ).replace(
        "runpy.run_module(name,",
        'runpy.run_module(name, init_globals={"__builtins__": _scope},',
    )


async def service_action(turn, module, active, payload):
    from urllib.parse import urlsplit

    if (
        module not in STDIO_SERVICES
        or not active.get("name")
        or not isinstance(payload, dict)
    ):
        raise Failure("Service actions require a discovered public MCP tool", 409)
    if not turn.journal.request.get("_text_session") or turn.in_setup():
        raise Failure("Service actions require a signed text turn", 403)
    url = turn.env.LIVETXT_ACTION_URL
    endpoint = urlsplit(url or "")
    if endpoint.scheme not in ("http", "https") or endpoint.hostname not in (
        "127.0.0.1",
        "::1",
    ):
        raise Failure("Local MCP services require a loopback action URL", 503)
    async with http_adapter(turn).AsyncClient() as client:
        response = await client.post(
            url,
            json={
                "module": module,
                "service": STDIO_SERVICES[module][0],
                "name": active["name"],
                "arguments": payload,
            },
        )
    return response.json()


async def serve_reads(turn, module, routes, sock, active):
    import base64
    import ssl
    import time
    import uuid

    import httpx

    reader, writer = await asyncio.open_connection(sock=sock, limit=65536)
    try:
        while line := await reader.readline():
            req = json.loads(line)
            if turn.fault:
                raise turn.fault
            if req.get("binding"):
                writer.write(
                    encode({"service": STDIO_SERVICES.get(module)}).encode() + b"\n"
                )
                await writer.drain()
                continue
            if "action" in req:
                receipt = await service_action(turn, module, active, req["action"])
                # LiveKit stringifies dict results in insertion order.
                # Preserve the service's field order on both live and replayed calls.
                writer.write(
                    json.dumps(
                        {"receipt": receipt}, allow_nan=False, separators=(",", ":")
                    ).encode()
                    + b"\n"
                )
                await writer.drain()
                continue
            if req.get("oversized"):
                raise Failure("Local MCP request too large", 413)
            if "sample" in req:
                kind = req["sample"]
                if kind not in ("now", "utcnow", "uuid4"):
                    raise Failure("Unsupported local MCP sample", 409)
                draw = None
                if not turn.journal.replaying:
                    draw = uuid.uuid4().hex if kind == "uuid4" else time.time()
                value = turn.journal.record(
                    "stdio." + kind, [module, req["zone"]], draw
                )
                writer.write(encode({"value": value}).encode() + b"\n")
                await writer.drain()
                continue
            url = req["url"]
            endpoint = url.partition("?")[0]
            if (
                req["method"] != "GET"
                or req["body"]
                or endpoint not in routes
                or "#" in url
                or set(req["headers"])
                - {"host", "accept", "accept-encoding", "user-agent", "connection"}
            ):
                raise Failure("Undeclared local MCP read or unsupported headers", 409)
            # Rebuild application memory by re-entering the real tool. Replay
            # only the external response. Never dispatch a mismatched read.
            journal = turn.journal
            key = [module, url, req["accept"]]
            packet = None
            if not journal.replaying:
                async with (
                    asyncio.timeout(10),
                    httpx.AsyncClient(
                        trust_env=False, verify=ssl.create_default_context(), timeout=8
                    ) as client,
                    client.stream(
                        "GET",
                        url,
                        headers={
                            "accept": req["accept"],
                            "accept-encoding": "identity",
                        },
                    ) as response,
                ):
                    if (
                        response.is_redirect
                        or response.headers.get("content-encoding", "identity")
                        != "identity"
                    ):
                        raise Failure(
                            "Redirect or encoded local MCP response refused", 409
                        )
                    data = bytearray()
                    async for chunk in response.aiter_raw():
                        if len(data) + len(chunk) > 100000:
                            raise Failure("Local MCP response too large", 413)
                        data.extend(chunk)
                    headers = {
                        k: v
                        for k, v in response.headers.items()
                        if k in ("content-type", "content-language")
                    }
                    packet = {
                        "status": response.status_code,
                        "headers": headers,
                        "content": base64.b64encode(data).decode(),
                    }
            value = journal.record("stdio.get", key, packet)
            writer.write(encode(value).encode() + b"\n")
            await writer.drain()
    except Exception as exc:  # noqa: BLE001 - propagate mediator faults to the SDK turn
        turn.fault = turn.fault or (
            exc if isinstance(exc, Failure) else Failure("Local MCP read failed", 502)
        )
        writer.write(b"{}\n")
    finally:
        writer.close()


def reap_read_children(children):
    # The SDK interpreter exits with suspended application tasks. Restarting
    # its loop for cleanup could execute business code after the boundary.
    # Collect only subprocesses owned by this transport, including failures.
    for process in children:
        try:
            if os.waitpid(process.pid, os.WNOHANG)[0] == 0:
                process.kill()
                os.waitpid(process.pid, 0)
        except (ChildProcessError, ProcessLookupError):
            # An asyncio child watcher can already have collected it.
            continue


@asynccontextmanager
async def read_transport(turn, child, module, active, errlog=None):
    import re
    import socket

    import anyio
    from mcp import types as message_types
    from mcp.client.stdio import get_default_environment
    from mcp.shared.message import SessionMessage

    adapter = getattr(message_types, "jsonrpc_message_adapter", None)

    routes = set()
    for key, path in STDIO_READS[module]:
        origin = os.environ.get(key, "").rstrip("/")
        if (
            not re.fullmatch(r"https?://127\.0\.0\.1:[1-9][0-9]{0,4}", origin)
            or int(origin.rsplit(":", 1)[1]) > 65535
        ):
            turn.reject(
                Failure("Local MCP origin must be loopback with an explicit port", 409)
            )
        routes.add(origin + path)

    # Keep the MCP pipes and stderr independent of the read channel.
    parent, remote = socket.socketpair()
    env = (
        get_default_environment()
        | (child.env or {})
        | {"LIVETXT_READ_FD": str(remote.fileno())}
    )
    env = {
        k: v
        for k, v in env.items()
        if not k.startswith("LIVETXT_") or k == "LIVETXT_READ_FD"
    }
    try:
        with remote:
            proc = await asyncio.create_subprocess_exec(
                child.command,
                *child.args,
                pass_fds=(remote.fileno(),),
                env=env,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=errlog,
                limit=1_000_000,
            )
    except BaseException:
        parent.close()
        raise
    if not hasattr(turn, "read_children"):
        turn.read_children = set()
    turn.read_children.add(proc)
    incoming, reader = anyio.create_memory_object_stream(0)
    writer, outgoing = anyio.create_memory_object_stream(0)

    async def receive():
        async with incoming:
            while line := await proc.stdout.readline():
                text = line.decode(child.encoding)
                msg = (
                    adapter.validate_json(text, by_name=False)
                    if adapter is not None
                    else message_types.JSONRPCMessage.model_validate_json(text)
                )
                await incoming.send(SessionMessage(msg))

    async def transmit():
        async with outgoing:
            async for packet in outgoing:
                raw = packet.message.model_dump_json(by_alias=True, exclude_unset=True)
                proc.stdin.write((raw + "\n").encode(child.encoding))
                await proc.stdin.drain()

    tasks = [
        asyncio.create_task(coro)
        for coro in (
            serve_reads(turn, module, routes, parent, active),
            receive(),
            transmit(),
        )
    ]
    try:
        yield reader, writer
    finally:
        with anyio.CancelScope(shield=True):
            proc.stdin.close()
            try:
                await asyncio.wait_for(proc.wait(), 3)
            except TimeoutError:
                proc.kill()
                await proc.wait()
                turn.fault = turn.fault or Failure("Local MCP shutdown timed out", 409)
            turn.read_children.discard(proc)
            for task in tasks:
                task.cancel()
            results = await asyncio.gather(*tasks, return_exceptions=True)
            if any(isinstance(result, Exception) for result in results):
                turn.fault = turn.fault or Failure("Local MCP protocol failed", 409)
            parent.close()
            if proc.returncode:
                turn.fault = turn.fault or Failure("Local MCP subprocess failed", 409)
