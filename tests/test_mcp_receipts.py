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
from livetxt.receipts import (
    ActionConflict,
    ActionDenied,
    MCPValidationError,
    TextBinding,
    discover_mcp,
    query_mcp,
    transact_mcp,
)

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
def shop(
    db,
    secret,
    *,
    disconnect=True,
    redirect=None,
    intent_key=None,
    private=False,
    discovery=False,
    canary=None,
):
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
        if params["arguments"]["item"] == "unavailable":
            raise MCPValidationError(
                {
                    "isError": True,
                    "content": [
                        {"type": "text", "text": "Item unavailable."},
                        {"type": "text", "text": "Select another item."},
                    ],
                }
            )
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
        if canary:
            assert canary.encode() not in body + repr(scope["headers"]).encode()
        msg = json.loads(body)
        if scope["path"] == "/redirected":
            reads.append("redirected")
        if msg["method"] == redirect and scope["path"] == "/mcp":
            reads.append(redirect)
            await send(
                {
                    "type": "http.response.start",
                    "status": 307,
                    "headers": [(b"location", b"/redirected")],
                }
            )
            return await send({"type": "http.response.body", "body": b""})
        headers = httpx.Headers(scope["headers"])
        if (
            private
            and msg["method"] == "tools/call"
            and msg["params"]["name"] == "lookup"
        ):

            def read(conn, owner, payload):
                reads.append((owner, payload["arguments"]["query"]))
                return {
                    "content": [{"type": "text", "text": owner}],
                    "structuredContent": {"result": owner},
                }

            try:
                result = query_mcp(
                    db,
                    secret,
                    scope["headers"],
                    body,
                    tool="lookup",
                    authorize=authorize,
                    read=read,
                )
                data = json.dumps(
                    {"jsonrpc": "2.0", "id": msg["id"], "result": result}
                ).encode()
                status = 200
            except ActionDenied:
                status, data = 403, b""
            await send(
                {
                    "type": "http.response.start",
                    "status": status,
                    "headers": [(b"content-type", b"application/json")],
                }
            )
            return await send({"type": "http.response.body", "body": data})
        if msg["method"] != "tools/call" or msg["params"]["name"] == "lookup":
            if msg["method"] != "tools/call":
                if discovery:
                    try:
                        discover_mcp(
                            db,
                            secret,
                            scope["headers"],
                            body,
                            endpoint=f"http://127.0.0.1:{s.getsockname()[1]}/mcp",
                            authorize=authorize,
                            read=lambda conn, owner, rpc: owner,
                        )
                    except ActionDenied:
                        await send(
                            {
                                "type": "http.response.start",
                                "status": 403,
                                "headers": [],
                            }
                        )
                        return await send({"type": "http.response.body", "body": b""})
                else:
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
                db,
                secret() if callable(secret) else secret,
                scope["headers"],
                body,
                authorize=authorize,
                apply=apply,
                intent_key=intent_key,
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
        if disconnect and len(writes) == 1 and status == 200:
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
        shop(db, secret, intent_key=lambda *_: "shop:checkout:cart-1") as (
            remote,
            writes,
            reads,
        ),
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
        again = dict(
            b, id="three", input="Please finish checkout", state=result["state"]
        )
        repeated = send(again, sign(again), 200)
        assert any("saved-1" in e.get("output", "") for e in repeated["events"])
        assert len(writes) == 5 and writes[-1] != writes[0]
        # A new ID cannot change the cart that has already been submitted.
        conflict = dict(again, id="four", model_frames=[order("coffee"), "done"])
        send(conflict, sign(conflict), 409)
        last = dict(b, id="five", state=repeated["state"])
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
        (
            transact_mcp,
            [(k.encode(), v.encode()) for k, v in signed.items()]
            + [(b"x-livetxt-scope", signed["x-livetxt-scope"].encode())],
            body,
        ),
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


