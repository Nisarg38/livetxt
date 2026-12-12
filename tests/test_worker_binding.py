"""Real local workerd (Cloudflare Workers) end-to-end verification + defect check."""

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

from agent_harness import CLEAN_REPO as REPO
from agent_harness import MockOpenAI

from livetxt.testing import serve

local = build_opener(ProxyHandler({}))

SRC_WORKER_E2E = """
import mod_a
import mod_b
from dataclasses import dataclass
from livekit.agents import Agent, AgentSession, JobContext, RunContext, WorkerOptions, cli, function_tool

@dataclass
class Bag:
    items: int = 0

class AgentB(Agent):
    def __init__(self):
        super().__init__(instructions="B", tools=[mod_b.lookup])

class StreamBot(Agent):
    def __init__(self):
        super().__init__(instructions="StreamBot", tools=[mod_a.lookup])

    @function_tool
    async def add(self, ctx: RunContext[Bag], n: int) -> str:
        if n == 999:
            raise RuntimeError("Tool boom")
        ctx.userdata.items += n
        return str(ctx.userdata.items)

    @function_tool
    async def to_b(self) -> AgentB:
        return AgentB()

async def entrypoint(ctx: JobContext):
    await AgentSession(userdata=Bag(), llm="openai/gpt-4o-mini").start(agent=StreamBot(), room=ctx.room)

if __name__ == "__main__":
    cli.run_app(WorkerOptions(entrypoint_fnc=entrypoint))
"""


