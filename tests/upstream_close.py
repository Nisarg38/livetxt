"""Compare the original basic agent's end_call against both text engines locally."""

import asyncio
import hashlib
import json
import os
import runpy
import secrets
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from agent_harness import MockOpenAI
from livekit import agents
from livekit.agents import llm
from livekit.agents.beta.tools import end_call

from livetxt.testing import serve

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "examples/basic_agent.py"
SHA = "f0dd3e16159e02f8441b7aea20194a9a8434f848982f2107ecde7bb2d5f59b82"
TURNS = [
    ("", ["Hello."]),
    (
        "London weather?",
        [
            {
                "name": "lookup_weather",
                "args": {"location": "London", "latitude": "51.5", "longitude": "-0.1"},
            },
            "Sunny.",
        ],
    ),
    ("Bye", [{"name": "end_call", "args": {}}, "Goodbye."]),
]


async def reference():
    frames = []
    pending = []
    sessions = []
    shutdown = []
    callbacks = []
    stop = asyncio.Event()

    options = agents.APIConnectOptions()

    class Model(llm.LLM):
        def chat(self, *, chat_ctx, tools=None, conn_options=options, **kw):
            return Stream(
                self, chat_ctx=chat_ctx, tools=tools or [], conn_options=conn_options
            )

    class Stream(llm.LLMStream):
        async def _run(self):
            item = frames.pop(0)
            cid = f"{index}-{len(frames)}"
            if isinstance(item, str):
                delta = llm.ChoiceDelta(content=item)
            else:
                delta = llm.ChoiceDelta(
                    tool_calls=[
                        llm.FunctionToolCall(
                            call_id=cid,
                            name=item["name"],
                            arguments=json.dumps(item["args"]),
                        )
                    ]
                )
            self._event_ch.send_nowait(llm.ChatChunk(id=cid, delta=delta))

    class Roomless(agents.AgentSession):
        def __init__(self, **kw):
            for k in ("tts", "stt", "stt_context_options", "tts_text_transforms"):
                kw.pop(k, None)
            super().__init__(**kw)
            sessions.append(self)

        async def start(self, agent, **kw):
            await super().start(agent=agent, record=False)

        def generate_reply(self, *a, **kw):
            handle = super().generate_reply(*a, **kw)
            pending.append(handle)
            return handle

    def request_shutdown(reason):
        shutdown.append(reason)
        stop.set()

    # Let LiveKit schedule the original room cleanup, but never execute it.
    ctx = SimpleNamespace(
        room=SimpleNamespace(name="local"),
        add_shutdown_callback=callbacks.append,
        shutdown=request_shutdown,
    )
    with patch("dotenv.load_dotenv", return_value=False):
        app = runpy.run_path(str(SOURCE))
    model = Model()
    app["entrypoint"].__globals__.update(
        AgentSession=Roomless,
        inference=SimpleNamespace(
            STT=lambda *a, **k: None,
            TTS=lambda *a, **k: None,
            LLM=lambda *a, **k: model,
        ),
    )
    expected = []
    with patch.object(end_call, "get_job_context", return_value=ctx):
        for index, (text, script) in enumerate(TURNS):
            frames.extend(script)
            if index == 0:
                await app["entrypoint"](ctx)
                (session,) = sessions
                if session._activity._on_enter_task:
                    await session._activity._on_enter_task
                for handle in pending:
                    await handle
            else:
                await session.run(user_input=text)
            if index == len(TURNS) - 1:
                await asyncio.wait_for(stop.wait(), 5)
            assert not frames
            expected.append((project(session.history.to_dict()), bool(shutdown)))
        assert shutdown == ["user_initiated"]
        assert [f.__name__ for f in callbacks] == ["log_usage", "_on_shutdown"]
        await callbacks[0]()
        await session.aclose()
    return expected


def project(history):
    result = []
    for item in history["items"]:
        kind = item["type"]
        if kind == "message" and item["role"] in ("user", "assistant"):
            result.append((item["role"], "\n".join(item["content"])))
        elif kind == "function_call":
            result.append((kind, item["name"], json.loads(item["arguments"])))
        elif kind == "function_call_output":
            result.append((kind, item["name"], item["output"], item["is_error"]))
    return result