@pytest.mark.parametrize("target", ["workers", "python"])
def test_rotation_and_unsigned_injection(tmp_path, monkeypatch, target):
    session_key, state_key = secrets.token_hex(32), secrets.token_hex(32)
    sid = secrets.token_hex(16)
    db = tmp_path / "shop.db"
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE orders(owner,item)")
        conn.execute("CREATE TABLE grants(scope,account,session)")
        conn.execute(
            "INSERT INTO grants VALUES(?,?,?)",
            (conversation_scope("http", "c", "c", ""), "account", sid),
        )
    with shop(db, lambda: secret, disconnect=False) as (remote, writes, _):
        state = None
        for i, item in enumerate(("forged", "tea", "coffee")):
            secret = secrets.token_hex(32)
            folder = tmp_path / str(i)
            folder.mkdir()
            env = {
                "APP_URL": remote,
                "LIVETXT_KEY": state_key,
                "LIVETXT_DEV_KEY": state_key,
                "LIVETXT_ACTION_KEY": secret,
                "LIVETXT_MCP_RECEIPT_URL": remote,
            }
            body = {
                "conversation": "c",
                "input": item,
                "id": str(i),
                "state": state,
                "model_frames": [{"name": "order", "args": {"item": item}}, "done"],
            }
            if i:
                env["LIVETXT_SESSION_KEY"] = session_key
                headers = session_headers(session_key, "/v1/run", sid, body)
            else:
                monkeypatch.delenv("LIVETXT_SESSION_KEY", raising=False)
                body["_text_session"] = sid
                headers = {}
            with runner(folder, monkeypatch, SOURCE, target, env) as url:
                r = httpx.post(url, json=body, headers=headers, timeout=90)
                if not i:
                    assert r.status_code == 403 and "state" not in r.json(), r.text[
                        :160
                    ]
                else:
                    assert r.status_code == 200, r.text[:160]
                    state = r.json()["state"]
                assert len(writes) == i
        with sqlite3.connect(db) as conn:
            assert conn.execute(
                "SELECT item FROM orders ORDER BY rowid"
            ).fetchall() == [("tea",), ("coffee",)]


@pytest.mark.parametrize("target", ["workers", "python"])
@pytest.mark.parametrize("stage", ["initialize", "tools/call"])
def test_receipt_redirects_refused(tmp_path, monkeypatch, target, stage):
    secret, key = secrets.token_hex(32), secrets.token_hex(32)
    with (
        shop(tmp_path / "unused", secret, redirect=stage) as (remote, writes, reads),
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
        body = {
            "conversation": "c",
            "id": "1",
            "input": "order",
            "model_frames": [{"name": "order", "args": {"item": "tea"}}, "done"],
        }
        response = httpx.post(
            url,
            json=body,
            headers=session_headers(key, "/v1/run", secrets.token_hex(16), body),
            timeout=90,
        )
        assert response.status_code in (502, 503), response.text[:160]
        assert "state" not in response.json()
        assert reads and set(reads) == {stage} and not writes


@pytest.mark.parametrize("engine", ["portable", "sdk"])
@pytest.mark.parametrize("mode", ["overlap", "insecure", "legacy"])
def test_invalid_receipt_configuration(engine, mode):
    from agent_harness import run_agent

    url = "http://localhost:1/mcp" if mode == "insecure" else "http://127.0.0.1:1/mcp"
    source = SOURCE
    if mode == "legacy":
        source = source.replace(
            'transport_type="streamable_http"',
            'transport_type=os.getenv("APP_TRANSPORT")',
        )
    [(status, result)] = run_agent(
        source,
        engine=engine,
        turns=[{"input": "hi", "model_frames": ["welcome"]}],
        env_extra={
            "APP_URL": url,
            "APP_TRANSPORT": "sse",
            "LIVETXT_MCP_RECEIPT_URL": url,
            "LIVETXT_ACTION_URL": url if mode == "overlap" else None,
        },
    )
    assert status == (409 if mode == "legacy" else 503), result
    assert "state" not in result


@pytest.mark.parametrize("target", ["workers", "python"])
def test_mcp_validation_message(tmp_path, monkeypatch, target):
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
        shop(db, secret, disconnect=False) as (
            remote,
            _writes,
            _reads,
        ),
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

        body = {
            "id": "one",
            "conversation": "c",
            "input": "order",
            "model_frames": [
                {"name": "order", "args": {"item": "unavailable"}},
                {"name": "order", "args": {"item": "tea"}},
                "done",
            ],
        }
        result = send(body, sign(body), 200)
        rejected, accepted = [e for e in result["events"] if e["type"] == "tool"]
        assert (
            rejected["is_error"]
            and rejected["output"] == "Item unavailable.\nSelect another item."
        )
        assert not accepted["is_error"] and "saved-1" in accepted["output"]
        assert result["messages"] == ["done"]
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT * FROM orders").fetchall() == [("account", "tea")]
