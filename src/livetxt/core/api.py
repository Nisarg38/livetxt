"""Caller-owned state. Only the parent signs and validates envelopes."""

import hashlib
import hmac
import json
import os
import subprocess
import sys
import threading
import time
from collections import OrderedDict
from concurrent.futures import Future
from contextlib import contextmanager
from functools import partial
from pathlib import Path

from .pool import environment

RESULT_LIMIT = 1_500_000


def encode(data, *, ascii_only=True):
    return json.dumps(
        data,
        ensure_ascii=ascii_only,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode()


def digest(data):
    return hashlib.sha256(encode(data)).hexdigest()


@contextmanager
def preview_pipe(callback, source=None):
    if callback is None and source is None:
        yield ()
        return
    read, write = os.pipe() if source is None else (os.dup(source), None)

    def drain():
        with os.fdopen(read, "rb") as stream:
            for line in stream:
                if callback is not None:
                    callback(json.loads(line))

    thread = threading.Thread(target=drain, daemon=True)
    thread.start()
    try:
        yield (write,) if write is not None else ()
    finally:
        if write is not None:
            os.close(write)
        thread.join(timeout=1)


def child(
    worker,
    request,
    memory,
    *,
    config_key,
    model_factory=None,
    codec=None,
    transfers=(),
    on_event=None,
    workers=None,
    on_failure=None,
):
    payload = encode(
        [str(worker), request, memory, model_factory, config_key, codec, transfers]
    )
    if workers:
        with workers(worker) as pair:
            if pair is None:
                return child(
                    worker,
                    request,
                    memory,
                    config_key=config_key,
                    model_factory=model_factory,
                    codec=codec,
                    transfers=transfers,
                    on_event=on_event,
                    on_failure=on_failure,
                )
            result, source = pair
            with preview_pipe(on_event, source):
                try:
                    output, _ = result.communicate(payload, timeout=90)
                except subprocess.TimeoutExpired:
                    result.kill()
                    raise
    else:
        env = environment()
        with preview_pipe(on_event) as fds:
            if fds:
                env["LIVETXT_EVENTS_FD"] = str(fds[0])
            result = subprocess.run(
                [sys.executable, "-c", "from livetxt.core.runner import main; main()"],
                env=env,
                pass_fds=fds,
                cwd=worker.parent,
                input=payload,
                stdout=subprocess.PIPE,
                timeout=90,
            )
            output = result.stdout
    if result.returncode or b"\nLIVETXT " not in output:
        raise RuntimeError("Worker process exited without a result")
    result = json.loads(output.rsplit(b"\nLIVETXT ", 1)[1])
    if on_failure and "failure" in result:
        on_failure(result["failure"], result.get("location"))
    return result


class Responses:
    """Bounded best-effort collapse of retries against one HTTP process."""

    def __init__(self, max_workers=2):
        if type(max_workers) is not int or max_workers < 1:
            raise ValueError("max_workers must be a positive integer")
        self.items = OrderedDict()
        self.pending = {}
        self.lock = threading.Lock()
        self.capacity = threading.BoundedSemaphore(max_workers)

    def call(self, key, fingerprint, perform):
        with self.lock:
            now = time.monotonic()
            while self.items and next(iter(self.items.values()))[0] <= now:
                self.items.popitem(last=False)
            entry = self.items.get(key) or self.pending.get(key)
            if entry and entry[1] != fingerprint:
                return 409, {"error": "Request ID reused with different input or state"}
            if entry:
                future = entry[2]
            else:
                future = Future()
                self.pending[key] = (None, fingerprint, future)
        if not entry:
            try:
                with self.capacity:
                    status, result = perform()
                future.set_result((status, encode(result)))
            except BaseException as exc:
                future.set_exception(exc)
                raise
            finally:
                with self.lock:
                    del self.pending[key]
                    if future.exception() is None and future.result()[0] == 200:
                        self.items[key] = (time.monotonic() + 60, fingerprint, future)
                        if len(self.items) > 32:
                            self.items.popitem(last=False)
        status, raw = future.result()
        return status, json.loads(raw)


def response(output, state):
    raw = encode(dict(output, state=state))
    if len(raw) > RESULT_LIMIT:
        return 413, {"error": "Conversation exceeds the state budget"}
    # Separate the mutable response lists from the signed copy in state.
    return 200, json.loads(raw)


def historical_reply(context, ids, policy=None):
    # Interpret saved messages with the SDK, including expressive text formatting.
    from livekit.agents import llm

    from .state import reply

    rows = (
        context["items"][i] if type(i) is int else i for i in context["session_items"]
    )
    items = {row["id"]: row for row in rows}
    if any(i not in items for i in ids):
        return None
    return reply(
        llm.ChatContext.from_dict({"items": [items[i] for i in ids]}).items, policy
    )


def run(
    worker,
    key,
    data,
    invoke=child,
    cache=None,
    *,
    factory=None,
    codec=None,
    policy=None,
):
    if not isinstance(data, dict) or set(data) - {
        "id",
        "conversation",
        "input",
        "from",
        "to",
        "metadata",
        "state",
    }:
        return 400, {"error": "Invalid request fields"}
    if not all(
        isinstance(data.get(k), str) and data[k].strip()
        for k in ("id", "conversation", "input")
    ):
        return 400, {"error": "Expected a nonempty conversation, id and input"}
    if "\0" in data["id"]:
        return 400, {"error": "Request ID cannot contain a null character"}
    if not isinstance(data.get("metadata", {}), dict) or any(
        not isinstance(data.get(k, ""), str) for k in ("from", "to")
    ):
        return 400, {"error": "Invalid participant or metadata"}
    request = {k: v for k, v in data.items() if k != "state"}
    previous = data.get("state")
    identity = digest(
        [
            worker.name,
            hashlib.sha256(worker.read_bytes()).hexdigest(),
            request["conversation"],
            request.get("from"),
            request.get("to"),
        ]
    )

    if policy:
        identity = digest(["channel.v1", identity, policy])
    if codec is not None:
        identity = digest(["userdata.v1", identity, codec])

    def sign(body):
        return hmac.digest(key, encode(body), "sha256").hex()

    # Index SDK history by request ID without retaining prompts or tool results twice.
    turn_id = sign(["livetxt.turn.v1", identity, request["id"]])
    turns = {}
    if previous is not None:
        if not isinstance(previous, dict):
            return 400, {"error": "Invalid state"}
        if type(previous.get("version")) is not int or previous["version"] != 1:
            return 409, {"error": "Unsupported state version"}
        body = dict(previous)
        mac = body.pop("signature", None)
        if (
            not isinstance(mac, str)
            or not mac.isascii()
            or not hmac.compare_digest(mac, sign(body))
        ):
            return 409, {
                "error": "Invalid state signature. Check the signing key and return the original state unchanged."
            }
        if body.get("identity") != identity:
            return 409, {
                "error": "State belongs to a different conversation or worker. "
                "Check conversation, from, to, worker source, factory, policy and codec. "
                "Use the original configuration or start a new conversation."
            }
        if body["id"] == request["id"]:
            if body["request"] != digest(request):
                return 409, {"error": "Request ID reused with different input"}
            return response(body["result"], previous)

        context = body["memory"]["chat_ctx"]
        turns = context.get("turns", {})
        if turn_id in turns:
            checksum, ids = turns[turn_id]
            result = historical_reply(context, ids, policy)
            if result is None or digest([request, result]) != checksum:
                return 409, {"error": "Earlier request or SDK history changed"}
            # Returning an old state would roll back every later turn.
            return response(result, previous)

    def perform():
        config_key = hmac.digest(
            key, b"livetxt.agent.v1:" + identity.encode(), "sha256"
        ).hex()
        output = invoke(
            worker,
            request,
            previous["memory"] if previous else None,
            config_key=config_key,
        )
        if "failure" in output:
            return (
                (422, {"error": output.get("detail", "Unsupported operation")})
                if output["failure"] == "Unsupported"
                else (500, {"error": "Agent failed"})
            )
        memory = output.pop("memory")
        ids = output.pop("item_ids")
        memory["chat_ctx"]["turns"] = {
            **turns,
            turn_id: [digest([request, output]), ids],
        }
        state = dict(
            version=1,
            identity=identity,
            id=request["id"],
            request=digest(request),
            memory=memory,
            result=output,
        )
        state["signature"] = sign(state)
        return response(output, state)

    if cache is None:
        return perform()
    scope = sign(["livetxt.cache.v1", str(worker), identity])
    return cache.call(
        (scope, request["id"]), digest([factory, request, previous]), perform
    )


class TurnError(Exception):
    def __init__(self, status, reason):
        super().__init__(reason)
        self.status = status


def run_turn(
    worker,
    request,
    *,
    key: bytes,
    cache=None,
    model_factory=None,
    userdata_codec=None,
    agent_factory=None,
    defer_transfers=False,
    text_policy=None,
    on_event=None,
    workers=None,
    on_failure=None,
):
    """Run one turn using the /v1/run JSON contract, raising TurnError on refusal."""
    if not isinstance(key, bytes) or len(key) < 32:
        raise ValueError("Use a signing key with at least 32 bytes")
    from .policy import preflight

    path = Path(worker).resolve()
    try:
        encode(request, ascii_only=False)
    except (TypeError, ValueError, RecursionError) as exc:
        raise TurnError(400, "Invalid request JSON") from exc
    try:
        from .check import load_policy

        policy = load_policy(text_policy)
        transfers = preflight(
            path, check_models=False, defer_transfers=defer_transfers, policy=policy
        )
        if agent_factory is not None:
            if (
                not isinstance(agent_factory, str)
                or not agent_factory.isidentifier()
                or agent_factory.startswith("_")
            ):
                raise ValueError("Choose a public factory name in the worker module")
            policy = {**(policy or {}), "factory": agent_factory}
        if policy:
            transfers = {"policy": policy, "deferred": transfers}
    except OSError as exc:
        raise TurnError(500, "Worker unavailable") from exc
    except (TypeError, ValueError, RecursionError) as exc:
        raise TurnError(422, str(exc)) from exc
    try:
        factory = (
            str(Path(model_factory).resolve(strict=True)) if model_factory else None
        )
        codec = (
            Path(userdata_codec).read_bytes().decode("utf8")
            if userdata_codec is not None
            else None
        )
        status, result = run(
            path,
            key,
            request,
            invoke=partial(
                child,
                model_factory=factory,
                codec=codec,
                transfers=transfers,
                on_event=on_event,
                workers=workers,
                on_failure=on_failure,
            ),
            codec=codec,
            cache=cache,
            factory=factory,
            policy=policy,
        )
    except subprocess.TimeoutExpired as exc:
        raise TurnError(504, "Worker turn timed out") from exc
    except (RuntimeError, ValueError, OSError) as exc:
        raise TurnError(500, "Worker failed") from exc
    if status != 200:
        raise TurnError(status, result["error"])
    return result
