"""Caller-owned SQLite receipts. No database runs inside the worker."""

import hashlib
import hmac
import json
import re
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

from .action_protocol import (
    _action_hash,
    _action_signature,
    _discovery_body,
    _event_body,
    _mcp_body,
    _route_body,
    _setup_body,
    conversation_scope,
)

__all__ = [
    "ActionConflict",
    "ActionDenied",
    "MCPValidationError",
    "TextBinding",
    "conversation_scope",
    "discover_mcp",
    "query_mcp",
    "sync_mcp",
    "transact",
    "transact_event",
    "transact_mcp",
    "transact_setup",
]


@dataclass(frozen=True)
class TextBinding:
    principal: str
    session_id: str


class ActionConflict(Exception):
    """This operation has already committed different input."""


class ActionDenied(Exception):
    """Authentication or caller authorization failed."""


class MCPValidationError(Exception):
    """Reject this argument set without consuming the turn's business receipt.

    Raise only in transact_mcp's apply callback for deterministic validation
    errors. Supply the complete, caller-safe MCP error result.
    """

    def __init__(self, result):
        if not isinstance(result, dict) or result.get("isError") is not True:
            raise ValueError("Expected an MCP isError result")
        content = result.get("content")
        if (
            not isinstance(content, list)
            or not content
            or any(
                not isinstance(part, dict)
                or part.get("type") != "text"
                or not isinstance(part.get("text"), str)
                or not part["text"].strip()
                or set(part) - {"type", "text"}
                for part in content
            )
        ):
            raise ValueError("Expected nonempty MCP text error content")
        if set(result) - {"content", "isError"}:
            raise ValueError("Only text validation errors are supported")
        self.result = json.dumps(result, allow_nan=False, separators=(",", ":"))
        if len(self.result.encode()) > 16384:
            raise ValueError("MCP validation result exceeds 16 KiB")
        super().__init__("MCP argument validation failed")


def transact(
    database,
    secret,
    headers,
    body,
    *,
    authorize=None,
    authorize_session=None,
    apply,
    intent_key=None,
    endpoint=None,
    slot="default",
):
    """Verify a POST, resolve its principal, then commit a JSON result once.

    authorize(connection, scope) returns a TextBinding for a signed text session,
    a stable opaque principal string for unbound requests, or None to deny.
    Alternatively authorize_session(connection, scope, session_id) requires
    a bound request and must return the active TextBinding or None.
    apply(connection, principal, payload) must use only this database
    transaction, without committing it.
    Optional intent_key(db, principal, payload) returns a stable business
    key for equivalent writes across message IDs, or None for independent
    requests. The key is scoped to the protocol, conversation and principal.
    Validate permissions before returning a key. A reused key with changed
    action content raises ActionConflict.
    """
    if endpoint is None and slot != "default":
        raise ValueError("Action slots require an endpoint")
    if endpoint is not None and authorize_session is None:
        raise ValueError("Routed writes require authorize_session")
    if (authorize is None) == (authorize_session is None):
        raise ValueError("Supply exactly one authorization callback")
    return _transaction(
        database,
        secret,
        headers,
        body,
        authorize if authorize_session is None else authorize_session,
        apply,
        False,
        authorize_session is not None,
        intent_key,
        route_endpoint=endpoint,
        route_slot=slot,
    )


def transact_event(
    database, secret, headers, body, *, endpoint, authorize, apply, timestamp_field=None
):
    """Commit one authenticated event. Only an explicit delivery timestamp may vary."""
    if not isinstance(endpoint, str) or not endpoint:
        raise ValueError("Declare an event endpoint")
    return _transaction(
        database,
        secret,
        headers,
        body,
        authorize,
        apply,
        False,
        True,
        None,
        event_endpoint=endpoint,
        timestamp_field=timestamp_field,
    )


def transact_setup(database, secret, headers, body, *, endpoint, authorize, apply):
    """Authorize and commit one initializer per scope and signed text session.

    Supply the canonical configured endpoint, never a URL derived from client
    headers. The callbacks follow transact_mcp, with the original JSON payload.
    """
    if not isinstance(endpoint, str) or not endpoint:
        raise ValueError("Declare a setup endpoint")
    return _transaction(
        database,
        secret,
        headers,
        body,
        authorize,
        apply,
        False,
        True,
        None,
        setup_endpoint=endpoint,
    )


