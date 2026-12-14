"""Local, one-turn model channel. The caller owns the inference callback."""

import json
import socket
import threading
from contextlib import contextmanager

from livetxt.core import TurnError

LIMIT = 500_000


def send(stream, value):
    data = json.dumps(value, allow_nan=False).encode() + b"\n"
    if len(data) > LIMIT:
        raise ValueError("Model frame too large")
    stream.write(data)
    stream.flush()


def receive(stream):
    data = stream.readline(LIMIT + 1)
    if not data:
        raise EOFError
    if len(data) > LIMIT or not data.endswith(b"\n"):
        raise ValueError("Invalid model frame")
    return json.loads(data)


@contextmanager
def exchange(respond):
    if respond is None:
        yield ()
        return
    # Keep model code, credentials and any clients in the caller process.
    errors = []

    def serve():
        try:
            with parent, parent.makefile("rwb") as stream:
                for _ in range(32):
                    try:
                        prompt = receive(stream)
                    except EOFError:
                        return
                    send(stream, respond(prompt))
        except Exception:
            errors.append(True)

    parent, child = socket.socketpair()
    with child:
        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        yield (child.fileno(),)
    thread.join(timeout=1)
    if errors or thread.is_alive():
        raise TurnError(502, "Caller inference failed")


def connect(fd):
    with socket.socket(fileno=fd) as channel:
        return channel.makefile("rwb")


def predict(stream, prompt):
    send(stream, prompt)
    frame = receive(stream)
    if isinstance(frame, str):
        return frame
    if isinstance(frame, dict):
        calls = frame.get("calls", [frame])
        if (
            isinstance(calls, list)
            and calls
            and all(
                isinstance(c, dict)
                and isinstance(c.get("name"), str)
                and isinstance(c.get("args"), dict)
                for c in calls
            )
        ):
            return frame
    raise ValueError("Expected text or tool calls")
