"""SDK-only transport for a declared replacement of one Python stdio server."""

import asyncio
import base64
import json
import sys
import zlib
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

if TYPE_CHECKING:
    from .runtime import (  # noqa: TC004
        Failure,
        http_adapter,
        mcp_catalog,
        mcp_rpc,
        validate_mcp_endpoint,
    )

    MCP_HTTP_MODULE: str = ""
    MCP_CALLER_ENV: bool = False


def pack_catalog(response, turn=None):
    """Reuse the first compressed catalog in this conversation, never across users."""
    raw = json.dumps(response, ensure_ascii=False, separators=(",", ":")).encode()
    if len(raw) < 1024:
        return response
    seed = getattr(turn, "catalog_seed", b"")
    codec = zlib.compressobj(zdict=seed)
    data = base64.b64encode(codec.compress(raw) + codec.flush()).decode()
    if len(data) + 32 >= len(raw):
        return response
    if turn is not None and not seed:
        turn.catalog_seed = raw[-32768:]
    return {"catalog_z": data}


def unpack_catalog(data, turn=None):
    # Replay consumes the same authenticated sequence of complete responses.
    seed = getattr(turn, "catalog_seed", b"")
    codec = zlib.decompressobj(zdict=seed)
    try:
        raw = codec.decompress(base64.b64decode(data, validate=True)) + codec.flush()
        if not codec.eof or codec.unused_data:
            raise ValueError("Incomplete or trailing catalog data")
        value = json.loads(raw)
    except (ValueError, zlib.error):
        if turn is not None:
            turn.reject(Failure("MCP catalog replay diverged", 409))
        raise
    if turn is not None and not seed:
        turn.catalog_seed = raw[-32768:]
    return value


