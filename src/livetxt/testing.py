"""Run user-supplied text transcripts on ephemeral local runtimes."""

import contextlib
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from urllib.request import Request, build_opener, ProxyHandler
from urllib.error import HTTPError, URLError

local = build_opener(ProxyHandler({}))


@contextlib.contextmanager
def serve(command, directory):
    # Wrangler also claims internal sockets after we release the selected port.
    # Retry only binding failures before handing a URL to the caller.
    with contextlib.ExitStack() as stack:
        for attempt in range(3):
            try:
                url = stack.enter_context(_serve_once(command, directory))
                break
            except RuntimeError as exc:
                if attempt == 2 or "address already in use" not in str(exc).lower():
                    raise
        yield url


@contextlib.contextmanager
def _serve_once(command, directory):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = str(sock.getsockname()[1])
    url = "http://127.0.0.1:" + port
    proc = subprocess.Popen(
        command + ["--port", port],
        cwd=directory,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        start_new_session=True,
    )
    ready = threading.Event()
    log = []

    def read():
        for line in proc.stdout:
            log.append(line)
            if "Ready on" in line:
                ready.set()
        ready.set()

    threading.Thread(target=read, daemon=True).start()
    try:
        if not ready.wait(180) or proc.poll() is not None:
            raise RuntimeError("Runtime startup failed\n" + "".join(log[-20:]))
        # Wrangler can announce readiness before the port accepts connections.
        deadline = time.monotonic() + 30
        while True:
            try:
                with local.open(url + "/health", timeout=30) as response:
                    health = json.load(response)
                break
            except URLError as exc:
                if (
                    not isinstance(exc.reason, ConnectionRefusedError)
                    or time.monotonic() >= deadline
                ):
                    raise
                try:
                    proc.wait(timeout=0.1)
                except subprocess.TimeoutExpired:
                    continue
                raise RuntimeError(
                    "Runtime exited during startup\n" + "".join(log[-20:])
                ) from exc
        print(url, health, flush=True)
        yield url
    finally:
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGTERM)
        proc.wait(timeout=10)


def match(actual, expected, path):
    if isinstance(expected, dict) and isinstance(actual, dict):
        for key, value in expected.items():
            if key not in actual:
                raise ValueError(f"{path}.{key} missing")
            match(actual[key], value, f"{path}.{key}")
    elif type(actual) != type(expected) or actual != expected:
        raise ValueError(f"{path} mismatch, expected {expected!r}, got {actual!r}")


def run_cases(
    worker,
    target,
    cases,
    engine="portable",
    requirements=None,
    *,
    text_model=None,
    end_call="refuse",
):
    steps = json.loads(cases.read_text())
    if not isinstance(steps, list) or not steps:
        raise ValueError("Expected a nonempty JSON list of turns")
    with tempfile.TemporaryDirectory() as directory:
        tmp = Path(directory)
        modules = Path.cwd() / "node_modules"
        if (modules / ".bin/wrangler").exists():
            (tmp / "node_modules").symlink_to(modules)
        command = [
            sys.executable,
            "-m",
            "livetxt.cli",
            "dev",
            worker.resolve(),
            "--target",
            target,
            "--engine",
            engine,
            "--simulate",
        ]
        if end_call != "refuse":
            command.extend(["--end-call", end_call])
        if text_model:
            command.extend(["--text-model", text_model])
        if requirements:
            command.extend(["--requirements", str(requirements.resolve())])
        states = {}
        with serve(command, tmp) as url:
            for n, step in enumerate(steps, 1):
                if not isinstance(step.get("expect"), dict) or not step["expect"]:
                    raise ValueError(f"Turn {n} must contain expected fields")
                request = dict(step["request"])
                key = request.setdefault("conversation", "test")
                request.setdefault("id", str(n))
                if key in states:
                    request["state"] = states[key]
                req = Request(
                    url + "/v1/run",
                    data=json.dumps(request).encode(),
                    headers={"Content-Type": "application/json"},
                )
                try:
                    response = local.open(req, timeout=30)
                except HTTPError as exc:
                    response = exc
                with response:
                    result = json.load(response)
                    match(response.status, step.get("status", 200), f"turn {n} status")
                    for event in result.get("events", []):
                        if event.get("type") == "unused_model_frames":
                            raise ValueError(
                                f"Turn {n} left {event['count']} scripted model frame(s) unused"
                            )
                    match(result, step["expect"], f"turn {n}")
                    if response.status == 200:
                        states[key] = result["state"]
                print(f"Turn {n} passed")
