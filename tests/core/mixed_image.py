"""Run the pinned otel_trace worker inside its packaged SDK image, offline."""

import hashlib
import secrets
import subprocess
import sys
from pathlib import Path

SOURCE = "5800993193ed0136001bfd6e24d437cf51316fce99304ecc5fbe46ffcaa41da0"


def inside():
    from livetxt.core import TurnError, run_turn

    worker = Path("/opt/app/otel_trace.py")
    assert hashlib.sha256(worker.read_bytes()).hexdigest() == SOURCE
    factory = Path("/tmp/factory.py")
    factory.write_text(
        sys.stdin.read()
        + """
from livetxt import request_id
model = script()
model.frames = [
    ["Hello", {"name": "lookup_weather", "args": {"location": "Paris"}}, "Sunny"],
    ["70 degrees."],
    [{"name": "transfer_to_alloy", "args": {}}, "Transfer failed"],
][int(request_id())]

def create_model(*args, **kwargs):
    return model
"""
    )
    key = secrets.token_bytes(32)
    state = None
    for i, text in enumerate(
        ["Weather in Paris?", "What temperature?", "Transfer to Alloy"]
    ):
        request = {"input": text, "id": str(i), "conversation": "mixed", "state": state}
        try:
            result = run_turn(worker, request, key=key, model_factory=factory)
        except TurnError as exc:
            assert (
                i == 2
                and exc.status == 422
                and "Realtime model unavailable" in str(exc)
            ), exc
            print(
                "Kelly weather and follow-up passed. Alloy transfer refused with 422."
            )
            return
        state = result["state"]
        assert state["memory"]["agent"].endswith(":Kelly")
        if i == 0:
            assert any(
                e["type"] == "tool_output"
                and not e["error"]
                and "70 degrees" in e["output"]
                for e in result["events"]
            )
        assert i < 2 and result["messages"] == [["Hello", "Sunny"], ["70 degrees."]][i]
    raise AssertionError("Missing transfer refusal")


if __name__ == "__main__":
    if sys.argv[1] == "inside":
        inside()
    else:
        demo = (Path(__file__).resolve().parents[2] / "demo.py").read_text()
        subprocess.run(
            [
                "docker",
                "run",
                "--rm",
                "--pull=never",
                "--network=none",
                "--read-only",
                "--cap-drop=ALL",
                "--tmpfs",
                "/tmp:rw,nosuid,size=128m",
                "-i",
                "--entrypoint",
                "python",
                sys.argv[1],
                "-c",
                Path(__file__).read_text(),
                "inside",
            ],
            input=demo,
            text=True,
            check=True,
        )
