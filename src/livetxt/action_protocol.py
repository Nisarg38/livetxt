"""Small wire protocol shared by built agents and the caller's action handler."""

import hashlib
import hmac
import json


def _action_hash(*parts):
    return hashlib.sha256(
        json.dumps(
            parts,
            ensure_ascii=True,
            separators=(",", ":"),
            sort_keys=True,
            allow_nan=False,
        ).encode()
    ).hexdigest()


def conversation_scope(channel, conversation, sender, recipient):
    """Opaque routing reference. The caller must independently authorize this scope."""
    return _action_hash("livetxt.scope.v1", channel, conversation, sender, recipient)


def _action_signature(secret, scope, operation, request, body, session=None):
    if not isinstance(secret, str) or len(secret.encode()) < 32:
        raise ValueError("Use a dedicated action secret of at least 32 bytes")
    parts = _action_hash(
        "livetxt.action.v1", scope, operation, request, hashlib.sha256(body).hexdigest()
    )
    if session is not None:
        parts = _action_hash("livetxt.bound-action.v1", parts, session)
    return hmac.new(secret.encode(), parts.encode(), "sha256").hexdigest()


def _setup_body(endpoint, body):
    # Bind the configured URL, including its path, to the session initializer.
    return b"livetxt.setup.v1\x00" + hashlib.sha256(endpoint.encode()).digest() + body


def _route_slot(slot):
    import re

    if not isinstance(slot, str) or not re.fullmatch("[a-z][a-z0-9_-]{0,31}", slot):
        raise ValueError("Invalid action slot")
    return slot


def _route_body(endpoint, body, slot):
    if not isinstance(endpoint, str) or not endpoint:
        raise ValueError("Expected the trusted action endpoint")
    return (
        b"livetxt.route.v1\x00"
        + bytes.fromhex(_action_hash(endpoint, _route_slot(slot)))
        + body
    )


def action_headers(
    secret, request, body, *, setup_endpoint=None, endpoint=None, slot="default"
):
    scope = conversation_scope(
        request["channel"], request["conversation"], request["from"], request["to"]
    )
    # One logical write per inbound ID. A new payload must conflict, never
    # silently acquire a new operation ID after an ambiguous commit.
    operation = _action_hash("livetxt.write.v1", scope, request["id"])
    fingerprint = _action_hash(request["input"], request.get("metadata", {}))
    session = request.get("_text_session")
    if endpoint is not None:
        if not session or setup_endpoint is not None:
            raise ValueError(
                "Routed writes require a signed session and a distinct operation"
            )
        body = _route_body(endpoint, body, slot)
        # All slots sign the same inbound operation. The receiver derives
        # its own slot key only after checking the common request binding.
    elif slot != "default":
        raise ValueError("Action slots require an endpoint")
    if setup_endpoint is not None:
        if not session:
            raise ValueError("Session initialization requires a bound session")
        operation = _action_hash("livetxt.initialize.v1", scope, session)
        fingerprint = _action_hash(
            "livetxt.initialize.request.v1", request["id"], fingerprint
        )
        body = _setup_body(setup_endpoint, body)
    return {
        **({"x-livetxt-session-id": session} if session is not None else {}),
        "idempotency-key": operation,
        "x-livetxt-scope": scope,
        "x-livetxt-request": fingerprint,
        "x-livetxt-signature": _action_signature(
            secret, scope, operation, fingerprint, body, session
        ),
    }


def _event_body(endpoint, body):
    return b"livetxt.event.v1\x00" + hashlib.sha256(endpoint.encode()).digest() + body


def event_headers(secret, request, body, *, endpoint, ordinal):
    """Bind an ordered event to its authenticated session and input."""
    if type(ordinal) is not int or not 0 <= ordinal < 128:
        raise ValueError("Invalid event ordinal")
    session = request.get("_text_session")
    if not session:
        raise ValueError("Events require a signed text session")
    scope = conversation_scope(
        request["channel"], request["conversation"], request["from"], request["to"]
    )
    operation = _action_hash("livetxt.event.v1", scope, session, request["id"], ordinal)
    fingerprint = _action_hash(request["input"], request.get("metadata", {}))
    return {
        "x-livetxt-session-id": session,
        "idempotency-key": operation,
        "x-livetxt-scope": scope,
        "x-livetxt-request": fingerprint,
        "x-livetxt-signature": _action_signature(
            secret, scope, operation, fingerprint, _event_body(endpoint, body), session
        ),
    }


def _session_mac(secret, path, session, expires, request):
    import re

    if not isinstance(secret, str) or len(secret.encode()) < 32:
        raise ValueError("Use a dedicated text session key of at least 32 bytes")
    if not isinstance(session, str) or not re.fullmatch("[0-9a-f]{32}", session):
        raise ValueError("Expected a random 16-byte hex session identifier")
    message = _action_hash("livetxt.text.v1", path, session, expires, request)
    return hmac.new(secret.encode(), message.encode(), "sha256").hexdigest()


def session_headers(secret, path, session, request, *, ttl=60):
    """Sign an exact JSON turn after authenticating the caller and loading its state."""
    import time

    if type(ttl) is not int or not 1 <= ttl <= 300:
        raise ValueError("Expected a lifetime of 1 to 300 seconds")
    expires = int(time.time()) + ttl
    mac = _session_mac(secret, path, session, expires, request)
    return {"X-Livetxt-Session": f"v1.{session}.{expires}.{mac}"}


def _verify_session(secret, path, header, request):
    import time

    if not isinstance(header, str) or len(header) > 128 or not header.isascii():
        raise ValueError("Invalid session")
    version, session, stamp, signature = header.split(".")
    now = int(time.time())
    if version != "v1" or not stamp.isdecimal() or not now < int(stamp) <= now + 305:
        raise ValueError("Invalid session")
    expected = _session_mac(secret, path, session, int(stamp), request)
    if not hmac.compare_digest(signature, expected):
        raise ValueError("Invalid session")
    return session


def _mcp_body(body):
    return b"livetxt.mcp.v1\x00" + body


def _discovery_body(endpoint, body):
    return (
        b"livetxt.mcp.discovery.v1\x00"
        + hashlib.sha256(endpoint.encode()).digest()
        + body
    )
