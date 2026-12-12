"""Caller-owned SQLite receipts. No database runs inside the worker."""

import hashlib
import hmac
import json
import re
import sqlite3
from contextlib import closing

from .action_protocol import _action_signature, conversation_scope

__all__ = ["ActionConflict", "ActionDenied", "conversation_scope", "transact"]


class ActionConflict(Exception):
    """This operation has already committed different input."""


class ActionDenied(Exception):
    """Authentication or caller authorization failed."""


def transact(database, secret, headers, body, *, authorize, apply):
    """Verify a POST, resolve its principal, then commit a JSON result once.

    authorize(connection, scope) must return a stable opaque principal string
    from caller-controlled state or None to deny. apply(connection, principal,
    payload) must use only this database transaction, without committing it.
    """
    h = {k.lower(): v for k, v in headers.items()}
    scope, operation, request, signature = (
        h.get(name, "")
        for name in (
            "x-livetxt-scope",
            "idempotency-key",
            "x-livetxt-request",
            "x-livetxt-signature",
        )
    )
    if any(
        not re.fullmatch("[0-9a-f]{64}", v)
        for v in (scope, operation, request, signature)
    ):
        raise ActionDenied()
    if not hmac.compare_digest(
        signature, _action_signature(secret, scope, operation, request, body)
    ):
        raise ActionDenied()
    payload = json.loads(body)
    if not isinstance(payload, dict):
        raise TypeError("Expected a JSON object")
    content = hashlib.sha256(body).hexdigest()
    with closing(sqlite3.connect(database, timeout=10)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        principal = authorize(db, scope)
        if not isinstance(principal, str) or not principal:
            raise ActionDenied()
        db.execute("""CREATE TABLE IF NOT EXISTS livetxt_receipts(
            operation TEXT PRIMARY KEY, principal TEXT NOT NULL,
            request TEXT NOT NULL, content TEXT NOT NULL, result TEXT NOT NULL)""")
        row = db.execute(
            "SELECT principal,request,content,result FROM livetxt_receipts WHERE operation=?",
            (operation,),
        ).fetchone()
        if row:
            if row[:3] != (principal, request, content):
                raise ActionConflict()
            return json.loads(row[3])
        result = json.dumps(
            apply(db, principal, payload), allow_nan=False, separators=(",", ":")
        )
        if len(result.encode()) > 100000 or not isinstance(json.loads(result), dict):
            raise ValueError(
                "Action result must be a JSON object within the HTTP replay limit"
            )
        db.execute(
            "INSERT INTO livetxt_receipts VALUES(?,?,?,?,?)",
            (operation, principal, request, content, result),
        )
        return json.loads(result)
