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


@pytest.mark.parametrize("release", [False, True])
def test_mapped_recovery(tmp_path, monkeypatch, release):
    monkeypatch.chdir(tmp_path)
    worker = project(tmp_path)
    db = tmp_path / "shop.db"
    sid = secrets.token_hex(16)
    secret, key = secrets.token_hex(32), secrets.token_hex(32)
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE orders(owner,item)")
        conn.execute("CREATE TABLE grants(scope,account,session)")
        conn.execute(
            "INSERT INTO grants VALUES(?,?,?)",
            (conversation_scope("http", "c", "c", ""), "alice", sid),
        )
    with shop(db, secret, intent_key=lambda *_: "sale:1", private=True) as (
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
                    host + "/v1/run",
                    json=body,
                    headers=auth | session_headers(key, "/v1/run", sid, body),
                    timeout=90,
                    trust_env=False,
                )
                assert r.status_code == status, r.text[:440]
                if status != 200:
                    assert "state" not in r.json()
                return r.json()

            forged = httpx.post(
                host + "/v1/run",
                headers=auth,
                json={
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
    assert worker.read_text() == SOURCE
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