def transact_mcp(database, secret, headers, body, *, authorize, apply, intent_key=None):
    """Commit a signed MCP tools/call at the server's business boundary.

    authorize(db, scope, session_id) returns the active TextBinding or None.
    apply(db, principal, payload) receives only name and arguments and returns
    the JSON tool result. Raise MCPValidationError for a replayable rejection.
    intent_key follows transact. Attach the current JSON-RPC ID outside the transaction.
    """
    return _transaction(
        database, secret, headers, body, authorize, apply, True, True, intent_key
    )


def sync_mcp(database, secret, headers, body, *, tool, authorize, apply):
    """Deduplicate one server-declared session update per tool and input ID.

    Use only for session-local bookkeeping. Bind tool on the server and keep
    business writes on transact_mcp. The session is supplied by authorize.
    """
    if not isinstance(tool, str) or not tool.strip():
        raise ValueError("Declare a session update tool")
    return _transaction(
        database,
        secret,
        headers,
        body,
        authorize,
        apply,
        True,
        True,
        None,
        sync_tool=tool,
    )


def query_mcp(database, secret, headers, body, *, tool, authorize, read):
    """Authorize one named, signed MCP query without consuming a write receipt.

    Bind tool to a fixed name on the server. The signed payload includes that
    name. read(db, principal, payload) must be side-effect free and may repeat.
    """
    if not isinstance(tool, str) or not tool:
        raise ValueError("Declare a read-only MCP tool")
    return _transaction(
        database,
        secret,
        headers,
        body,
        authorize,
        read,
        True,
        True,
        None,
        read_tool=tool,
    )


def discover_mcp(database, secret, headers, body, *, endpoint, authorize, read):
    """Resolve a signed discovery request using a read-only session grant.

    endpoint is the exact configured MCP URL. read(db, principal, rpc) receives
    the verified packet. Only discovery and connection control are accepted.
    """
    if not isinstance(endpoint, str) or not endpoint:
        raise ValueError("Declare an MCP endpoint")
    return _transaction(
        database,
        secret,
        headers,
        body,
        authorize,
        read,
        False,
        True,
        None,
        discovery_endpoint=endpoint,
    )


