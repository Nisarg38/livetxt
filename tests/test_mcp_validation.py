"""Cold retry of a corrected call must replay its validation prefix."""

import json
import secrets
import sqlite3
from concurrent.futures import ThreadPoolExecutor

import pytest

from livetxt.action_protocol import _mcp_body, action_headers
from livetxt.receipts import (
    ActionConflict,
    ActionDenied,
    MCPValidationError,
    TextBinding,
    transact,
    transact_mcp,
)


@pytest.fixture
def service(tmp_path):
    db = tmp_path / "orders.sqlite"
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE orders(quantity INTEGER)")
    sid = secrets.token_hex(16)
    key = secrets.token_hex(32)
    grants = {sid: "alice"}
    attempts = []

    def authorize(conn, scope, session):
        if session in grants:
            return TextBinding(grants[session], session)
        return None

    def apply(conn, owner, call):
        quantity = call["arguments"]["quantity"]
        attempts.append(quantity)
        conn.execute("INSERT INTO orders VALUES(?)", (quantity,))
        if quantity < 1:
            raise MCPValidationError(
                {
                    "isError": True,
                    "content": [
                        {"type": "text", "text": f"Invalid quantity {quantity}"}
                    ],
                }
            )
        return {"content": [{"type": "text", "text": "submitted"}]}

    def submit(quantity, *, session=sid, text="order", message="1", http=False):
        packet = {
            "jsonrpc": "2.0",
            "id": secrets.token_hex(4),
            "method": "tools/call",
            "params": {"name": "buy", "arguments": {"quantity": quantity}},
        }
        request = {
            "id": message,
            "input": text,
            "channel": "sms",
            "from": "a",
            "to": "b",
            "conversation": "c",
            "_text_session": session,
        }
        if http:
            body = json.dumps(packet["params"]).encode()
            return transact(
                db,
                key,
                action_headers(key, request, body),
                body,
                authorize_session=authorize,
                apply=apply,
            )
        body = json.dumps(packet).encode()
        headers = action_headers(key, request, _mcp_body(body))
        return transact_mcp(
            db,
            key,
            headers,
            body,
            authorize=authorize,
            apply=apply,
            intent_key=lambda *_: "cart-1",
        )

    return db, submit, attempts, grants, sid


def test_corrected_call_retry(service):
    db, submit, attempts, grants, sid = service
    invalid = submit(0)
    assert invalid["isError"]
    with sqlite3.connect(db) as conn:
        for table in ("orders", "livetxt_receipts"):
            assert conn.execute(f"SELECT * FROM {table}").fetchall() == []
    with pytest.raises(ActionConflict):
        submit(1, text="different")
    with pytest.raises(ActionConflict):
        submit(1, http=True)
    other = secrets.token_hex(16)
    grants[other] = "alice"
    with pytest.raises(ActionConflict):
        submit(0, session=other)
    committed = submit(1)
    with ThreadPoolExecutor(max_workers=4) as pool:
        assert list(pool.map(submit, [0, 1] * 4)) == [invalid, committed] * 4
    with pytest.raises(ActionConflict):
        submit(2)
    assert submit(1, message="2") == committed
    assert attempts == [0, 1]
    grants[sid] = "bob"
    with pytest.raises(ActionConflict):
        submit(0)
    grants.clear()
    for quantity in (0, 1):
        with pytest.raises(ActionDenied):
            submit(quantity)
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT * FROM orders").fetchall() == [(1,)]


def test_rejection_limit_still_permits_correction(service):
    db, submit, *_ = service
    for i in range(8):
        assert submit(-i)["isError"]
    with pytest.raises(ActionConflict):
        submit(-8)
    assert submit(-7)["isError"]
    assert submit(1)["content"][0]["text"] == "submitted"
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT * FROM orders").fetchall() == [(1,)]


@pytest.mark.parametrize(
    "bad",
    [
        None,
        {},
        {"isError": 1},
        {"isError": True},
        {"isError": True, "content": [None]},
        {"isError": True, "content": [{"type": "text", "text": ""}]},
        {"isError": True, "content": [{"type": "text", "text": "x" * 16384}]},
    ],
)
def test_only_bounded_errors(bad):
    with pytest.raises(ValueError):
        raise MCPValidationError(bad)
