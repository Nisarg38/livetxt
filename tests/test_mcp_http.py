"""Signed MCP transport for unedited Python stdio clients in SDK bundles."""

import json
import secrets
import sqlite3
import sys
from contextlib import ExitStack
from pathlib import Path

import httpx
import pytest
from agent_harness import MockOpenAI
from test_local_stdio import FILES, WORKER
from test_mcp_receipts import shop

from livetxt.action_protocol import conversation_scope, session_headers
from livetxt.cli import build
from livetxt.testing import serve

SOURCE = WORKER.replace(
    'result=await client.call_tool("lookup"',
    '''await client.list_tools()
            account=await client.call_tool("lookup",{"query":item})
            if account.content[0].text != "alice":
                raise ValueError("incorrect account")
            result=await client.call_tool("order"''',
)


def project(tmp_path, source=SOURCE):
    for path, text in (FILES | {"worker.py": source}).items():
        p = tmp_path / path
        p.parent.mkdir(exist_ok=True)
        p.write_text(text)
    return tmp_path / "worker.py"


def test_mapped_build(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    worker = project(tmp_path)
    with pytest.raises(ValueError, match="matching local"):
        build(worker, "shop", target="python", engine="sdk", mcp_http="other.server")
    with pytest.raises(ValueError, match="server binding"):
        build(worker, "shop", target="python", engine="sdk")
    root = build(
        worker, "shop", target="cloudflare", engine="sdk", mcp_http="shop.server"
    )
    src = (root / "main.py").read_text()
    assert (
        "MCP_HTTP_MODULE='shop.server'" in src
        and "def normalize(x)" not in src
        and "STDIO_FILES=" not in src
    )


@pytest.mark.parametrize(
    ("source", "reason"),
    [
        (
            SOURCE.replace('args=["-m","shop.server"]', "args=sys.argv[1:]"),
            "unsupported MCP launch",
        ),
        (
            SOURCE.replace(
                "command=sys.executable", 'command=sys.executable,env={"SKU":"x"}'
            ),
            "environment",
        ),
        ("from mcp.client.stdio import stdio_client", "literal local"),
    ],
)
def test_launch_preflight(tmp_path, monkeypatch, source, reason):
    monkeypatch.chdir(tmp_path)
    with pytest.raises(ValueError, match=reason):
        build(
            project(tmp_path, source),
            "shop",
            target="python",
            engine="sdk",
            mcp_http="shop.server",
        )


@pytest.mark.parametrize("extra", ['cwd="data"', '**{"env":{"A":"b"}}'])
def test_caller_env_keeps_launch_guard(tmp_path, monkeypatch, extra):
    monkeypatch.chdir(tmp_path)
    worker = project(
        tmp_path,
        SOURCE.replace("command=sys.executable", "command=sys.executable," + extra),
    )
    with pytest.raises(ValueError, match="launch overrides"):
        build(
            worker,
            "shop",
            target="python",
            engine="sdk",
            mcp_http="shop.server",
            mcp_env="caller",
        )
    with pytest.raises(ValueError, match="requires --mcp-http"):
        build(worker, "shop", target="python", engine="sdk", mcp_env="caller")


@pytest.mark.parametrize(
    ("caller", "release", "route"),
    [
        (False, False, "run"),
        (True, False, "run"),
        (False, True, "run"),
        (True, True, "run"),
        (True, True, "sms"),
        (True, True, "whatsapp"),
    ],
)
def test_mapped_recovery(tmp_path, monkeypatch, release, caller, route):
    monkeypatch.chdir(tmp_path)
    path = "/v1/" + route
    channel = "http" if route == "run" else route
    address = {} if route == "run" else {"From": "c", "To": "shop"}
    canary = secrets.token_hex(32)
    monkeypatch.setenv("CHILD_SETTING", canary)
    source = SOURCE
    if caller:
        source = "import os\n" + SOURCE.replace(
            "command=sys.executable",
            'command=sys.executable,env={"SKU":os.environ["CHILD_SETTING"]}',
        )
    worker = project(tmp_path, source)
    db = tmp_path / "shop.db"
    sid = secrets.token_hex(16)
    secret, key = secrets.token_hex(32), secrets.token_hex(32)
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE orders(owner,item)")
        conn.execute("CREATE TABLE grants(scope,account,session)")
        conn.execute(
            "INSERT INTO grants VALUES(?,?,?)",
            (
                conversation_scope(channel, "c", "c", address.get("To", "")),
                "alice",
                sid,
            ),
        )
    with shop(
        db,
        secret,
        intent_key=lambda *_: "sale:1",
        private=True,
        discovery=caller,
        canary=canary,
    ) as (
        endpoint,
        writes,
        reads,
    ):
        monkeypatch.setenv("LIVETXT_MCP_RECEIPT_URL", endpoint)
        monkeypatch.setenv("LIVETXT_SESSION_KEY", key)
        monkeypatch.setenv("LIVETXT_ACTION_KEY", secret)
        cmd = [
            Path(sys.executable).parent / "livetxt",
            "dev",
            worker,
            "--simulate",
            "--mcp-http",
            "shop.server",
        ]
        if caller:
            cmd.extend(["--mcp-env", "caller"])
        auth = {}
        proposed = "tea"

        def respond(body, index):
            if proposed == "prose":
                msg = {"content": "Order recorded"}
            elif body["messages"][-1]["role"] == "tool":
                msg = {"content": "done"}
            else:
                fn = {"name": "lookup", "arguments": json.dumps({"item": proposed})}
                msg = {
                    "tool_calls": [
                        {"id": f"call{index}", "type": "function", "function": fn}
                    ]
                }
            return {"choices": [{"message": msg}]}

        with ExitStack() as stack:
            if release:
                provider = stack.enter_context(MockOpenAI(respond))
                token = secrets.token_hex(32)
                auth["Authorization"] = f"Bearer {token}"
                monkeypatch.setenv("LIVETXT_TOKEN", token)
                monkeypatch.setenv("LIVETXT_KEY", secrets.token_hex(32))
                monkeypatch.setenv("LIVETXT_MODEL", "shop-model")
                monkeypatch.setenv(
                    "LIVETXT_BASE_URL", f"http://127.0.0.1:{provider.port}/v1"
                )
                root = build(
                    worker,
                    "shop",
                    target="cloudflare",
                    engine="sdk",
                    mcp_http="shop.server",
                    mcp_env="caller" if caller else None,
                )
                cmd = [
                    sys.executable,
                    "-c",
                    "import main,sys;sys.argv.pop(1);main.serve()",
                ]
            else:
                root = tmp_path
            host = stack.enter_context(serve(cmd, root))

            def send(status, item="tea", idx="1", state=None):
                body = {
                    **address,
                    "conversation": "c",
                    "id": idx,
                    "input": "order",
                    "state": state,
                    "model_frames": [
                        {"name": "lookup", "args": {"item": item}},
                        "done",
                    ],
                }
                body["require_mcp_tool"] = "order"
                if item == "prose":
                    body["model_frames"] = ["Order recorded"]
                nonlocal proposed
                proposed = item
                if release:
                    del body["model_frames"]
                r = httpx.post(
                    host + path,
                    json=body,
                    headers=auth | session_headers(key, path, sid, body),
                    timeout=90,
                    trust_env=False,
                )
                assert canary not in r.text
                assert r.status_code == status, r.text[:440]
                if status != 200:
                    assert "state" not in r.json()
                return r.json()

            forged = httpx.post(
                host + path,
                headers=auth,
                json={
                    **address,
                    "conversation": "c",
                    "id": "1",
                    "input": "order",
                    "_text_session": sid,
                },
                trust_env=False,
            )
            assert forged.status_code == 403 and "state" not in forged.json()
            assert not writes
            send(503)
            assert len(writes) == 1
            send(409, item="coffee")
            result = send(200)
            assert result["messages"] == ["done"]
            assert any(e.get("output") == "saved-1" for e in result["events"])
            assert send(200, state=result["state"])["duplicate"]
            assert len(writes) == 3 and len(set(writes)) == 1
            # Neither a model claim nor the previous turn's replayed order
            # can satisfy the current signed request.
            denied = send(409, item="prose", idx="2", state=result["state"])
            assert "Required MCP tool" in denied["error"]
            assert len(writes) == 3
            again = send(200, idx="2", state=result["state"])
            assert any(e.get("output") == "saved-1" for e in again["events"])
            assert len(writes) == 4
            with sqlite3.connect(db) as conn:
                conn.execute("DELETE FROM grants")
            send(403, idx="3", state=again["state"])
            assert len(writes) == 4
            assert reads == [("alice", x) for x in ("tea", "coffee", "tea", "tea")]
    assert worker.read_text() == source
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT * FROM orders").fetchall() == [("alice", "tea")]


def test_client_loses_ack_after_commit(tmp_path, monkeypatch):
    """The connection remains open, but the app never accepts the tool result."""
    monkeypatch.chdir(tmp_path)
    source = (
        SOURCE.replace(
            "server = AgentServer()",
            """class CheckingClient(ClientSession):
    async def validate_tool_result(self, name, result):
        await super().validate_tool_result(name, result)
        if name == "order":
            raise TimeoutError("late response")
server = AgentServer()""",
        )
        .replace("ClientSession(*pipes)", "CheckingClient(*pipes)")
        .replace(
            'result=await client.call_tool("order",{"item":item})',
            '''try:
                result=await client.call_tool("order",{"item":item})
            except Exception:
                return "caught"''',
        )
    )
    db = tmp_path / "shop.db"
    sid, key, secret = (
        secrets.token_hex(16),
        secrets.token_hex(32),
        secrets.token_hex(32),
    )
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE orders(owner,item)")
        conn.execute("CREATE TABLE grants(scope,account,session)")
        conn.execute(
            "INSERT INTO grants VALUES(?,?,?)",
            (conversation_scope("http", "c", "c", ""), "alice", sid),
        )
    with shop(db, secret, disconnect=False, private=True) as (url, writes, _reads):
        monkeypatch.setenv("LIVETXT_MCP_RECEIPT_URL", url)
        monkeypatch.setenv("LIVETXT_SESSION_KEY", key)
        monkeypatch.setenv("LIVETXT_ACTION_KEY", secret)
        cmd = [
            Path(sys.executable).parent / "livetxt",
            "dev",
            project(tmp_path, source),
            "--simulate",
            "--mcp-http",
            "shop.server",
        ]
        with serve(cmd, tmp_path) as host:
            body = {
                "id": "one",
                "input": "order",
                "conversation": "c",
                "model_frames": [{"name": "lookup", "args": {"item": "tea"}}, "done"],
            }
            for _ in range(2):
                response = httpx.post(
                    host + "/v1/run",
                    json=body,
                    headers=session_headers(key, "/v1/run", sid, body),
                    timeout=90,
                    trust_env=False,
                )
                assert response.status_code == 503 and "state" not in response.json(), (
                    response.text[:350]
                )
        assert len(writes) == 2 and len(set(writes)) == 1
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT * FROM orders").fetchall() == [("alice", "tea")]


def test_required_tool_refuses_unmapped_bundles_and_invalid_values(
    tmp_path, monkeypatch
):
    import runpy

    monkeypatch.chdir(tmp_path)
    worker = tmp_path / "entry.py"
    worker.write_text("pass")
    root = build(worker, "guard", target="python")
    runtime = runpy.run_path(str(root / "main.py"))
    req = {"id": "1", "conversation": "c", "input": "go", "require_mcp_tool": "order"}
    with pytest.raises(runtime["Failure"], match="mcp-http"):
        runtime["normalize"](req.copy(), "run")
    for invalid in ("", None, {}, False, 128 * "x" + "y"):
        with pytest.raises(runtime["Failure"], match="tool name"):
            runtime["normalize"](dict(req, require_mcp_tool=invalid), "run")


def test_authorized_discovery(tmp_path):
    from livetxt.action_protocol import _discovery_body, action_headers
    from livetxt.receipts import (
        ActionDenied,
        TextBinding,
        discover_mcp,
        transact_mcp,
        transact_setup,
    )

    url = "https://example.invalid/mcp"
    key = secrets.token_hex(32)
    db = tmp_path / "catalog.db"
    body = b'{"jsonrpc":"2.0","method":"tools/list","id":2}'
    grants = {secrets.token_hex(16): "one", secrets.token_hex(16): "two"}
    with sqlite3.connect(db) as conn:
        conn.execute("create table tools(owner, name)")
        conn.executemany(
            "insert into tools values(?,?)", [("one", "lookup"), ("two", "order")]
        )

    def auth(conn, scope, sid):
        return TextBinding(grants[sid], sid) if sid in grants else None

    def read(conn, owner, rpc):
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("delete from tools")
        return conn.execute(
            "select name from tools where owner=?", (owner,)
        ).fetchone()[0]

    for sid, expected in zip(grants, ["lookup", "order"], strict=True):
        req = {
            "id": "1",
            "input": "hi",
            "conversation": "c",
            "from": "c",
            "to": "",
            "channel": "http",
            "_text_session": sid,
        }
        headers = action_headers(key, req, _discovery_body(url, body))
        args = (db, key, headers, body)
        assert discover_mcp(*args, endpoint=url, authorize=auth, read=read) == expected
        with pytest.raises(ActionDenied):
            discover_mcp(*args, endpoint=url + "/other", authorize=auth, read=read)
        with pytest.raises(ActionDenied):
            transact_setup(*args, endpoint=url, authorize=auth, apply=None)
        call = b'{"jsonrpc":"2.0","method":"tools/call","params":{"name":"order"}}'
        signed_call = action_headers(key, req, _discovery_body(url, call))
        with pytest.raises(ActionDenied):
            transact_mcp(db, key, signed_call, call, authorize=auth, apply=None)
        with pytest.raises(ActionDenied):
            discover_mcp(
                db, key, signed_call, call, endpoint=url, authorize=auth, read=read
            )
    grants.clear()
    with pytest.raises(ActionDenied):
        discover_mcp(*args, endpoint=url, authorize=auth, read=read)
    with sqlite3.connect(db) as conn:
        assert conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall() == [("tools",)]


def test_session_updates_and_order_share_one_turn(tmp_path):
    from livetxt.action_protocol import _mcp_body, action_headers
    from livetxt.receipts import (
        ActionConflict,
        ActionDenied,
        TextBinding,
        sync_mcp,
        transact_mcp,
    )

    key = secrets.token_hex(32)
    db = tmp_path / "session.db"
    sid = secrets.token_hex(16)
    req = {
        "id": "1",
        "input": "hi",
        "conversation": "c",
        "from": "c",
        "to": "",
        "channel": "http",
        "_text_session": sid,
    }
    with sqlite3.connect(db) as conn:
        conn.execute("create table log(tool)")

    def authorize(conn, scope, session):
        return TextBinding("alice", sid)

    def apply(conn, owner, payload):
        return {
            "row": conn.execute(
                "insert into log values(?)", (payload["name"],)
            ).lastrowid
        }

    def args(name, value=1):
        raw = json.dumps(
            {
                "jsonrpc": "2.0",
                "method": "tools/call",
                "params": {"name": name, "arguments": {"value": value}},
            }
        ).encode()
        return db, key, action_headers(key, req, _mcp_body(raw)), raw

    opts = {"authorize": authorize, "apply": apply}
    for _ in range(2):
        assert sync_mcp(*args("context"), tool="context", **opts) == {"row": 1}
        assert transact_mcp(*args("order"), **opts) == {"row": 2}
        assert sync_mcp(*args("notes"), tool="notes", **opts) == {"row": 3}
    with pytest.raises(ActionConflict):
        sync_mcp(*args("context", 2), tool="context", **opts)
    with pytest.raises(ActionDenied):
        sync_mcp(*args("order"), tool="context", **opts)
    with pytest.raises(ActionConflict):
        transact_mcp(*args("cancel"), **opts)
    with sqlite3.connect(db) as conn:
        assert conn.execute("select tool from log order by rowid").fetchall() == [
            ("context",),
            ("order",),
            ("notes",),
        ]


def test_mapped_client_pin(tmp_path, monkeypatch):
    import subprocess

    monkeypatch.chdir(tmp_path)
    worker = project(tmp_path)
    deps = tmp_path / "deps.txt"
    deps.write_text("mcp==1.30.0\n")
    subprocess.run(
        [
            str(Path(sys.executable).parent / "livetxt"),
            "build",
            worker,
            "--name",
            "shop",
            "--target",
            "cloudflare",
            "--mcp-http",
            "shop.server",
            "--requirements",
            deps,
        ],
        check=True,
    )
    dockerfile = (
        tmp_path / ".livetxt/shop-cloudflare-sdk-release/Dockerfile"
    ).read_text()
    assert "mcp==1.30.0" in dockerfile and "mcp==2.3.0" not in dockerfile


def test_catalog_replay_roundtrip():
    from livetxt.mcp_http import pack_catalog, unpack_catalog

    text = json.dumps(
        {"tools": [{"name": f"tool_{i}", "description": "Ä" * 80} for i in range(200)]},
        ensure_ascii=False,
    )
    original = [200, text, {"content-type": "application/json"}, None]
    packed = pack_catalog(original)
    assert len(json.dumps(packed)) < len(text) // 4
    assert unpack_catalog(packed["catalog_z"]) == original


def test_catalog_dictionary_is_private_and_preserves_changes():
    import hashlib
    import zlib
    from types import SimpleNamespace

    from livetxt.mcp_http import pack_catalog, unpack_catalog

    live = [SimpleNamespace(), SimpleNamespace()]
    cold = [SimpleNamespace(), SimpleNamespace()]
    tapes = [[], []]
    for n in range(3):
        for i in range(2):
            text = "".join(
                hashlib.sha256(f"{i}-{j}".encode()).hexdigest() for j in range(220)
            )
            response = [200, text + str(n), {"date": str(n)}, None]
            blob = pack_catalog(response, live[i])["catalog_z"]
            tapes[i].append((blob, response))
            if n:
                assert len(blob) < len(tapes[i][0][0]) // 10
    for n in range(3):
        for i in (1, 0):
            blob, response = tapes[i][n]
            assert unpack_catalog(blob, cold[i]) == response
    with pytest.raises(zlib.error):
        unpack_catalog(tapes[0][1][0])


def test_discovery_replays_independently_of_setup_lookup(tmp_path, monkeypatch):
    import asyncio
    import runpy
    from types import SimpleNamespace

    monkeypatch.chdir(tmp_path)
    root = build(
        project(tmp_path), "shop", target="python", engine="sdk", mcp_http="shop.server"
    )
    mod = SimpleNamespace(**runpy.run_path(str(root / "main.py")))
    url = "https://example.invalid/mcp"

    def record(method):
        body = mod.encode({"method": method})
        key = mod.digest(
            ["POST", url, {"content-type": "application/json"}, body, False, False]
        )
        return [key, [200, method, {}, None]]

    prior = {
        "history": [],
        "active_history": [],
        "snapshot": None,
        "setup": [record("lookup")],
        "mcp_setup": [record("initialize"), record("tools/list")],
    }

    async def resume(order):
        turn = mod.Turn({"id": "2"}, SimpleNamespace(), prior, "identity", None)
        for method in order:
            client = mod.http_adapter(turn, discovery=method != "lookup").AsyncClient()
            response = await client.post(url, json={"method": method})
            assert response.text == method
        turn.verify_setup()

    for valid in (
        ["initialize", "lookup", "tools/list"],
        ["lookup", "initialize", "tools/list"],
    ):
        asyncio.run(resume(valid))
    for invalid in (
        ["initialize", "lookup"],
        ["initialize", "tools/list"],
        ["tools/list", "initialize", "lookup"],
        ["initialize", "changed"],
    ):
        with pytest.raises(mod.Failure) as exc:
            asyncio.run(resume(invalid))
        assert exc.value.status == 409