def _transaction(
    database,
    secret,
    headers,
    body,
    authorize,
    apply,
    mcp,
    require_session,
    intent_key,
    *,
    sync_tool=None,
    discovery_endpoint=None,
    read_tool=None,
    setup_endpoint=None,
    route_endpoint=None,
    route_slot="default",
    event_endpoint=None,
    timestamp_field=None,
):
    h = {}
    if hasattr(headers, "multi_items"):
        headers = headers.multi_items()
    elif hasattr(headers, "items"):
        headers = headers.items()
    for k, v in headers:
        if isinstance(k, bytes) and isinstance(v, bytes):
            k, v = k.decode("latin1"), v.decode("latin1")
        if not isinstance(k, str) or not isinstance(v, str):
            raise ActionDenied()
        if k.lower() in h and (
            k.lower().startswith("x-livetxt-") or k.lower() == "idempotency-key"
        ):
            raise ActionDenied()
        h[k.lower()] = v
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
    session = h.get("x-livetxt-session-id")
    if session is not None and (
        not isinstance(session, str) or not re.fullmatch("[0-9a-f]{32}", session)
    ):
        raise ActionDenied()
    if require_session and not session:
        raise ActionDenied()
    readonly = read_tool is not None or discovery_endpoint is not None
    signed = _mcp_body(body) if mcp else body
    if discovery_endpoint is not None:
        signed = _discovery_body(discovery_endpoint, body)
    if setup_endpoint is not None:
        signed = _setup_body(setup_endpoint, body)
    if route_endpoint is not None:
        signed = _route_body(route_endpoint, body, route_slot)
    if event_endpoint is not None:
        signed = _event_body(event_endpoint, body)
    if not hmac.compare_digest(
        signature, _action_signature(secret, scope, operation, request, signed, session)
    ):
        raise ActionDenied()
    payload = json.loads(body)
    if not isinstance(payload, dict):
        raise TypeError("Expected a JSON object")
    if discovery_endpoint is not None and (
        payload.get("jsonrpc") != "2.0"
        or payload.get("method")
        not in ("initialize", "notifications/initialized", "tools/list", "ping")
    ):
        raise ActionDenied()
    if mcp:
        params = payload.get("params")
        if (
            payload.get("jsonrpc") != "2.0"
            or payload.get("method") != "tools/call"
            or not isinstance(params, dict)
            or not isinstance(params.get("name"), str)
            or not isinstance(params.get("arguments", {}), dict)
        ):
            raise ActionDenied()
        payload = {"name": params["name"], "arguments": params.get("arguments", {})}
        if sync_tool is not None:
            if payload["name"] != sync_tool:
                raise ActionDenied()
            operation = hashlib.sha256(
                json.dumps(
                    ["livetxt.mcp.sync.v1", operation, session, sync_tool]
                ).encode()
            ).hexdigest()
        # Transport IDs and progress tokens can change on a legitimate retry.
        body = _mcp_body(
            json.dumps(
                payload, sort_keys=True, allow_nan=False, separators=(",", ":")
            ).encode()
        )
    # Setup binds the endpoint while MCP hashes its normalized invocation.
    content = hashlib.sha256(
        signed if setup_endpoint is not None or route_endpoint is not None else body
    ).hexdigest()
    if event_endpoint is not None:
        normalized = dict(payload)
        if timestamp_field is not None and timestamp_field in normalized:
            from datetime import datetime

            stamp = normalized[timestamp_field]
            try:
                if (
                    not isinstance(stamp, str)
                    or datetime.fromisoformat(stamp).tzinfo is None
                ):
                    raise ActionDenied()
            except ValueError:
                raise ActionDenied() from None
            normalized[timestamp_field] = None
        content = hashlib.sha256(
            _event_body(
                event_endpoint,
                json.dumps(
                    normalized, sort_keys=True, allow_nan=False, separators=(",", ":")
                ).encode(),
            )
        ).hexdigest()
    if readonly:
        if read_tool is not None and payload["name"] != read_tool:
            raise ActionDenied()
        database = Path(database).resolve().as_uri() + "?mode=ro"
    with (
        closing(sqlite3.connect(database, timeout=10, uri=readonly)) as db,
        db,
    ):
        if readonly:
            db.execute("PRAGMA query_only=ON")
            db.execute("BEGIN")
        else:
            db.execute("BEGIN IMMEDIATE")
        principal = (
            authorize(db, scope, session) if require_session else authorize(db, scope)
        )
        if isinstance(principal, TextBinding):
            if (
                not session
                or not isinstance(principal.session_id, str)
                or not principal.session_id.isascii()
                or not hmac.compare_digest(principal.session_id, session)
            ):
                raise ActionDenied()
            principal = principal.principal
            # Keep the operation stable across rebinding but conflict on an
            # existing receipt, even if the new session has the same principal.
            request = hashlib.sha256((session + request).encode()).hexdigest()
        elif session is not None:
            raise ActionDenied()
        if not isinstance(principal, str) or not principal:
            raise ActionDenied()
        if readonly:
            return apply(db, principal, payload)
        db.execute("""CREATE TABLE IF NOT EXISTS livetxt_receipts(
            operation TEXT PRIMARY KEY, principal TEXT NOT NULL,
            request TEXT NOT NULL, content TEXT NOT NULL, result TEXT NOT NULL)""")
        business_call = mcp and sync_tool is None
        business_write = business_call or (
            not mcp and setup_endpoint is None and event_endpoint is None
        )
        if business_write:
            db.execute("""CREATE TABLE IF NOT EXISTS livetxt_rejections(
                operation TEXT NOT NULL, principal TEXT NOT NULL, request TEXT NOT NULL,
                content TEXT NOT NULL, result TEXT NOT NULL,
                PRIMARY KEY(operation, content))""")
            # A lost response can leave only one slot committed. A later
            # slot must still refer to the same input and session.
            db.execute("""CREATE TABLE IF NOT EXISTS livetxt_route_inputs(
                operation TEXT PRIMARY KEY, principal TEXT NOT NULL,
                request TEXT NOT NULL)""")
            db.execute(
                "INSERT OR IGNORE INTO livetxt_route_inputs VALUES(?,?,?)",
                (operation, principal, request),
            )
            binding = db.execute(
                "SELECT principal,request FROM livetxt_route_inputs WHERE operation=?",
                (operation,),
            ).fetchone()
            if binding != (principal, request):
                raise ActionConflict()
            if route_slot != "default":
                # A database upgraded from before named slots may already
                # contain an MCP receipt or a recoverable validation error.
                owners = db.execute(
                    "SELECT principal,request FROM livetxt_receipts WHERE operation=? "
                    "UNION SELECT principal,request FROM livetxt_rejections WHERE operation=?",
                    (operation, operation),
                )
                if any(owner != binding for owner in owners):
                    raise ActionConflict()
                operation = _action_hash("livetxt.write.slot.v1", operation, route_slot)
        row = db.execute(
            "SELECT principal,request,content,result FROM livetxt_receipts WHERE operation=?",
            (operation,),
        ).fetchone()
        if row:
            if row[:2] != (principal, request):
                raise ActionConflict()
            if row[2] == content:
                return json.loads(row[3])
        # HTTP default actions and MCP mutations share a receipt slot.
        if business_write:
            rejected = db.execute(
                "SELECT principal,request,content FROM livetxt_rejections WHERE operation=?",
                (operation,),
            ).fetchall()
            if any(
                not business_call or (owner, fingerprint) != (principal, request)
                for owner, fingerprint, _ in rejected
            ):
                raise ActionConflict()
            # Cold recovery can revisit a validation error before replaying the
            # corrected call, even after its business receipt has committed.
            if any(item[2] == content for item in rejected):
                error = db.execute(
                    "SELECT result FROM livetxt_rejections WHERE operation=? AND content=?",
                    (operation, content),
                ).fetchone()
                return json.loads(error[0])
        if row:
            raise ActionConflict()
        # Reserve an independent per-message receipt even on a business
        # duplicate. A later changed retry cannot bypass the inbound ID fence.
        if business_call:
            db.execute("SAVEPOINT livetxt_apply")
        intent = intent_key(db, principal, payload) if intent_key else None
        prior = None
        if intent is not None:
            if (
                not isinstance(intent, str)
                or not intent.strip()
                or len(intent.encode()) > 1024
            ):
                raise ValueError(
                    "Expected a nonempty business key of at most 1024 bytes"
                )
            key = hashlib.sha256(
                json.dumps([mcp, scope, principal, intent]).encode()
            ).hexdigest()
            db.execute("""CREATE TABLE IF NOT EXISTS livetxt_intents(
                key TEXT PRIMARY KEY, content TEXT NOT NULL, result TEXT NOT NULL)""")
            prior = db.execute(
                "SELECT content,result FROM livetxt_intents WHERE key=?", (key,)
            ).fetchone()
        if prior is not None:
            if prior[0] != content:
                raise ActionConflict()
            result = prior[1]
        else:
            try:
                value = apply(db, principal, payload)
            except MCPValidationError as exc:
                if not business_call:
                    raise
                db.execute("ROLLBACK TO livetxt_apply")
                db.execute("RELEASE livetxt_apply")
                if len(rejected) >= 8:
                    raise ActionConflict()
                db.execute(
                    "INSERT INTO livetxt_rejections VALUES(?,?,?,?,?)",
                    (operation, principal, request, content, exc.result),
                )
                return json.loads(exc.result)
            result = json.dumps(value, allow_nan=False, separators=(",", ":"))
            # Leave room for the JSON-RPC envelope, including its current
            # transport ID. Servers should use compact JSON serialization.
            if len(result.encode()) > (96000 if mcp else 100000) or not isinstance(
                json.loads(result), dict
            ):
                raise ValueError(
                    "Action result must be a JSON object within the HTTP replay limit"
                )
            if intent is not None:
                db.execute(
                    "INSERT INTO livetxt_intents VALUES(?,?,?)", (key, content, result)
                )
        if business_call:
            db.execute("RELEASE livetxt_apply")
        db.execute(
            "INSERT INTO livetxt_receipts VALUES(?,?,?,?,?)",
            (operation, principal, request, content, result),
        )
        return json.loads(result)
