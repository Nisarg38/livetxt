"""Write-only list bindings, replay and caller durability."""

import json
import runpy
import sqlite3
import sys

import pytest

from examples.caller import transact_turn
from livetxt.cli import build, main

AGENT = """
from livekit.agents import Agent, AgentSession, AgentServer, cli, function_tool
from records import ORDERS as entries
server = AgentServer()

@function_tool
async def order(item: str) -> str:
    try:
        obj = {"item": item}
        entries.append(obj)
        if item == "mutated":
            obj["item"] = "edited"
        entries.append({"audit": item} if item != "bad" else {1,2})
    except Exception:
        return "caught"
    return "stored"

@server.rtc_session()
async def start(ctx):
    await AgentSession(llm="openai/gpt-4o-mini").start(
        agent=Agent(instructions="orders", tools=[order]))
if __name__ == "__main__":
    cli.run_app(server)
"""


@pytest.fixture
def worker(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "records.py").write_text('title = "✦"; ORDERS: list = [\n]\n')
    entry = tmp_path / "worker.py"
    entry.write_text(AGENT)
    return entry


@pytest.mark.parametrize("engine", ["portable", "sdk"])
def test_journal_and_sink(worker, engine):
    root = build(
        worker, "test", True, True, "python", engine, shared_append="records.ORDERS"
    )
    module = runpy.run_path(str(root / "main.py"))
    dispatch = module["dispatch"]
    dispatch.__globals__["LOCAL_KEY"] = "x" * 64

    def turn(who, number, item, state=None):
        frames = [{"name": "order", "args": {"item": item}}, "ok"] if item else ["next"]
        req = {
            "id": str(number),
            "conversation": who,
            "input": item or "continue",
            "model_frames": frames,
            "state": state,
        }
        response = dispatch(
            "/v1/run", "POST", {"content-type": "application/json"}, json.dumps(req)
        )
        return response.status, json.loads(response.body)

    def writes(result):
        return [e for e in result["events"] if e["type"] == "collection_append"]

    code, first = turn("a", 1, "tea")
    assert code == 200, first
    records = writes(first)
    assert [e["value"] for e in records] == [{"item": "tea"}, {"audit": "tea"}]
    ids = {e["id"] for e in records}
    assert len(ids) == 2
    assert writes(turn("a", 1, "tea")[1]) == records
    assert not ids.intersection(e["id"] for e in writes(turn("b", 1, "tea")[1]))
    code, duplicate = turn("a", 1, "tea", first["state"])
    assert code == 200 and duplicate["duplicate"] and not duplicate["events"]
    assert turn("a", 1, "edited", first["state"])[0] == 409
    code, next_turn = turn("a", 2, None, first["state"])
    assert code == 200 and not writes(next_turn)
    code, bad = turn("a", 3, "bad", next_turn["state"])
    assert code == 422 and "state" not in bad and "events" not in bad, bad
    code, changed = turn("a", 3, "mutated", next_turn["state"])
    assert code == 409 and "state" not in changed and "events" not in changed
    assert worker.read_text() == AGENT


@pytest.mark.parametrize(
    "line",
    [
        "print(entries)",
        "entries.clear()",
        "copy = entries",
        "import records as r; print(r.ORDERS)",
    ],
)
def test_reject_non_append(worker, line):
    worker.write_text(AGENT + "\n" + line)
    with pytest.raises(ValueError, match="write-only"):
        build(worker, "test", shared_append="records.ORDERS")


def test_cli_binding(worker, monkeypatch, capsys):
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "livetxt",
            "deploy",
            str(worker),
            "--shared-append",
            "records.ORDERS",
            "--plan",
        ],
    )
    main()
    assert "workers / portable" in capsys.readouterr().out
    monkeypatch.setattr(
        sys,
        "argv",
        ["livetxt", "build", str(worker), "--shared-append", "records.TYPO"],
    )
    with pytest.raises(SystemExit):
        main()
    assert "empty module list" in capsys.readouterr().err


def test_atomic_caller(tmp_path):
    db = tmp_path / "store.db"
    body = {"conversation": "a", "id": "1", "input": "hello"}
    record = {
        "type": "collection_append",
        "collection": "records.ORDERS",
        "id": "abc",
        "value": {"item": "tea"},
    }
    result = {"events": [record], "state": {"version": 1}, "messages": ["ok"]}
    with pytest.raises(sqlite3.IntegrityError):
        transact_turn(db, body, lambda req: dict(result, events=[record, record]))

    def run(req):
        assert req["state"] is None
        return result

    assert transact_turn(db, body, run) == ["ok"]
    assert transact_turn(db, body, pytest.fail) == []
    with pytest.raises(ValueError, match="Conflicting"):
        transact_turn(db, dict(body, input="other"), pytest.fail)
    with sqlite3.connect(db) as conn:
        for table in ("collection_records", "outbox", "conversations"):
            assert conn.execute("SELECT COUNT(*) FROM " + table).fetchone() == (1,)


def test_restart_after_commit_and_concurrent_delivery(tmp_path):
    import subprocess
    from concurrent.futures import ThreadPoolExecutor
    from pathlib import Path

    database = tmp_path / "caller.db"
    source = """
import os, sys
from examples.caller import transact_turn
def run(req):
    return {"state":{"version":1},"messages":["accepted"],"events":[
        {"type":"collection_append","collection":"records.ORDERS","id":"first","value":1}
    ]}
transact_turn(sys.argv[1], {"conversation":"a","id":"1","input":"tea"}, run)
os._exit(77)
"""
    proc = subprocess.run(
        [sys.executable, "-c", source, str(database)],
        cwd=Path(__file__).resolve().parents[1],
        check=False,
        timeout=30,
    )
    assert proc.returncode == 77
    body = {"conversation": "a", "id": "1", "input": "tea"}
    assert transact_turn(database, body, pytest.fail) == []

    def deliver(who):
        def run(req):
            return {
                "state": {"version": 1},
                "messages": ["ok"],
                "events": [
                    {
                        "type": "collection_append",
                        "collection": "records.ORDERS",
                        "id": who,
                        "value": who,
                    }
                ],
            }

        return transact_turn(database, dict(body, conversation=who), run)

    with ThreadPoolExecutor(4) as pool:
        outcomes = list(pool.map(deliver, "bbccdd"))
    assert outcomes.count(["ok"]) == 3
    with sqlite3.connect(database) as db:
        assert db.execute(
            "SELECT count(DISTINCT conversation) FROM collection_records"
        ).fetchone() == (4,)
        assert db.execute("SELECT count(*) FROM outbox").fetchone() == (4,)


@pytest.mark.parametrize("args", [["deploy", "--plan"], ["build"], ["check"]])
def test_imported_append_needs_persistence(worker, monkeypatch, capsys, args):
    monkeypatch.setattr(sys, "argv", ["livetxt", args[0], str(worker), *args[1:]])
    with pytest.raises(SystemExit) as error:
        main()
    assert error.value.code != 0
    captured = capsys.readouterr()
    assert "--shared-append records.ORDERS" in captured.out + captured.err
    assert not (worker.parent / ".livetxt").exists()
