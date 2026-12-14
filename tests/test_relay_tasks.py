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
