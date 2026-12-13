"""The unchanged tool validates the order and applies the committed receipt."""

import json
import secrets
import sqlite3
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import httpx
import pytest
from test_local_stdio import WORKER

from livetxt.action_protocol import session_headers
from livetxt.cli import build
from livetxt.receipts import ActionConflict, ActionDenied, TextBinding, transact
from livetxt.testing import serve

SERVER = """
from mcp.server.mcpserver import MCPServer
from .store import purchase
server=MCPServer("shop")

@server.tool()
async def lookup(item: str) -> str:
    if item not in ("coffee","tea","large"):
        return "unavailable"
    try:
        result=await purchase(item.upper())
        assert list(result)==["status","number"]
        return "order-"+str(result["number"])
    except Exception:
        return "caught"

if __name__=="__main__":
    server.run(transport="stdio")
"""
ADAPTER = """
import os
async def purchase(item):
    assert not any(os.getenv(k) for k in ("LIVETXT_ACTION_KEY","LIVETXT_ACTION_URL","LIVETXT_SESSION_KEY"))
    if item=="LARGE":
        return await submit_action({"too_big":"x"*65536})
    if item=="TEA":
        return await submit_action({"product":item,"data":"x"*10000})
    return await submit_action({"product":item})
"""
BINDING = "shop.server:shop.store=adapter.py"


def project(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "shop").mkdir()
    Path("shop/__init__.py").touch()
    Path("shop/server.py").write_text(SERVER)
    Path("shop/store.py").write_text(
        "raise RuntimeError('original service unavailable')"
    )
    Path("adapter.py").write_text(ADAPTER)
    worker = tmp_path / "worker.py"
    worker.write_text(
        WORKER.replace(
            "await client.initialize()",
            "await client.initialize()\n            await client.list_tools()",
        )
    )
    return worker


def test_invalid_service_binding(tmp_path, monkeypatch):
    worker = project(tmp_path, monkeypatch)
    with pytest.raises(ValueError, match="Local MCP flags"):
        build(worker, "shop", False, False, "python", "sdk", stdio_service=BINDING)
    for bad in (
        "shop.server:shop.server=adapter.py",
        "shop.server:os=adapter.py",
        "shop.server:shop.store=missing.py",
        "other:shop.store=adapter.py",
    ):
        with pytest.raises(ValueError, match="stdio-service"):
            build(worker, "shop", True, True, "python", "sdk", stdio_service=bad)
    with pytest.raises(ValueError, match="Choose one"):
        build(
            worker,
            "shop",
            True,
            True,
            "python",
            "sdk",
            stdio_service=BINDING,
            stdio_action="shop.server:lookup",
        )


def test_service_replays_receipt(tmp_path, monkeypatch):
    worker = project(tmp_path, monkeypatch)
    original = Path("shop/store.py").read_bytes()
    key, secret, sid = (
        secrets.token_hex(32),
        secrets.token_hex(32),
        secrets.token_hex(16),
    )
    db = tmp_path / "orders.db"
    with sqlite3.connect(db) as con:
        con.execute("create table orders(owner,product)")
    attempts = []
    grants = {sid: "alice"}

    def authorize(conn, ref, session):
        return TextBinding(grants[session], session) if session in grants else None

    def apply(conn, owner, body):
        assert body["module"] == "shop.server" and body["name"] == "lookup"
        assert body["service"] == "shop.store"
        row = conn.execute(
            "insert into orders values(?,?)", (owner, body["arguments"]["product"])
        )
        return {"status": "accepted", "number": row.lastrowid}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            attempts.append(self.headers["idempotency-key"])
            try:
                result = transact(
                    db,
                    secret,
                    self.headers,
                    self.rfile.read(int(self.headers["Content-Length"])),
                    authorize_session=authorize,
                    apply=apply,
                )
            except ActionConflict:
                return self.send_error(409)
            except ActionDenied:
                return self.send_error(403)
            if len(attempts) == 1:
                self.close_connection = True
                return
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps(result).encode())

    with HTTPServer(("127.0.0.1", 0), Handler) as backend:
        monkeypatch.setenv("LIVETXT_SESSION_KEY", key)
        monkeypatch.setenv("LIVETXT_ACTION_KEY", secret)
        monkeypatch.setenv(
            "LIVETXT_ACTION_URL", f"http://127.0.0.1:{backend.server_port}/order"
        )
        thread = threading.Thread(target=backend.serve_forever, daemon=True)
        thread.start()
        try:
            with serve(
                [
                    Path(sys.executable).parent / "livetxt",
                    "dev",
                    worker,
                    "--target",
                    "python",
                    "--engine",
                    "sdk",
                    "--simulate",
                    "--stdio-service",
                    BINDING,
                ],
                tmp_path,
            ) as host:

                def send(item, status=200, idx="1", state=None):
                    body = {
                        "conversation": "orders",
                        "id": idx,
                        "input": "purchase",
                        "state": state,
                        "model_frames": [
                            {"name": "lookup", "args": {"item": item}},
                            "done",
                        ],
                    }
                    route = "/v1/run"
                    response = httpx.post(
                        host + route,
                        json=body,
                        headers=session_headers(key, route, sid, body),
                        trust_env=False,
                        timeout=90,
                    )
                    assert response.status_code == status, response.text[:500]
                    data = response.json()
                    if status != 200:
                        assert "state" not in data
                    return data

                def output(data):
                    return next(
                        e["output"] for e in data["events"] if e["type"] == "tool"
                    )

                assert output(send("unknown")) == "unavailable"
                send("large", 413)
                assert not attempts
                send("coffee", 503)
                send("tea", 409)
                order = send("coffee")
                assert output(order) == "order-1"
                assert send("coffee", state=order["state"])["duplicate"]
                assert len(attempts) == 3 and len(set(attempts)) == 1
                assert output(send("tea", 200, "2", order["state"])) == "order-2"
                assert len(attempts) == 4
                grants.clear()
                send("tea", 403, "3", order["state"])
                assert len(attempts) == 5
        finally:
            backend.shutdown()
            thread.join()
    assert Path("shop/store.py").read_bytes() == original
    with sqlite3.connect(db) as con:
        assert con.execute("select * from orders order by rowid").fetchall() == [
            ("alice", "COFFEE"),
            ("alice", "TEA"),
        ]


def test_unsigned_service_call_cannot_be_swallowed(tmp_path, monkeypatch):
    worker = project(tmp_path, monkeypatch)
    monkeypatch.delenv("LIVETXT_SESSION_KEY", raising=False)
    monkeypatch.setenv("LIVETXT_ACTION_KEY", secrets.token_hex(32))
    monkeypatch.setenv("LIVETXT_ACTION_URL", "http://127.0.0.1:1/order")
    with serve(
        [
            Path(sys.executable).parent / "livetxt",
            "dev",
            worker,
            "--target",
            "python",
            "--engine",
            "sdk",
            "--simulate",
            "--stdio-service",
            BINDING,
        ],
        tmp_path,
    ) as host:
        body = {
            "conversation": "orders",
            "id": "untrusted",
            "input": "purchase",
            "_text_session": secrets.token_hex(16),
            "model_frames": [{"name": "lookup", "args": {"item": "coffee"}}, "done"],
        }
        response = httpx.post(host + "/v1/run", json=body, trust_env=False, timeout=90)
        assert response.status_code == 403, response.text[:300]
        assert "state" not in response.json()
        assert "signed text turn" in response.json()["error"]