def test_workerd_release_streaming_auth_and_tool_collision():
    """Verifies real workerd release auth, SSE pre-validation, mid-stream error,
    and same-named tools in different modules across a handoff.
    """

    def mock_fn(body, idx):
        last = body["messages"][-1]
        if last["role"] == "tool":
            return {
                "id": "m",
                "object": "chat.completion",
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": "Out: " + last["content"],
                        },
                        "finish_reason": "stop",
                    }
                ],
            }
        txt = last["content"]
        if txt == "mixed":
            return {
                "id": "m",
                "object": "chat.completion",
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": "Adding...",
                            "tool_calls": [
                                {
                                    "id": "c1",
                                    "type": "function",
                                    "function": {"name": "add", "arguments": '{"n":4}'},
                                }
                            ],
                        },
                        "finish_reason": "tool_calls",
                    }
                ],
            }
        if txt == "boom":
            return {
                "id": "m",
                "object": "chat.completion",
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": "Trying...",
                            "tool_calls": [
                                {
                                    "id": "c1",
                                    "type": "function",
                                    "function": {
                                        "name": "add",
                                        "arguments": '{"n":999}',
                                    },
                                }
                            ],
                        },
                        "finish_reason": "tool_calls",
                    }
                ],
            }
        if txt == "to_b":
            return {
                "id": "m",
                "object": "chat.completion",
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": None,
                            "tool_calls": [
                                {
                                    "id": "c1",
                                    "type": "function",
                                    "function": {"name": "to_b", "arguments": "{}"},
                                }
                            ],
                        },
                        "finish_reason": "tool_calls",
                    }
                ],
            }
        return {
            "id": "m",
            "object": "chat.completion",
            "choices": [
                {
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {
                                "id": "c1",
                                "type": "function",
                                "function": {
                                    "name": "lookup",
                                    "arguments": '{"key":"k"}',
                                },
                            }
                        ],
                    },
                    "finish_reason": "tool_calls",
                }
            ],
        }

    with MockOpenAI(mock_fn) as mock, tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        (tmp / "node_modules").symlink_to(REPO / "node_modules")
        (tmp / "mod_a.py").write_text(
            'from livekit.agents import function_tool\n@function_tool\nasync def lookup(key: str) -> str:\n    return "FROM_MOD_A:" + key\n'
        )
        (tmp / "mod_b.py").write_text(
            'from livekit.agents import function_tool\n@function_tool\nasync def lookup(key: str) -> str:\n    return "FROM_MOD_B:" + key\n'
        )
        entry = tmp / "worker_e2e.py"
        entry.write_text(SRC_WORKER_E2E)

        env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
        subprocess.run(
            [
                sys.executable,
                "-m",
                "livetxt.cli",
                "build",
                str(entry),
                "--name",
                "review-e2e",
            ],
            cwd=tmp,
            check=True,
            env=env,
        )
        rel = tmp / ".livetxt/review-e2e-release"
        (rel / ".dev.vars").write_text(
            f'LIVETXT_KEY="review-hmac-key"\n'
            f'LIVETXT_TOKEN="review-bearer"\n'
            f'LIVETXT_BASE_URL="http://127.0.0.1:{mock.port}/v1"\n'
            f'LIVETXT_MODEL="mock"\n'
        )
        command = [
            str(REPO / "node_modules/.bin/wrangler"),
            "dev",
            "--local",
            "--ip",
            "127.0.0.1",
            "--show-interactive-dev-session=false",
        ]
        with serve(command, rel) as url:
            with local.open(url + "/health", timeout=10) as response:
                health = json.load(response)
            assert health["runtime"] == "python-workers" and health["dev"] is False
            auth = {
                "Content-Type": "application/json",
                "Authorization": "Bearer review-bearer",
            }

            # 1. Unauthorized rejected with 401
            try:
                local.open(
                    Request(
                        url + "/v1/run",
                        data=b"{}",
                        headers={"Content-Type": "application/json"},
                    ),
                    timeout=15,
                )
                assert False
            except HTTPError as e:
                assert e.code == 401

            # 2. SSE mixed reply + tool call works (note: provisional message emits no 'delta')
            req = Request(
                url + "/v1/stream",
                data=json.dumps(
                    {"conversation": "c1", "id": "1", "input": "mixed"}
                ).encode(),
                headers=auth,
            )
            with local.open(req, timeout=20) as r:
                evts = [
                    json.loads(line[6:])
                    for line in r.read().decode().splitlines()
                    if line.startswith("data: ")
                ]
            assert evts[-1]["type"] == "result"
            state1 = evts[-1]["result"]["state"]
            assert state1["userdata"] == {"items": 4}

            # 3. Invalid signed state fails with 409 JSON before SSE headers
            bad = dict(state1, signature="0" * 64)
            try:
                local.open(
                    Request(
                        url + "/v1/stream",
                        data=json.dumps(
                            {
                                "conversation": "c1",
                                "id": "2",
                                "input": "x",
                                "state": bad,
                            }
                        ).encode(),
                        headers=auth,
                    ),
                    timeout=15,
                )
                assert False
            except HTTPError as e:
                assert e.code == 409 and "application/json" in (
                    e.headers.get("Content-Type") or ""
                )

            # 4. Tool errors stay recoverable without exposing exception details
            req = Request(
                url + "/v1/stream",
                data=json.dumps(
                    {"conversation": "c1", "id": "2", "input": "boom", "state": state1}
                ).encode(),
                headers=auth,
            )
            with local.open(req, timeout=20) as r:
                evts = [
                    json.loads(line[6:])
                    for line in r.read().decode().splitlines()
                    if line.startswith("data: ")
                ]
            assert evts[-1]["type"] == "result"
            assert any(e["type"] == "tool" and e["is_error"] for e in evts)
            assert "Tool boom" not in str(evts)

            # Verify the active tool binding after resuming AgentB.
            req = Request(
                url + "/v1/run",
                data=json.dumps(
                    {"conversation": "c1", "id": "3", "input": "to_b", "state": state1}
                ).encode(),
                headers=auth,
            )
            with local.open(req, timeout=20) as r:
                res_b = json.load(r)
            assert (
                res_b["state"]["agent"] == "AgentB"
                and res_b["state"]["mode"] == "snapshot"
            )

            req = Request(
                url + "/v1/run",
                data=json.dumps(
                    {
                        "conversation": "c1",
                        "id": "4",
                        "input": "lookup",
                        "state": res_b["state"],
                    }
                ).encode(),
                headers=auth,
            )
            with local.open(req, timeout=20) as r:
                res_l = json.load(r)
            assert res_l["messages"] == ["Out: FROM_MOD_B:k"]
