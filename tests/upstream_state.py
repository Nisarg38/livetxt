"""Differential check of the pinned state_tracking example. Run as a standalone script."""

import argparse
import asyncio
import hashlib
import json
import os
import runpy
import sys
import tempfile
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from agent_harness import run_agent

from livetxt.testing import serve

SHA = "a5ef7a2ed1d6015412cef628e18beff21b291208f0241a60859493f34f863602"
TURNS = [
    {"input": "", "model_frames": ["Greetings"]},
    {
        "input": "hello",
        "model_frames": [{"name": "adjust_rapport", "args": {"delta": 12}}, "Welcome"],
    },
    {
        "input": "legend",
        "model_frames": [
            {"name": "choose_topic", "args": {"topic": "local_legends"}},
            "Story",
        ],
    },
    *[
        {"input": question, "model_frames": [{"name": tool, "args": {}}, answer]}
        for question, tool, answer in (
            ("another legend", "share_legend", "Second story"),
            ("work", "describe_jobs", "Jobs"),
            ("shop", "list_items_for_sale", "Items"),
            ("anything else", "share_important_info", "News"),
        )
    ],
    {
        "input": "start over",
        "model_frames": [{"name": "return_to_main", "args": {}}, "Again"],
    },
    {"input": "done", "model_frames": ["Bye"], "end": True},
]


async def oracle(source):
    from livekit import agents, plugins
    from livekit.agents import llm

    options = agents.APIConnectOptions()

    class Model(llm.LLM):
        def chat(
            self,
            *,
            chat_ctx,
            tools=None,
            conn_options=options,
            **kwargs,
        ):
            return Stream(
                self, chat_ctx=chat_ctx, tools=tools or [], conn_options=conn_options
            )

    class Stream(llm.LLMStream):
        async def _run(self):
            frame = frames.pop(0)
            if isinstance(frame, str):
                delta = llm.ChoiceDelta(content=frame)
            else:
                delta = llm.ChoiceDelta(
                    tool_calls=[
                        llm.FunctionToolCall(
                            name=frame["name"],
                            arguments=json.dumps(frame["args"]),
                            call_id=str(index),
                        )
                    ]
                )
            self._event_ch.send_nowait(llm.ChatChunk(id=str(index), delta=delta))

    model = Model()
    sessions = []
    changes = []

    class Roomless(agents.AgentSession):
        def __class_getitem__(cls, tp):
            return cls

        def __init__(self, **kwargs):
            for key in ("stt", "tts", "vad"):
                kwargs.pop(key, None)
            super().__init__(**kwargs)

            @self.on("conversation_item_added")
            def capture(event):
                if event.item.type == "agent_handoff":
                    changes.append(type(self.current_agent).__name__)

            sessions.append(self)

        async def start(self, agent, **kwargs):
            await super().start(agent=agent, record=False)

    # Only this standalone oracle elides audio construction. All agent/tool
    # code, context updates, inference scheduling and handoffs run on LiveKit.
    with patch.object(
        plugins,
        "silero",
        SimpleNamespace(VAD=SimpleNamespace(load=lambda: None)),
        create=True,
    ):
        app = runpy.run_path(str(source))

    async def connect():
        pass

    proc = agents.JobProcess(
        executor_type=agents.JobExecutorType.PROCESS,
        user_arguments=None,
        http_proxy=None,
    )
    app["server"].setup_fnc(proc)
    ctx = SimpleNamespace(
        room=SimpleNamespace(name="conv1"), connect=connect, proc=proc
    )
    app["entrypoint"].__globals__.update(
        AgentSession=Roomless,
        inference=SimpleNamespace(
            LLM=lambda **kw: model, STT=lambda **kw: None, TTS=lambda **kw: None
        ),
    )
    seen = set()
    expected = []
    for index, turn in enumerate(TURNS):
        changes.clear()
        frames = list(turn["model_frames"])
        if not index:
            await app["entrypoint"](ctx)
            (session,) = sessions
        if turn["input"]:
            await session.run(user_input=turn["input"])
        if session._activity._on_enter_task:
            await session._activity._on_enter_task
        assert not frames
        history = session.history.items
        fresh = [i for i in history if i.id not in seen]
        seen.update(i.id for i in fresh)
        expected.append(
            {
                "agent": type(session.current_agent).__name__,
                "userdata": asdict(session.userdata),
                "messages": [
                    i.text_content
                    for i in fresh
                    if getattr(i, "role", None) == "assistant"
                ],
                "calls": [
                    (i.name, json.loads(i.arguments))
                    for i in fresh
                    if i.type == "function_call"
                ],
                "outputs": [
                    (i.name, i.output, i.is_error)
                    for i in fresh
                    if i.type == "function_call_output"
                ],
                "changes": list(changes),
                "history": [
                    (i.role, i.text_content)
                    for i in history
                    if getattr(i, "role", None) in ("user", "assistant")
                ],
            }
        )
    await session.aclose()
    return expected


def compare(rows, expected):
    for index, ((code, result), reference) in enumerate(
        zip(rows, expected, strict=True)
    ):
        assert code == 200, (index, result)
        state = result["state"]
        tools = [e for e in result["events"] if e["type"] == "tool"]
        actual = {
            "agent": state["agent"],
            "userdata": state["userdata"],
            "messages": result["messages"],
            "calls": [(e["name"], e["args"]) for e in tools],
            "outputs": [(e["name"], e["output"], e["is_error"]) for e in tools],
            "changes": [
                e["agent"] for e in result["events"] if e["type"] == "agent_changed"
            ],
            "history": [
                (i["role"], "\n".join(i["content"]))
                for i in state["history"]["items"]
                if i.get("role") in ("user", "assistant")
            ],
        }
        assert state["closed"] == TURNS[index].get("end", False)
        assert actual == reference, (
            index,
            [(k, actual[k], v) for k, v in reference.items() if actual[k] != v],
        )


def workers(source):
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        (root / "node_modules").symlink_to(
            Path(__file__).resolve().parents[1] / "node_modules"
        )
        with serve(
            [Path(sys.executable).parent / "livetxt", "dev", source, "--simulate"], root
        ) as host:
            state = None
            for i, turn in enumerate(TURNS):
                body = {
                    **turn,
                    "conversation": "conv1",
                    "id": str(i + 1),
                    "state": state,
                }

                def send(payload):
                    return httpx.post(
                        host + "/v1/run", json=payload, trust_env=False, timeout=30
                    )

                response = send(body)
                result = response.json()
                yield response.status_code, result
                body["state"] = state = result["state"]
                retry = send(body).json()
                assert retry["duplicate"] and retry["state"] == state
                assert send({**body, "input": "changed"}).status_code == 409


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("root", type=Path)
    parser.add_argument("--workers", action="store_true")
    args = parser.parse_args()
    source = args.root.resolve() / "docs/examples/state_tracking/state_tracking.py"
    assert hashlib.sha256(source.read_bytes()).hexdigest() == SHA
    os.environ["PYTHON_DOTENV_DISABLED"] = "1"
    expected = asyncio.run(asyncio.wait_for(oracle(source), 45))
    for engine in ("portable", "sdk"):
        compare(run_agent(source, engine=engine, turns=TURNS), expected)
        print(engine, "matched continuous SDK", len(TURNS), flush=True)
    if args.workers:
        compare(workers(source), expected)
        print("workerd matched continuous SDK and retry checks", len(TURNS))
    assert hashlib.sha256(source.read_bytes()).hexdigest() == SHA
