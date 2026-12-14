"""ASGI adapter for the synchronous turn library. SSE previews completed SDK items, never token deltas."""

import asyncio
import hmac
import json
import logging
import os
import secrets
import socket

from .api import RESULT_LIMIT, Responses, TurnError, encode, run_turn
from .pool import reserve

REQUEST_LIMIT = 2_000_000


def unique_object(pairs):
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError("Duplicate JSON field")
    return value


def application(
    worker,
    key,
    token=None,
    *,
    max_workers=2,
    model_factory=None,
    userdata_codec=None,
    agent_factory=None,
    text_policy=None,
    workers=None,
    on_failure=None,
):
    if not isinstance(key, bytes) or len(key) < 32:
        raise ValueError("Use a signing key with at least 32 bytes")
    if token is not None and (
        not isinstance(token, str) or not token.strip() or token.encode() == key
    ):
        raise ValueError("Use a separate nonempty bearer token")
    cache = Responses(max_workers)

    def dispatch(raw, on_event=None):
        data = json.loads(raw, object_pairs_hook=unique_object)
        if len(raw) > REQUEST_LIMIT:
            # A retry can include both the full original input and our signed result.
            if not isinstance(data, dict) or not isinstance(data.get("state"), dict):
                raise TurnError(413, "Request too large")
            fields = {k: v for k, v in data.items() if k != "state"}
            payload = encode(fields, ascii_only=False)
            if (
                len(payload) > REQUEST_LIMIT
                or len(encode(data["state"])) > RESULT_LIMIT
            ):
                raise TurnError(413, "Request too large")
        return run_turn(
            worker,
            data,
            key=key,
            cache=cache,
            model_factory=model_factory,
            on_event=on_event,
            on_failure=on_failure,
            workers=workers,
            userdata_codec=userdata_codec,
            text_policy=text_policy,
            agent_factory=agent_factory,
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
            if len(raw) > REQUEST_LIMIT + RESULT_LIMIT:
                return await respond(413, {"error": "Request too large"})
            if not part.get("more_body"):
                break
        streaming = any(
            k.lower() == b"accept" and b"text/event-stream" in v.lower()
            for k, v in scope["headers"]
        )
        started = False

        async def event(name, payload):
            nonlocal started
            if not started:
                await send(
                    {
                        "type": "http.response.start",
                        "status": 200,
                        "headers": [
                            (b"content-type", b"text/event-stream"),
                            (b"cache-control", b"no-store, no-transform"),
                            (b"x-accel-buffering", b"no"),
                        ],
                    }
                )
                started = True
            await send(
                {
                    "type": "http.response.body",
                    "body": b"event: " + name + b"\ndata: " + encode(payload) + b"\n\n",
                    "more_body": name == b"preview",
                }
            )

        try:
            if not streaming:
                return await respond(200, await asyncio.to_thread(dispatch, raw))
            loop = asyncio.get_running_loop()
            queue = asyncio.Queue()

            def invoke():
                try:
                    return dispatch(
                        raw,
                        lambda item: loop.call_soon_threadsafe(queue.put_nowait, item),
                    )
                finally:
                    loop.call_soon_threadsafe(queue.put_nowait, None)

            pending = asyncio.create_task(asyncio.to_thread(invoke))
            while (item := await queue.get()) is not None:
                await event(b"preview", item)
            result = await pending
        except (ValueError, RecursionError):
            status, message = 400, "Malformed request"
        except TurnError as exc:
            status, message = exc.status, str(exc)
        else:
            return await event(b"result", result)
        if started:
            return await event(b"error", {"status": status, "error": message})
        return await respond(status, {"error": message})

    return app


def local_diagnostic(kind, location):
    # No tracebacks, worker exception messages, request data or client output.
    where = f"{location[0]}:{location[1]}" if location else "worker"
    logging.getLogger("livetxt").warning(
        "%r at %r. Run livetxt doctor on the worker to inspect startup requirements.",
        kind,
        where,
    )


def serve(
    worker, port, local, userdata_codec=None, text_policy=None, agent_factory=None
):
    import uvicorn

    key = os.getenv("LIVETXT_KEY") or (secrets.token_hex(32) if local else "")
    token = os.getenv("LIVETXT_TOKEN")
    if len(key) < 32 or key == token or (not token and not local):
        raise SystemExit("Set separate LIVETXT_KEY (32+ characters) and LIVETXT_TOKEN")
    host = "127.0.0.1" if local else "0.0.0.0"
    count = int(os.getenv("LIVETXT_WARM_WORKERS", "0"))
    with reserve(worker, count) as workers, socket.socket() as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((host, port))
        sock.listen()
        server = uvicorn.Server(
            uvicorn.Config(
                application(
                    worker,
                    key.encode(),
                    token,
                    workers=workers,
                    on_failure=local_diagnostic if local else None,
                    model_factory=os.getenv("LIVETXT_MODEL_FACTORY"),
                    userdata_codec=userdata_codec,
                    text_policy=text_policy,
                    agent_factory=agent_factory,
                ),
                lifespan="off",
                ws="none",
                access_log=False,
            )
        )
        print(f"LiveKit SDK | http://{host}:{sock.getsockname()[1]}/v1/run", flush=True)
        server.run(sockets=[sock])
