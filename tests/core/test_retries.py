"""Retry behavior at the SDK library and caller boundaries."""

import json
import os
import secrets
import subprocess
import sys
from pathlib import Path

import pytest

from livetxt.core import TurnError, run_turn
from livetxt.core.api import Responses

ROOT = Path(__file__).resolve().parents[2]
WORKER = ROOT / "worker.py"


def test_shared_cache_and_response_ownership():
    cache = Responses()
    request = {"conversation": "shared", "id": "one", "input": "add 2"}
    key = secrets.token_bytes(32)
    first = run_turn(WORKER, request, key=key, cache=cache)
    original = json.loads(json.dumps(first))
    first["messages"].clear()
    first["events"].clear()
    assert first["state"] == original["state"]
    first["state"]["memory"].clear()
    retry = run_turn(WORKER, dict(request, state=None), key=key, cache=cache)
    assert retry == original
    retry["messages"].clear()
    assert run_turn(WORKER, request, key=key, cache=cache) == original
    other = secrets.token_bytes(32)
    second = run_turn(WORKER, request, key=other, cache=cache)
    assert second["state"]["signature"] != original["state"]["signature"]
    with pytest.raises(TurnError) as error:
        run_turn(WORKER, dict(request, state=second["state"]), key=key)
    assert error.value.status == 409
    replay = run_turn(WORKER, dict(request, state=original["state"]), key=key)
    replay["messages"].clear()
    assert replay["state"]["result"]["messages"]
    replay["state"].clear()
    assert original["state"]["memory"]
    with pytest.raises(TurnError) as mismatch:
        run_turn(WORKER, request, key=key, cache=cache, model_factory=WORKER)
    assert mismatch.value.status == 409


def test_caller_process_loss_concurrent_delivery_and_old_retries(tmp_path):
    # A separate caller interpreter for each attempt, including both duplicates.
    code = """
import json, os, sys
from durable_caller import submit
from livetxt.core import TurnError
try:
    result = submit(sys.argv[1], sys.argv[2], 'thread', sys.argv[3], sys.argv[4],
                    worker=sys.argv[5], key=os.environ['TEST_KEY'].encode())
    if sys.argv[6] == "drop":
        os._exit(75)
    print(json.dumps(result))
except TurnError as exc:
    print(json.dumps(exc.status))
"""
    env = dict(os.environ, TEST_KEY=secrets.token_hex(32))
    worker = tmp_path / "worker.py"
    worker.write_text(
        WORKER.read_text().replace(
            "context.userdata.count += amount",
            """with open("calls", "a") as log:
            log.write(str(amount) + "\\n")
        context.userdata.count += amount""",
        )
    )

    def start(user, rid, text, mode="send"):
        return subprocess.Popen(
            [
                sys.executable,
                "-c",
                code,
                str(tmp_path),
                user,
                rid,
                text,
                str(worker),
                mode,
            ],
            cwd=ROOT / "examples",
            env=env,
            stdout=subprocess.PIPE,
            text=True,
        )

    def result(proc):
        stdout, _ = proc.communicate(timeout=140)
        assert proc.returncode == 0
        return json.loads(stdout)

    a, duplicate, b = map(
        result,
        [
            start("a", "1", "add 2"),
            start("a", "1", "add 2"),
            start("b", "1", "add 9"),
        ],
    )
    assert a == duplicate
    assert a["messages"][-1] == "Result 2"
    assert b["messages"][-1] == "Result 9"
    assert result(start("a", "2", "fail")) == 500
    assert result(start("a", "2", "add 3"))["messages"] == ["Result 5"]
    assert result(start("a", "1", "add 2")) == a
    assert result(start("a", "1", "add 7")) == 409
    lost = start("a", "3", "add 4", "drop")
    assert lost.communicate(timeout=140)[0] == "" and lost.returncode == 75
    assert result(start("a", "3", "add 4"))["messages"] == ["Result 9"]
    assert sorted((tmp_path / "calls").read_text().splitlines()) == ["2", "3", "4", "9"]
