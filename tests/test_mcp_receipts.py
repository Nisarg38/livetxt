"""Live Streamable HTTP discovery and a transactional server-side order handler."""

import json
import secrets
import socket
import sqlite3
import threading
from contextlib import contextmanager

import httpx
import pytest
import uvicorn
from mcp.server.mcpserver import MCPServer
from test_mcp_handoff import runner

from livetxt.action_protocol import conversation_scope, session_headers
from livetxt.receipts import ActionConflict, ActionDenied, TextBinding, transact_mcp

SOURCE = """
import os
from livekit.agents import Agent, AgentSession, AgentServer, cli
from livekit.agents.llm import mcp
server=AgentServer()
@server.rtc_session()
async def entry(ctx):
    remote=mcp.MCPServerHTTP(os.environ["APP_URL"],transport_type="streamable_http")
    await AgentSession(llm="openai/gpt-4o-mini",mcp_servers=[remote]).start(
        agent=Agent(instructions="Shop"),room=ctx.room)
if __name__=="__main__":
    cli.run_app(server)
"""


@contextmanager
def shop(db, secret):
    service = MCPServer("shop")
    writes = []
    reads = []

    @service.tool()
    def lookup(query: str) -> str:
        """Read public catalog."""
        reads.append(query)
        return query.upper()

    @service.tool()
    def order(item: str) -> str:
        """Record one order."""
        raise AssertionError("All writes must use the transaction handler")

    app = service.streamable_http_app(json_response=True, stateless_http=True)

    def authorize(conn, scope, sid):
        row = conn.execute(
            "SELECT account,session FROM grants WHERE scope=? AND session=?",
            (scope, sid),
        ).fetchone()
        return TextBinding(*row) if row else None

    def apply(conn, owner, params):
        assert params["name"] == "order"
        row = conn.execute(
            "INSERT INTO orders VALUES(?,?)", (owner, params["arguments"]["item"])
        )
        return {
            "content": [{"type": "text", "text": f"saved-{row.lastrowid}"}],
            "structuredContent": {"result": f"saved-{row.lastrowid}"},
        }

    async def handler(scope, receive, send):
        if scope["type"] != "http" or scope["method"] != "POST":
            return await app(scope, receive, send)
        body = b""
        while True:
            frame = await receive()
            body += frame["body"]
            if not frame.get("more_body"):
                break
        msg = json.loads(body)
        headers = {k.decode(): v.decode() for k, v in scope["headers"]}
        if msg["method"] != "tools/call" or msg["params"]["name"] == "lookup":
            if msg["method"] != "tools/call":
                assert "x-livetxt-signature" not in headers

            async def again():
                nonlocal frame
                if frame is not None:
                    frame = None
                    return {"type": "http.request", "body": body}
                return await receive()

            return await app(scope, again, send)
        writes.append(headers.get("idempotency-key"))
        status, data = 200, b""
        try:
            result = transact_mcp(
                db, secret, headers, body, authorize=authorize, apply=apply
            )
            data = json.dumps(
                {"jsonrpc": "2.0", "id": msg["id"], "result": result}
            ).encode()
        except ActionConflict:
            status = 409
        except ActionDenied:
            status = 403
        await send(
            {
                "type": "http.response.start",
                "status": status,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(data)).encode()),
                ],
            }
        )
        if len(writes) == 1 and status == 200:
            return  # disconnect after commit, before the response body
        await send({"type": "http.response.body", "body": data})

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        s.listen()
        server = uvicorn.Server(uvicorn.Config(handler, log_level="critical"))
        t = threading.Thread(target=server.run, kwargs={"sockets": [s]}, daemon=True)
        t.start()
        try:
            yield f"http://127.0.0.1:{s.getsockname()[1]}/mcp", writes, reads
        finally:
            server.should_exit = True
            t.join(10)


