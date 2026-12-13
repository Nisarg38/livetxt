"""Run the pinned transfer worker through the CLI and the SDK inference client."""

import asyncio
import hashlib
import json
import os
import re
import runpy
import secrets
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.request import ProxyHandler, Request, build_opener

PROMPTS = ["Change agents", "Describe the sea", "Change back", "What color is it?"]
ANSWERS = [None, "It is vast.", None, "Blue."]


class Gateway(BaseHTTPRequestHandler):
    def do_GET(self):
        assert self.path == "/v1/models"
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b'{"object":"list","data":[]}')

    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        assert self.path == "/v1/chat/completions"
        assert self.headers["Authorization"].startswith("Bearer ")
        assert request["stream"] and request["model"] == "openai/gpt-4.1-mini"
        assert [t["function"]["name"] for t in request["tools"]] == ["change_agent"]
        i = len(self.server.calls)
        self.server.calls.append(request)
        self.server.ids.append(self.headers.get("X-LiveKit-Job-ID"))
        answer = ANSWERS[i]
        delta = {"role": "assistant"}
        if answer is None:
            delta["tool_calls"] = [
                {
                    "index": 0,
                    "id": f"change_{i}",
                    "type": "function",
                    "function": {"name": "change_agent", "arguments": "{}"},
                }
            ]
        else:
            delta["content"] = answer
        self.stream(request, i, delta)

    def stream(self, request, i, delta):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for change, finish in [
            (delta, None),
            ({}, "tool_calls" if "tool_calls" in delta else "stop"),
        ]:
            chunk = dict(
                id=f"reply_{i}",
                object="chat.completion.chunk",
                model=request["model"],
                created=1,
                choices=[dict(index=0, delta=change, finish_reason=finish)],
            )
            self.wfile.write(b"data: " + json.dumps(chunk).encode() + b"\n\n")
        self.wfile.write(b"data: [DONE]\n\n")


def submit(url, req):
    client = build_opener(ProxyHandler({}))

    def post():
        headers = {
            "Authorization": "Bearer " + os.environ["LIVETXT_TOKEN"],
            "Content-Type": "application/json",
        }
        with client.open(
            Request(url, json.dumps(req).encode(), headers), timeout=100
        ) as response:
            return json.load(response)

    body = post()
    assert post() == body
    return body


def cold(worker, req):
    cmd = [sys.executable, "-m", "livetxt.cli", "dev", str(worker), "--port", "0"]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, text=True)
    try:
        url = proc.stdout.readline().strip().split(" | ")[1]
        return submit(url, req)
    finally:
        proc.terminate()
        proc.wait(timeout=10)


def packaged(image, req, i, gateway, digest):
    env = dict(os.environ, LIVEKIT_INFERENCE_URL="http://127.0.0.1:8081/v1")
    bindings = [
        "LIVEKIT_INFERENCE_URL",
        "LIVEKIT_API_KEY",
        "LIVEKIT_API_SECRET",
        "LIVETXT_KEY",
        "LIVETXT_TOKEN",
    ]
    flags = [arg for name in bindings for arg in ("-e", name)]
    cid = subprocess.check_output(
        [
            "docker",
            "run",
            "-d",
            "--rm",
            "--pull=never",
            "--read-only",
            "--network=none",
            "--tmpfs",
            "/tmp",
            "--cap-drop=ALL",
            *flags,
            image,
        ],
        env=env,
        text=True,
    ).strip()
    try:
        raw = subprocess.check_output(
            [
                "docker",
                "exec",
                "-i",
                cid,
                "python",
                "-",
                "--inside",
                str(i),
                json.dumps(req),
                digest,
            ],
            input=Path(__file__).read_bytes(),
            timeout=120,
        )
        result, call, job_id = json.loads(raw)
        gateway.calls.append(call)
        gateway.ids.append(job_id)
        return result
    finally:
        subprocess.run(["docker", "stop", cid], check=True, stdout=subprocess.DEVNULL)


def inside(i, req):
    worker = Path("app/agent_transfer.py")
    assert hashlib.sha256(worker.read_bytes()).hexdigest() == sys.argv[4]
    with ThreadingHTTPServer(("127.0.0.1", 8081), Gateway) as server:
        server.calls, server.ids = [None] * i, []
        threading.Thread(target=server.serve_forever, daemon=True).start()
        for _ in range(300):
            try:
                with build_opener(ProxyHandler({})).open(
                    "http://127.0.0.1:8080/health", timeout=1
                ):
                    break
            except OSError:
                time.sleep(0.1)
        result = submit("http://127.0.0.1:8080/v1/run", req)
        (job_id,) = server.ids
        print(json.dumps([result, server.calls[-1], job_id]))
        server.shutdown()


async def compare(worker, gateway, image):
    from livekit import agents
    from livekit.agents import inference
    from voice_loop import check_history, demo

    module = runpy.run_path(str(worker))
    gateway.calls, gateway.ids = [], []
    states = []
    for i, prompt in enumerate(PROMPTS):
        req = dict(id=f"turn-{i}-λ", input=prompt, conversation="transfer")
        if states:
            req["state"] = states[-1]
        result = (
            packaged(image, req, i, gateway, demo["TRANSFER_SHA"])
            if image
            else cold(worker, req)
        )
        assert result["state"]["id"] == req["id"]
        states.append(result["state"])
        if ANSWERS[i] is None:
            assert any(
                e["type"] == "tool_call" and e["name"] == "change_agent"
                for e in result["events"]
            )
        else:
            assert result["messages"] == [ANSWERS[i]]
        assert len(gateway.calls) == i + 1
    assert len(set(gateway.ids)) == len(PROMPTS)
    assert all(re.fullmatch("[0-9a-f]{64}", key) for key in gateway.ids)
    actual, gateway.calls = gateway.calls, []
    async with agents.AgentSession(
        llm=inference.LLM(model="openai/gpt-4.1-mini")
    ) as session:
        opening = await session.start(agent=module["ShortAgent"](), capture_run=True)
        await opening
        for i, prompt in enumerate(PROMPTS):
            await session.run(user_input=prompt)
            memory = states[i]["memory"]
            check_history(session, memory)
            assert memory["agent"].endswith(":" + type(session.current_agent).__name__)
            assert actual[i] == gateway.calls[i], (actual[i], gateway.calls[i])
    assert len(actual) == len(gateway.calls) == len(PROMPTS)
    print("Four cold HTTP turns matched continuous SDK history and inference bodies")


if __name__ == "__main__":
    if sys.argv[1] == "--inside":
        inside(int(sys.argv[2]), json.loads(sys.argv[3]))
        sys.exit()
    from voice_loop import demo

    worker = Path(sys.argv[1]).resolve()
    assert hashlib.sha256(worker.read_bytes()).hexdigest() == demo["TRANSFER_SHA"]
    with ThreadingHTTPServer(("127.0.0.1", 0), Gateway) as gateway:
        os.environ.update(
            LIVEKIT_INFERENCE_URL=f"http://127.0.0.1:{gateway.server_port}/v1",
            LIVEKIT_API_KEY="local",
            LIVEKIT_API_SECRET=secrets.token_hex(32),
            LIVETXT_KEY=secrets.token_hex(32),
            LIVETXT_TOKEN=secrets.token_hex(32),
        )
        threading.Thread(target=gateway.serve_forever, daemon=True).start()
        try:
            asyncio.run(
                compare(worker, gateway, sys.argv[2] if len(sys.argv) > 2 else None)
            )
        finally:
            gateway.shutdown()
