"""Offline SDK Relay checks. No SDK core worker enables this mode."""

import json
import secrets
from pathlib import Path

import pytest

from livetxt.core import TurnError, run_turn
from livetxt.relay import main
from livetxt.relay.tasks import simulate_turn

WORKER = Path(__file__).resolve().parents[1] / "examples/approval/worker.py"


def test_relay_cli_nested_tasks(capsys):
    main(
        [
            "simulate",
            str(WORKER),
            "--cases",
            str(WORKER.with_name("sdk.json")),
            "--replay-safe",
        ]
    )
    rows = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [r["pending"] for r in rows] == [False, True, True, False]
    assert rows[-1]["agent"] == "Shop"


def test_relay_rejects_divergence_before_next_input(tmp_path):
    key = secrets.token_bytes(32)
    fixture = tmp_path / "fixture.py"
    fixture.write_text(
        "import secrets\ndef project(session): return secrets.token_hex(16)\n"
    )
    req = dict(id="1", conversation="relay", input="hello", model_frames=["Hi"])
    out = simulate_turn(WORKER, req, key=key, fixture=fixture)
    retry = dict(req, state=out["state"])
    assert simulate_turn(WORKER, retry, key=key, fixture=fixture) == out
    with pytest.raises(TurnError, match="diverged") as e:
        simulate_turn(WORKER, dict(retry, id="2"), key=key, fixture=fixture)
    assert e.value.status == 409
    with pytest.raises(TurnError) as e:
        run_turn(
            WORKER,
            dict(id="2", conversation="relay", input="hello", state=out["state"]),
            key=key,
        )
    assert e.value.status == 409
    fixture.write_text("def project(session): return 1\n")
    with pytest.raises(TurnError) as e:
        simulate_turn(WORKER, retry, key=key, fixture=fixture)
    assert e.value.status == 409


@pytest.mark.parametrize(
    "effect",
    [
        "open('persist','w')",
        "socket.create_connection(('127.0.0.1',1))",
        "subprocess.run(['true'])",
        "__import__('sqlite3').connect('persist')",
    ],
)
def test_no_effect_even_if_caught(tmp_path, effect):
    worker = tmp_path / "worker.py"
    worker.write_text(
        WORKER.read_text().replace(
            "quantity = await Quantity()",
            f"""import socket, subprocess
        try:
            {effect}
        except Exception:
            pass
        quantity = await Quantity()""",
        )
    )
    req = dict(
        id="1",
        conversation="test",
        input="Order",
        model_frames=[{"name": "order", "args": {}}],
    )
    with pytest.raises(TurnError, match="External I/O") as e:
        simulate_turn(worker, req, key=secrets.token_bytes(32))
    assert e.value.status == 422
    assert not (tmp_path / "persist").exists()


def test_checkpoint_skips_finished_tools(tmp_path):
    # A second call to the original tool in a later interpreter would raise.
    worker = tmp_path / "worker.py"
    worker.write_text(
        WORKER.read_text().replace(
            "quantity = await Quantity()",
            """import os
        if os.path.exists("closed"):
            raise RuntimeError("earlier tool ran again")
        quantity = await Quantity()""",
        )
    )
    from livetxt.relay import cases

    steps = cases(WORKER.with_name("sdk.json"))
    key = secrets.token_bytes(32)
    state = None
    for step, n in zip(steps, (0, 1, 2, 0), strict=True):
        request = dict(step["request"], id=step["id"], conversation="cart", state=state)
        result = simulate_turn(worker, request, key=key, checkpoint=True)
        state = result["state"]
        assert len(state["steps"]) == n
        assert (
            simulate_turn(worker, dict(request, state=state), key=key, checkpoint=True)
            == result
        )
    (tmp_path / "closed").touch()
    follow = dict(request, id="next", state=state, input="Thanks", model_frames=["Bye"])
    result = simulate_turn(worker, follow, key=key, checkpoint=True)
    assert result["application"] == {"quantity": 3, "confirmed": 1}
    assert result["messages"] == ["Bye"]
    with pytest.raises(TurnError, match="Stale"):
        simulate_turn(
            worker, request | {"state": result["state"]}, key=key, checkpoint=True
        )


