"""Cold restart demo. The upstream agent file is never rewritten."""

import argparse
import asyncio
import hashlib
import json
import os
import secrets
import subprocess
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


def process():
    from livetxt.core.runner import execute

    path, request, prior, provider, model_name = json.load(sys.stdin)
    if provider:
        from livekit.plugins import openai

        model = openai.responses.LLM(
            use_websocket=False,
            store=False,
            parallel_tool_calls=False,
            max_output_tokens=768,
            model=model_name,
            api_key=os.environ["OPENAI_API_KEY"],
            base_url=os.getenv("OPENAI_BASE_URL", "https://api.openai.com/v1"),
        )
    else:
        sys.path.insert(0, str(Path(__file__).parent / "tests" / "core"))
        from gate import script

        model = script()
        model.frames = TURNS[int(request["id"])][1].copy()
    result = asyncio.run(
        asyncio.wait_for(execute(Path(path), request, prior, model), timeout=60)
    )
    if not provider and (model.missing or model.frames):
        raise RuntimeError("Script and SDK model requests did not match")
    print("\nDEMO " + json.dumps(result), flush=True)
    os._exit(0)


def main():
    from livetxt.core.api import run

    parser = argparse.ArgumentParser()
    parser.add_argument("worker", type=Path)
    parser.add_argument("--provider", action="store_true")
    parser.add_argument("--model", default=os.getenv("OPENAI_MODEL", "gpt-6-luna"))
    args = parser.parse_args()
    worker = args.worker.resolve()
    if hashlib.sha256(worker.read_bytes()).hexdigest() != SHA:
        parser.error("Expected the pinned upstream state_tracking.py. See README.")
    if args.provider and not os.getenv("OPENAI_API_KEY"):
        parser.error("Supply OPENAI_API_KEY for --provider")

    def invoke(path, request, prior):
        env = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith(("LIVETXT_", "LIVEKIT_"))
            and (args.provider or not k.startswith("OPENAI_"))
        }
        env["PYTHON_DOTENV_DISABLED"] = "1"
        p = subprocess.run(
            [sys.executable, __file__, "child"],
            cwd=worker.parent,
            env=env,
            input=json.dumps([str(path), request, prior, args.provider, args.model]),
            text=True,
            stdout=subprocess.PIPE,
            check=True,
            timeout=90,
        )
        return json.loads(p.stdout.rsplit("\nDEMO ", 1)[1])

    state = None
    key = secrets.token_bytes(32)
    seen = set()
    for i, (text, _) in enumerate(TURNS):
        status, out = run(
            worker,
            key,
            dict(conversation="demo", id=str(i), input=text, state=state),
            invoke,
        )
        if status != 200:
            raise RuntimeError(out)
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
    if sys.argv[1:] == ["child"]:
        process()
    else:
        main()