@pytest.mark.parametrize("target", ["workers", "python"])
def test_mcp_recovery(tmp_path, monkeypatch, target):
    key = secrets.token_hex(32)
    secret = secrets.token_hex(32)
    sid = secrets.token_hex(16)
    db = tmp_path / "shop.db"
    scope = conversation_scope("http", "c", "c", "")
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE orders(owner,item)")
        conn.execute("CREATE TABLE grants(scope,account,session)")
        conn.execute("INSERT INTO grants VALUES(?,?,?)", (scope, "account", sid))
    with (
        shop(db, secret) as (remote, writes, reads),
        runner(
            tmp_path,
            monkeypatch,
            SOURCE,
            target,
            {
                "APP_URL": remote,
                "LIVETXT_SESSION_KEY": key,
                "LIVETXT_ACTION_KEY": secret,
                "LIVETXT_MCP_RECEIPT_URL": remote,
            },
        ) as url,
    ):

        def sign(body, session=sid):
            return session_headers(key, "/v1/run", session, body)

        def send(body, headers, status):
            r = httpx.post(url, json=body, headers=headers, timeout=90)
            assert r.status_code == status, r.text[:300]
            if status != 200:
                assert "state" not in r.json() and "events" not in r.json()
            return r.json()

        opening = {
            "id": "one",
            "conversation": "c",
            "input": "hi",
            "model_frames": ["welcome"],
        }
        first = send(opening, sign(opening), 200)

        def order(item):
            return {"name": "order", "args": {"item": item}}

        lookup = {"name": "lookup", "args": {"query": "price"}}
        b = dict(
            opening,
            id="two",
            state=first["state"],
            input="order",
            model_frames=[order("tea"), "done"],
        )
        proof = sign(b)
        send(b, sign(b, secrets.token_hex(16)), 409)
        assert writes == []
        send(b, proof, 503)
        with sqlite3.connect(db) as conn:
            assert conn.execute("SELECT * FROM orders").fetchall() == [
                ("account", "tea")
            ]
        changed = dict(b, model_frames=[lookup, order("coffee"), "done"])
        send(changed, sign(changed), 409)
        assert reads == ["price"]
        retry = dict(b, model_frames=[lookup, order("tea"), "done"])
        result = send(retry, sign(retry), 200)
        assert any("saved-1" in e.get("output", "") for e in result["events"])
        send(b, proof, 200)
        assert len(writes) == 4 and len(set(writes)) == 1
        last = dict(b, id="three", state=result["state"])
        valid = sign(last)
        with sqlite3.connect(db) as conn:
            conn.execute("DELETE FROM grants")
        send(last, valid, 403)
        with sqlite3.connect(db) as conn:
            assert conn.execute("SELECT * FROM orders").fetchall() == [
                ("account", "tea")
            ]


def test_signatures_bind_transport_and_exact_wire_body(tmp_path):
    from livetxt.action_protocol import _mcp_body, action_headers
    from livetxt.receipts import transact

    secret = secrets.token_hex(32)
    sid = secrets.token_hex(16)
    req = dict(
        channel="http",
        conversation="c",
        id="1",
        input="order",
        _text_session=sid,
        **{"from": "c", "to": ""},
    )
    body = b'{"jsonrpc":"2.0","method":"tools/call","id":1,"params":{"name":"order"}}'
    signed = action_headers(secret, req, _mcp_body(body))
    plain = action_headers(secret, req, body)

    def unreachable(*args):
        pytest.fail("Invalid signature reached the business handler")

    for handler, headers, wire in [
        (transact, signed, body),
        (transact_mcp, plain, body),
        (transact_mcp, signed, body.replace(b'"id":1', b'"id":2')),
        (transact_mcp, signed | {"X-Livetxt-Scope": signed["x-livetxt-scope"]}, body),
    ]:
        with pytest.raises(ActionDenied):
            handler(
                tmp_path / "unused",
                secret,
                headers,
                wire,
                authorize=unreachable,
                apply=unreachable,
            )