def test_commit_rollback_race_and_lost_response(tmp_path):
    import runpy
    import sqlite3
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    submit = runpy.run_path(str(WORKER.parents[1] / "relay_caller.py"))["submit"]
    path = tmp_path / "caller.sqlite"
    prompt = {"id": "b", "conversation": "room", "input": "book"}

    def run(req):
        return dict(
            state=dict(memory={"booked": True}, steps=[]),
            pending=False,
            application="booked",
        )

    def commit(db, scope, rid, prior, current):
        assert prior is None and current == "booked"
        db.execute("CREATE TABLE IF NOT EXISTS effects(scope TEXT)")
        db.execute("INSERT INTO effects VALUES(?)", (scope,))

    def crash(*args):
        commit(*args)
        raise RuntimeError("lost before commit")

    with pytest.raises(RuntimeError, match="lost before commit"):
        submit(path, "alice", prompt, run=run, apply=crash)
    barrier = Barrier(2)

    def race(req):
        barrier.wait(timeout=10)
        return run(req)

    with ThreadPoolExecutor(2) as pool:
        results = list(
            pool.map(
                lambda p: submit(path, p, prompt, run=race, apply=commit),
                ["alice", "alice"],
            )
        )

    def unreachable(*args):
        pytest.fail("retried prior effect")

    assert (
        results[0]
        == results[1]
        == submit(path, "alice", prompt, run=unreachable, apply=unreachable)
    )
    submit(path, "bob", prompt, run=run, apply=commit)
    with sqlite3.connect(path) as db:
        assert db.execute(
            "SELECT count(*),count(distinct scope) FROM effects"
        ).fetchone() == (2, 2)


def test_live_decisions_are_requested_once_per_new_model_call():
    # The host only knows the next answer when the SDK exposes the active tools.
    seen = []

    def respond(prompt):
        seen.append((prompt["request_id"], prompt["index"]))
        last = prompt["history"][-1]
        if last["type"] == "function_call_output":
            assert last["name"] == "order" and last["output"] == "Total 7"
            return "Order complete"
        text = last["content"][0]
        tool, args = {
            "Order": ("order", {}),
            "Seven": ("choose", {"quantity": 7}),
            "Yes": ("answer", {"yes": True}),
        }[text]
        assert tool in prompt["tools"]
        return {"name": tool, "args": args}

    opts = dict(key=secrets.token_bytes(32), checkpoint=True, respond=respond)
    state = None
    for i, text in enumerate(("Order", "Seven", "Yes")):
        req = dict(conversation="cart", id=str(i), input=text, state=state)
        result = simulate_turn(WORKER, req, **opts)
        state = json.loads(json.dumps(result["state"], sort_keys=True))
        assert simulate_turn(WORKER, dict(req, state=state), **opts) == result
        assert result["pending"] == (i < 2)
    assert seen == [("0", 0), ("1", 0), ("2", 0), ("2", 1)]
    assert result["messages"] == ["Order complete"]
    assert state["steps"] == [] and result["application"]["quantity"] == 7
    with pytest.raises(TurnError, match="no scripted frames"):
        simulate_turn(WORKER, dict(req, model_frames=["Injected"]), **opts)


def test_callback_failure_returns_no_result():
    def fail(_):
        raise RuntimeError("sensitive provider detail")

    with pytest.raises(TurnError) as err:
        simulate_turn(
            WORKER,
            dict(conversation="cart", id="a", input="Order"),
            key=secrets.token_bytes(32),
            respond=fail,
        )
    assert err.value.status == 502
    assert "sensitive" not in str(err.value)
