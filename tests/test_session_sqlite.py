"""Cold SDK turns with an explicit private SQLite binding."""

import base64
import importlib.util
import json
import secrets
import sqlite3
import zlib
from types import SimpleNamespace

import pytest

from livetxt.cli import build
from livetxt.project import Project
from livetxt.sqlite_session import install_session_database

SOURCE = """
import os
from pathlib import Path
import sqlite3
from livekit.agents import AgentSession, Agent, AgentServer, cli, function_tool
server=AgentServer()
@function_tool
async def add(value: str) -> str:
    with sqlite3.connect("data/items.db") as db:
        db.execute("insert into items values (?)", (value,))
        return str(db.execute("select count(*) from items").fetchone()[0])

@server.rtc_session()
async def run(ctx):
    Path("./data").mkdir(0o755, True, True)
    os.makedirs("./data",0o755,True)
    with sqlite3.connect("data/items.db") as db:
        db.execute("create table if not exists items(value)")
    await AgentSession(llm="openai/gpt-4o-mini").start(agent=Agent(instructions="add",tools=[add]))
if __name__=="__main__":
    cli.run_app(server)
"""


def bundle(tmp_path, monkeypatch, source=SOURCE):
    monkeypatch.chdir(tmp_path)
    worker = tmp_path / "worker.py"
    worker.write_text(source)
    root = build(
        worker, "test", True, True, "python", "sdk", session_sqlite="data/items.db"
    )
    spec = importlib.util.spec_from_file_location("session_db", root / "main.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.LOCAL_KEY = secrets.token_hex(32)

    def call(value, status=200, **kw):
        body = {
            "id": value,
            "conversation": "a",
            "input": value,
            "model_frames": [{"name": "add", "args": {"value": value}}, "ok", "unused"],
        }
        body.update(kw)
        resp = mod.dispatch(
            "/v1/run", "POST", {"content-type": "application/json"}, json.dumps(body)
        )
        data = json.loads(resp.body)
        assert resp.status == status, str(data)[:300]
        if status != 200:
            assert "state" not in data
        return data

    return call


def rows(state):
    db = sqlite3.connect(":memory:")
    db.deserialize(zlib.decompress(base64.b64decode(state["sqlite_image"])))
    return db.execute("select * from items").fetchall()


def test_cold_session_sqlite(tmp_path, monkeypatch):
    call = bundle(tmp_path, monkeypatch)
    first = call("one")
    assert {"type": "unused_model_frames", "count": 1} in first["events"]
    state = first["state"]
    assert rows(state) == [("one",)]
    assert call("one", state=state)["duplicate"]
    call("one", 409, state=state, input="changed")
    call("two", 409, sqlite_seed=state)
    closed = call("two", state=state, end=True)["state"]
    assert rows(closed) == [("one",), ("two",)]
    call("three", 409, conversation="b", sqlite_seed=closed)
    call("three", 409, sqlite_seed=dict(closed, sqlite_image=""))
    resumed = call("three", sqlite_seed=closed)["state"]
    assert call("three", sqlite_seed=closed, state=resumed)["duplicate"]
    call("four", 409, sqlite_seed=closed, state=resumed)
    assert rows(call("four", state=resumed)["state"]) == [
        ("one",),
        ("two",),
        ("three",),
        ("four",),
    ]
    assert rows(call("new", conversation="b")["state"]) == [("new",)]
    assert not (tmp_path / "data").exists()


def test_private_db_policy(tmp_path):
    worker = tmp_path / "worker.py"
    worker.write_text(SOURCE)
    for engine, path in (
        ("portable", "items.db"),
        ("sdk", "../x.db"),
        ("sdk", "/x.db"),
    ):
        with pytest.raises(ValueError, match="session-sqlite"):
            Project(worker, "python", engine, session_sqlite=path)


@pytest.mark.parametrize(
    "operation",
    [
        "attach database ':memory:' as other",
        "pragma journal_mode=wal",
        "select random()",
        "enable_extension",
        "extension",
        "random_default",
        "select load_extension('extension')",
        "select datetime('yesterday')",
        "insert into items values (zeroblob(1100000))",
        "other.db",
        "mkdir",
        "exclusive",
    ],
)
def test_caught_error_is_sticky(operation):
    class Denied(Exception):
        pass

    class Turn:
        def __init__(self):
            self.modules = {}

        journal = SimpleNamespace(request={})
        fault = None

        def reject(self, exc):
            self.fault = exc
            raise exc

    turn = Turn()
    install_session_database(
        turn, lambda mod, **kw: SimpleNamespace(**kw), "data/items.db", Denied
    )
    connect = turn.modules["sqlite3"].connect
    db = connect("data/items.db")
    db.execute("create table if not exists items(value)")
    try:
        if operation == "enable_extension":
            db.enable_load_extension(True)
        elif operation == "extension":
            db.load_extension("extension")
        elif operation == "random_default":
            db.executescript(
                "create table r(x default (random())); insert into r default values;"
            )
        elif operation == "other.db":
            connect(operation)
        elif operation == "mkdir":
            turn.sqlite_mkdir("other", exist_ok=True)
        elif operation == "exclusive":
            turn.sqlite_mkdir("data")
        else:
            db.cursor().execute(operation)
    except (Denied, sqlite3.Error):
        pass
    finally:
        db.close()
        turn.sqlite_close()
    assert turn.fault and turn.fault.args[1] == 409


def test_caught_database_denial_in_worker(tmp_path, monkeypatch):
    source = SOURCE.replace(
        '    Path("./data")',
        """    try:
        sqlite3.connect("data/items.db").execute("ATTACH DATABASE ':memory:' AS other")
    except Exception:
        pass
    Path("./data")""",
    )
    bundle(tmp_path, monkeypatch, source)("denied", 409)


def test_sqlite_defaults_and_caught_clock_divergence():
    class Denied(Exception):
        pass

    class Turn:
        fault = None

        def reject(self, exc):
            self.fault = exc
            raise exc

    class CustomCursor(sqlite3.Cursor):
        pass

    def record(kind, payload, value):
        assert (kind, payload, value) == ("sqlite.now", [], None)
        if drift:
            raise Denied("clock mismatch", 409)
        return "2000-01-02 03:04:05"

    turn = Turn()
    turn.modules = {}
    turn.journal = SimpleNamespace(request={}, replaying=True, record=record)
    install_session_database(
        turn, lambda mod, **kw: SimpleNamespace(**kw), "items.db", Denied
    )
    db = turn.modules["sqlite3"].connect("items.db")
    drift = False
    try:
        c = db.cursor(factory=CustomCursor)
        assert isinstance(c, CustomCursor)
        c.execute(
            "create table t(a default current_timestamp,b default current_date,c default current_time)"
        )
        c.execute("insert into t default values")
        assert c.execute("select * from t").fetchone() == (
            "2000-01-02 03:04:05",
            "2000-01-02",
            "03:04:05",
        )
        drift = True
        with pytest.raises(sqlite3.Error):
            c.execute("select datetime('now')")
        assert turn.fault.args == ("clock mismatch", 409)
    finally:
        db.close()
        turn.sqlite_close()


def test_large_seed_retry(tmp_path, monkeypatch):
    source = SOURCE.replace(
        "AgentSession(llm=", 'AgentSession(userdata="x"*310000, llm='
    )
    call = bundle(tmp_path, monkeypatch, source)
    closed = call("one", end=True)["state"]
    resumed = call("two", sqlite_seed=closed)["state"]
    assert len(json.dumps([closed, resumed])) > 600000
    assert call("two", sqlite_seed=closed, state=resumed)["duplicate"]


def test_os_mkdir_without_exist_ok_is_refused(tmp_path, monkeypatch):
    source = SOURCE.replace(
        'Path("./data").mkdir(0o755, True, True)', 'os.mkdir("data")'
    )
    bundle(tmp_path, monkeypatch, source)("denied", 409)
