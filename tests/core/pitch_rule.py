"""Run one change to the shop tool through local audio and cold text turns."""

import asyncio
import os
import secrets
from pathlib import Path
from tempfile import TemporaryDirectory

from pitch_voice import WORKER
from pitch_voice import main as voice

from livetxt.core import run_turn

RULE = """        if context.userdata.count + amount > 2:
            raise llm.ToolError("Limit is 2")
"""


def text(worker, add_reply, count):
    state = None
    key = secrets.token_bytes(32)
    for word, expected in zip(
        ["hello", "add 3", "account", "balance"],
        ["Ada said hello", add_reply, "Specialist joined", "Account for Ada"],
        strict=True,
    ):
        request = {
            "conversation": "shop",
            "from": "Ada",
            "id": word,
            "input": word,
            "state": state,
        }
        result = run_turn(worker, request, key=key)
        state = result["state"]
        print("Text>", word, "→", result["messages"], flush=True)
        if result["messages"][-1] != expected:
            raise RuntimeError("Unexpected text reply")
        if word == "add 3":
            outputs = [e for e in result["events"] if e["type"] == "tool_output"]
            if len(outputs) != 1 or outputs[0]["error"] != (count == 0):
                raise RuntimeError("Unexpected tool outcome")
    if state["memory"]["userdata"]["count"] != count:
        raise RuntimeError("Unexpected text count")


if __name__ == "__main__":
    os.environ.pop("LIVETXT_CHANNEL", None)
    source = WORKER.read_text()
    anchor = "        context.userdata.count += amount"
    if source.count(anchor) != 1:
        raise RuntimeError("Review the demo rule insertion point")
    with TemporaryDirectory() as directory:
        worker = Path(directory) / "worker.py"
        for change, reply, count in [
            ("", "Result 3", 3),
            (RULE, "Result Limit is 2", 0),
        ]:
            print(change or "Original worker", flush=True)
            worker.write_text(source.replace(anchor, change + anchor))
            asyncio.run(voice(worker, add_reply=reply, count=count))
            text(worker, reply, count)