def install_mcp_http(turn, proxy):
    import anyio
    import mcp
    from mcp import types as wire
    from mcp.client import stdio
    from mcp.shared.message import SessionMessage

    # MCP 1.x wraps wire packets in a RootModel and uses camelCase fields.
    wrapped = (
        hasattr(wire.JSONRPCMessage, "model_fields")
        and "root" in wire.JSONRPCMessage.model_fields
    )
    url = turn.env.LIVETXT_MCP_RECEIPT_URL
    if (
        not url
        or urlsplit(url).query
        or not validate_mcp_endpoint(turn, url)
        or turn.env.LIVETXT_MCP_URL
    ):
        turn.reject(
            Failure("Set only LIVETXT_MCP_RECEIPT_URL for the HTTP-bound server", 503)
        )
    if len((turn.env.LIVETXT_ACTION_KEY or "").encode()) < 32:
        turn.reject(Failure("Configure a dedicated action signing key", 503))
    if not turn.journal.request.get("_text_session"):
        turn.reject(Failure("HTTP-bound MCP requires a signed text session", 403))

    streams = {}

    class BoundSession(mcp.ClientSession):
        def __init__(self, read_stream, write_stream, *args, **kwargs):
            super().__init__(read_stream, write_stream, *args, **kwargs)
            self._binding = streams.get((id(read_stream), id(write_stream)))

        async def call_tool(self, *args, **kwargs):
            if self._binding is None:
                turn.reject(Failure("Undeclared MCP transport", 409))
            if getattr(turn, "mcp_pending", False):
                turn.reject(Failure("Overlapping MCP calls cannot be replayed", 409))
            if turn.fault:
                raise turn.fault
            turn.mcp_pending = True
            self._binding.add("pending")
            try:
                live = not turn.journal.replaying
                result = await super().call_tool(*args, **kwargs)
                name = args[0] if args else kwargs.get("name")
                if (
                    live
                    and not (result.isError if wrapped else result.is_error)
                    and name == turn.journal.request.get("require_mcp_tool")
                ):
                    turn.required_mcp_ack = True
                return result
            except (asyncio.CancelledError, Exception):  # noqa: BLE001 - require client acknowledgment
                turn.reject(
                    Failure("MCP outcome unknown. Retry the same input ID.", 503)
                )
            finally:
                self._binding.clear()
                turn.mcp_pending = False

    @asynccontextmanager
    async def connect(server, errlog=None):
        if (
            server.command != sys.executable
            or list(server.args) != ["-m", MCP_HTTP_MODULE]
            or server.cwd is not None
            or (server.env and not MCP_CALLER_ENV)
            or server.encoding != "utf-8"
            or server.encoding_error_handler != "strict"
        ):
            turn.reject(
                Failure(
                    "HTTP-bound MCP requires the declared launch without undeclared overrides",
                    409,
                )
            )

        # Let the application's real ClientSession own the protocol, IDs,
        # callbacks and result validation. Only its stream pair changes.
        incoming, reader = anyio.create_memory_object_stream(0)
        writer, outgoing = anyio.create_memory_object_stream(0)
        headers = {"accept": "application/json, text/event-stream"}
        rpc = mcp_rpc(
            turn,
            http_adapter(turn, mcp=True, discovery=MCP_CALLER_ENV).AsyncClient(
                timeout=10
            ),
            url,
            headers,
            discovery=MCP_CALLER_ENV,
        )
        active = set()
        seen = {}
        internal = 0
        dispatching = False

        async def page(cursor):
            nonlocal internal
            internal -= 1
            return await rpc(
                "tools/list", {"cursor": cursor} if cursor else {}, internal
            )

        async def forward(packet):
            nonlocal dispatching
            msg = packet.message.model_dump(
                mode="json", by_alias=True, exclude_unset=True
            )
            method = msg.get("method")
            params = msg.get("params") or {}
            number = msg.get("id")
            if method not in (
                "initialize",
                "notifications/initialized",
                "tools/list",
                "tools/call",
                "ping",
            ):
                turn.reject(
                    Failure(
                        "Unsupported operation on the HTTP-bound MCP transport", 409
                    )
                )
            if method == "tools/call":
                if "pending" not in active:
                    turn.reject(
                        Failure("Use ClientSession.call_tool for mapped MCP tools", 409)
                    )
                active.remove("pending")
                name = params.get("name")
                catalog = await mcp_catalog(page)
                matches = [tool for tool in catalog if tool["name"] == name]
                if len(matches) != 1 or (name in seen and matches[0] != seen[name]):
                    turn.reject(Failure("MCP tool unavailable or schema changed", 409))
                seen[name] = matches[0]
                if (params.get("_meta") or {}).get("progressToken") is not None:
                    turn.reject(
                        Failure(
                            "Progress callbacks require a LiveKit MCP server binding",
                            409,
                        )
                    )
                from jsonschema import validate
                from referencing import Registry

                try:
                    validate(
                        params.get("arguments", {}),
                        matches[0]["inputSchema"],
                        registry=Registry(),
                    )
                except Exception:  # noqa: BLE001 - schema resolution must fail closed
                    turn.reject(Failure("MCP arguments failed schema validation", 422))
            dispatching = method == "tools/call"
            result = await rpc(method, params, number)
            if number is None:
                return
            if method == "initialize":
                if result["protocolVersion"] != params.get("protocolVersion"):
                    turn.reject(Failure("MCP protocol version mismatch", 502))
                headers["mcp-protocol-version"] = result["protocolVersion"]
            elif method == "tools/list":
                for spec in result["tools"]:
                    if seen.setdefault(spec["name"], spec) != spec:
                        turn.reject(Failure("MCP tool schema changed", 409))
            elif method == "tools/call":
                wire.CallToolResult.model_validate(result)
                dispatching = False
            reply = wire.JSONRPCResponse(jsonrpc="2.0", id=number, result=result)
            if wrapped:
                reply = wire.JSONRPCMessage(root=reply)
            await incoming.send(SessionMessage(reply))

        async def pump():
            async with incoming, outgoing:
                try:
                    async for packet in outgoing:
                        await forward(packet)
                except asyncio.CancelledError:
                    if dispatching:
                        turn.fault = turn.fault or Failure(
                            "MCP outcome unknown. Retry the same input ID.", 503
                        )
                    raise
                except Exception as exc:  # noqa: BLE001 - preserve faults across SDK recovery
                    turn.fault = turn.fault or (
                        exc
                        if isinstance(exc, Failure)
                        else Failure(
                            "HTTP-bound MCP protocol failed",
                            503 if dispatching else 502,
                        )
                    )

        key = (id(reader), id(writer))
        streams[key] = active
        task = asyncio.create_task(pump())
        try:
            yield reader, writer
        finally:
            streams.pop(key, None)
            with anyio.CancelScope(shield=True):
                await writer.aclose()
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                await reader.aclose()

    turn.modules["mcp"] = proxy(
        mcp,
        ClientSession=BoundSession,
        stdio_client=connect,
        client=proxy(
            mcp.client,
            ClientSession=BoundSession,
            session=proxy(mcp.client.session, ClientSession=BoundSession),
            stdio=proxy(stdio, stdio_client=connect),
        ),
    )
