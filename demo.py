"""Cold restart demo. The upstream agent file is never rewritten."""

import argparse
import hashlib
import json
import os
import secrets
import sys
from pathlib import Path

SHA = "a5ef7a2ed1d6015412cef628e18beff21b291208f0241a60859493f34f863602"
TURNS = [
    (
        "Hello! Please use adjust_rapport to raise rapport by 12.",
        [
            "Welcome!",
            {"name": "adjust_rapport", "args": {"delta": 12}},
            "Good to see a friend.",
        ],
    ),
    (
        "Use return_to_main now to start over.",
        [{"name": "return_to_main", "args": {}}, "Welcome back!"],
    ),
    ("How well do you know me?", ["We're friends."]),
]


def script():
    from livekit.agents import APIConnectOptions, llm

    class Model(llm.LLM):
        frames = []
        missing = False

        def chat(self, *, chat_ctx, tools=None, **kw):
            return Stream(
                self,
                chat_ctx=chat_ctx,
                tools=tools or [],
                conn_options=kw.get("conn_options", APIConnectOptions()),
            )

    class Stream(llm.LLMStream):
        async def _run(self):
            if not self._llm.frames:
                self._llm.missing = True
                return
            f = self._llm.frames.pop(0)
            delta = (
                llm.ChoiceDelta(content=f)
                if isinstance(f, str)
                else llm.ChoiceDelta(
                    tool_calls=[
                        llm.FunctionToolCall(
                            name=f["name"],
                            arguments=json.dumps(f["args"]),
                            call_id=os.urandom(8).hex(),
                        )
                    ]
                )
            )
            self._event_ch.send_nowait(llm.ChatChunk(id="answer", delta=delta))

    return Model()


def create_model(*args, **kwargs):
    from livetxt import request_id

    if os.getenv("DEMO_PROVIDER"):
        from livekit.plugins import openai

        return openai.responses.LLM(
            use_websocket=False,
            store=False,
            parallel_tool_calls=False,
            max_output_tokens=768,
            model=os.environ["DEMO_PROVIDER"],
            api_key=os.environ["OPENAI_API_KEY"],
            base_url=os.getenv("OPENAI_BASE_URL", "https://api.openai.com/v1"),
        )
    model = script()
    model.frames = TURNS[int(request_id())][1].copy()
    return model


def voice(worker, check):
    """Use the original voice worker, without installing the text adapter."""
    from importlib.util import find_spec

    if (
        find_spec("livekit.plugins") is None
        or find_spec("livekit.plugins.silero") is None
    ):
        raise SystemExit(
            "Install voice dependencies with python -m pip install '.[voice]'"
        )
    command = [sys.executable, str(worker), "console"]
    if not check:
        os.execv(sys.executable, command)

    import runpy
    import subprocess
    from livekit.agents import JobExecutorType, JobProcess
    from livekit.plugins.silero import VAD

    os.environ["PYTHON_DOTENV_DISABLED"] = "1"
    worker_module = runpy.run_path(str(worker))
    process = JobProcess(
        executor_type=JobExecutorType.PROCESS, user_arguments=None, http_proxy=None
    )
    worker_module["prewarm"](process)
    if not isinstance(process.userdata.get("vad"), VAD):
        raise RuntimeError("The upstream worker did not load its Silero model")
    subprocess.run([*command, "--help"], check=True, stdout=subprocess.DEVNULL)
    print(
        "Silero prewarm and LiveKit console import passed. Audio devices and inference were not tested."
    )


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("worker", type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--provider",
        action="store_true",
        help="Use the OpenAI Responses API for the three text turns",
    )
    mode.add_argument(
        "--voice", action="store_true", help="Launch the upstream LiveKit voice console"
    )
    mode.add_argument(
        "--voice-check",
        action="store_true",
        help="Load Silero and check the original console CLI offline",
    )
    parser.add_argument("--model", default=os.getenv("OPENAI_MODEL", "gpt-6-luna"))
    args = parser.parse_args()
    worker = args.worker.resolve()
    if not worker.is_file() or hashlib.sha256(worker.read_bytes()).hexdigest() != SHA:
        parser.error("Expected the pinned upstream state_tracking.py. See README.")
    if args.voice or args.voice_check:
        return voice(worker, args.voice_check)
    from livetxt.core import run_turn

    if args.provider and not os.getenv("OPENAI_API_KEY"):
        parser.error("Supply OPENAI_API_KEY for --provider")

    os.environ["PYTHON_DOTENV_DISABLED"] = "1"
    if args.provider:
        os.environ["DEMO_PROVIDER"] = args.model
    else:
        os.environ.pop("DEMO_PROVIDER", None)
        for k in list(os.environ):
            if k.startswith(("OPENAI_", "LIVEKIT_")):
                os.environ.pop(k)
    state = None
    key = secrets.token_bytes(32)
    seen = set()
    for i, (text, _) in enumerate(TURNS):
        out = run_turn(
            worker,
            dict(conversation="demo", id=str(i), input=text, state=state),
            key=key,
            model_factory=__file__,
        )
        if not out["messages"]:
            raise RuntimeError("No assistant reply")
        state = out["state"]
        print(f"Turn {i + 1} | {text}")
        for e in out["events"]:
            if e["type"] == "tool_call":
                seen.add(e["name"])
            if e["type"] == "handoff" and i:
                seen.add("handoff")
            if e["type"] != "message":
                print(e)
        print(out["messages"], state["memory"]["userdata"], flush=True)
    if (
        not {"adjust_rapport", "return_to_main", "handoff"} <= seen
        or state["memory"]["userdata"]["rapport"] != 12
    ):
        raise SystemExit("Model did not complete the tool and handoff demonstration")
    assert hashlib.sha256(worker.read_bytes()).hexdigest() == SHA


if __name__ == "__main__":
    main()
