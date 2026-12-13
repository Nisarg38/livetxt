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
from functools import partial
from pathlib import Path


def encode(data):
    return json.dumps(
        data, ensure_ascii=True, allow_nan=False, sort_keys=True, separators=(",", ":")
    ).encode()


def digest(data):
    return hashlib.sha256(encode(data)).hexdigest()


def child(worker, request, memory, *, config_key, model_factory=None):
    env = {
        k: v for k, v in os.environ.items() if k not in ("LIVETXT_KEY", "LIVETXT_TOKEN")
    }
    result = subprocess.run(
        [sys.executable, "-c", "from livetxt.core.runner import main; main()"],
        env=env,
        cwd=worker.parent,
        input=encode([str(worker), request, memory, model_factory, config_key]),
        stdout=subprocess.PIPE,
        timeout=90,
    )
    if result.returncode or b"\nLIVETXT " not in result.stdout:
        raise RuntimeError("Worker process exited without a result")
    return json.loads(result.stdout.rsplit(b"\nLIVETXT ", 1)[1])


class Responses:
    """Bounded best-effort collapse of retries against one HTTP process."""

    def __init__(self):
        self.items = OrderedDict()
        self.lock = threading.Lock()
        self.lanes = [threading.Lock() for _ in range(32)]

    def call(self, key, fingerprint, perform):
        with self.lanes[hash(key) % len(self.lanes)]:
            with self.lock:
                item = self.items.get(key)
                if item and item[0] > time.monotonic():
                    if item[1] != fingerprint:
                        return 409, {
                            "error": "Request ID reused with different input or state"
                        }
                    return 200, json.loads(item[2])
            result = perform()
            if result[0] == 200:
                with self.lock:
                    self.items[key] = (
                        time.monotonic() + 60,
                        fingerprint,
                        encode(result[1]),
                    )
                    self.items.move_to_end(key)
                    if len(self.items) > 32:
                        self.items.popitem(last=False)
            return result


def run(worker, key, data, invoke=child, cache=None, *, factory=None):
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

    def sign(body):
        return hmac.digest(key, encode(body), "sha256").hex()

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
            or body["identity"] != identity
        ):
            return 409, {"error": "State signature or conversation mismatch"}
        if body["id"] == request["id"]:
            if body["request"] != digest(request):
                return 409, {"error": "Request ID reused with different input"}
            return 200, json.loads(encode(dict(body["result"], state=previous)))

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
        state = dict(
            version=1,
            identity=identity,
            id=request["id"],
            request=digest(request),
            memory=memory,
            result=output,
        )
        state["signature"] = sign(state)
        result = dict(output, state=state)
        raw = encode(result)
        if len(raw) > 1_500_000:
            return 413, {"error": "Conversation exceeds the state budget"}
        # Separate the mutable response lists from the signed copy in state.
        return 200, json.loads(raw)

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


def run_turn(worker, request, *, key: bytes, cache=None, model_factory=None):
    """Run one turn using the /v1/run JSON contract, raising TurnError on refusal."""
    if not isinstance(key, bytes) or len(key) < 32:
        raise ValueError("Use a signing key with at least 32 bytes")
    from .policy import preflight

    path = Path(worker).resolve()
    try:
        preflight(path, check_models=False)
        encode(request)
    except (TypeError, ValueError, RecursionError) as exc:
        raise TurnError(422, str(exc)) from exc
    try:
        factory = (
            str(Path(model_factory).resolve(strict=True)) if model_factory else None
        )
        status, result = run(
            path,
            key,
            request,
            invoke=partial(child, model_factory=factory),
            cache=cache,
            factory=factory,
        )
    except subprocess.TimeoutExpired as exc:
        raise TurnError(504, "Worker turn timed out") from exc
    except (RuntimeError, ValueError, OSError) as exc:
        raise TurnError(500, "Worker failed") from exc
    if status != 200:
        raise TurnError(status, result["error"])
    return result