def compare(target, engine, expected):
    script = [frame for _, frames in TURNS for frame in frames]

    def respond(request, index):
        frame = script[index]
        if isinstance(frame, str):
            msg = {"content": frame}
        else:
            assert frame["name"] in [f["function"]["name"] for f in request["tools"]]
            msg = {
                "tool_calls": [
                    {
                        "type": "function",
                        "id": f"call_{index}",
                        "function": {
                            "name": frame["name"],
                            "arguments": json.dumps(frame["args"]),
                        },
                    }
                ]
            }
        return {
            "choices": [
                {
                    "message": {"role": "assistant", **msg},
                    "finish_reason": "stop" if isinstance(frame, str) else "tool_calls",
                }
            ]
        }

    with tempfile.TemporaryDirectory() as directory, MockOpenAI(respond) as model:
        root = Path(directory)
        cli = Path(sys.executable).parent / "livetxt"
        subprocess.run(
            [
                cli,
                "build",
                SOURCE,
                "--target",
                target,
                "--engine",
                engine,
                "--end-call",
                "close",
            ],
            cwd=root,
            check=True,
        )
        (bundle,) = (root / ".livetxt").glob("*-release")
        token = secrets.token_hex(32)
        config = {
            "LIVETXT_KEY": secrets.token_hex(32),
            "LIVETXT_TOKEN": token,
            "LIVETXT_BASE_URL": f"http://127.0.0.1:{model.port}/v1",
            "LIVETXT_MODEL": "mock",
        }
        if target == "workers":
            (bundle / ".dev.vars").write_text(
                "".join(f"{key}={json.dumps(value)}\n" for key, value in config.items())
            )
            cmd = [
                ROOT / "node_modules/.bin/wrangler",
                "dev",
                "--local",
                "--show-interactive-dev-session=false",
            ]
        else:
            cmd = [sys.executable, "-c", "import main,sys;sys.argv.pop(1);main.serve()"]
        with patch.dict(os.environ, config), serve(cmd, bundle) as host:
            url = host + "/v1/run"
            assert httpx.post(url, json={}, trust_env=False).status_code == 401

            def post(body):
                return httpx.post(
                    url,
                    headers={"Authorization": "Bearer " + token},
                    json=body,
                    trust_env=False,
                    timeout=45,
                )

            state = None
            for i, ((text, frames), (trace, closed)) in enumerate(
                zip(TURNS, expected, strict=True)
            ):
                body = {
                    "conversation": "local",
                    "id": str(i),
                    "input": text,
                    "state": state,
                }
                response = post(body)
                assert response.status_code == 200, response.text[:300]
                payload = response.json()
                state = payload["state"]
                assert state["agent"] == "MyAgent"
                assert state["closed"] == closed
                assert project(state["history"]) == trace, (
                    trace,
                    project(state["history"]),
                )
                assert payload["messages"] == [frames[-1]]
                assert [
                    e["type"]
                    for e in payload["events"]
                    if e["type"] in {"tool", "message", "closed"}
                ] == (["tool"] if i else []) + ["message"] + (
                    ["closed"] if closed else []
                )
                assert not any(
                    e["type"] == "unused_model_frames" for e in payload["events"]
                )
                body["state"] = state
                retry = post(body).json()
                assert (
                    retry["duplicate"]
                    and retry["state"] == state
                    and not retry["events"]
                    and not retry["messages"]
                )
                assert post({**body, "input": "changed"}).status_code == 409
            late = post({**body, "id": "late"})
            assert late.status_code == 409 and "state" not in late.json()
        assert len(model.received) == len(script)
        last = model.received[-1][2]
        assert last["messages"][-1]["role"] == "tool"
        assert last["messages"][-1]["content"] == "say goodbye to the user"
    print(target, engine, "matched SDK and retry checks", len(expected))


if __name__ == "__main__":
    assert hashlib.sha256(SOURCE.read_bytes()).hexdigest() == SHA
    expected = asyncio.run(asyncio.wait_for(reference(), 30))
    for target, engine in (
        ("python", "portable"),
        ("workers", "portable"),
        ("python", "sdk"),
    ):
        compare(target, engine, expected)
    assert hashlib.sha256(SOURCE.read_bytes()).hexdigest() == SHA
