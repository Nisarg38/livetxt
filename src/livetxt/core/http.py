"""ASGI adapter for the synchronous turn library."""

import asyncio
import hmac
import json
import os
import secrets
import socket

from .api import Responses, TurnError, encode, run_turn


def application(worker, key, token=None, *, max_workers=2, userdata_codec=None):
    if not isinstance(key, bytes) or len(key) < 32:
        raise ValueError("Use a signing key with at least 32 bytes")
    if token is not None and (
        not isinstance(token, str) or not token.strip() or token.encode() == key
    ):
        raise ValueError("Use a separate nonempty bearer token")
    cache = Responses(max_workers)

    def dispatch(raw):
        return run_turn(
            worker, json.loads(raw), key=key, cache=cache, userdata_codec=userdata_codec
        )

    async def app(scope, receive, send):
        async def respond(status, value):
            await send(
                {
                    "type": "http.response.start",
                    "status": status,
                    "headers": [
                        (b"content-type", b"application/json"),
                        (b"cache-control", b"no-store"),
                    ],
                }
            )
            await send({"type": "http.response.body", "body": encode(value)})

        if scope["type"] != "http":
            raise ValueError("Only HTTP supported")
        if scope["path"] == "/health":
            return await respond(200, {"engine": "livekit-agents"})
        if scope["path"] != "/v1/run":
            return await respond(404, {"error": "Unknown route"})
        if scope["method"] != "POST":
            return await respond(405, {"error": "POST required"})
        if token:
            auth = [v for k, v in scope["headers"] if k.lower() == b"authorization"]
            if len(auth) != 1 or not hmac.compare_digest(
                auth[0], b"Bearer " + token.encode()
            ):
                return await respond(401, {"error": "Unauthorized"})
        raw = bytearray()
        while True:
            part = await receive()
            if part["type"] == "http.disconnect":
                return
            raw.extend(part.get("body", b""))
            if len(raw) > 2_000_000:
                return await respond(413, {"error": "Request too large"})
            if not part.get("more_body"):
                break
        try:
            result = await asyncio.to_thread(dispatch, raw)
        except (ValueError, RecursionError):
            return await respond(400, {"error": "Malformed request"})
        except TurnError as exc:
            return await respond(exc.status, {"error": str(exc)})
        await respond(200, result)

    return app


def serve(worker, port, local, userdata_codec=None):
    import uvicorn

    key = os.getenv("LIVETXT_KEY") or (secrets.token_hex(32) if local else "")
    token = os.getenv("LIVETXT_TOKEN")
    if len(key) < 32 or key == token or (not token and not local):
        raise SystemExit("Set separate LIVETXT_KEY (32+ characters) and LIVETXT_TOKEN")
    host = "127.0.0.1" if local else "0.0.0.0"
    with socket.socket() as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((host, port))
        sock.listen()
        server = uvicorn.Server(
            uvicorn.Config(
                application(worker, key.encode(), token, userdata_codec=userdata_codec),
                lifespan="off",
                ws="none",
                access_log=False,
            )
        )
        print(f"LiveKit SDK | http://{host}:{sock.getsockname()[1]}/v1/run", flush=True)
        server.run(sockets=[sock])
