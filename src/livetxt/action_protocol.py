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


def _action_signature(secret, scope, operation, request, body):
    if not isinstance(secret, str) or len(secret.encode()) < 32:
        raise ValueError("Use a dedicated action secret of at least 32 bytes")
    parts = _action_hash(
        "livetxt.action.v1", scope, operation, request, hashlib.sha256(body).hexdigest()
    )
    return hmac.new(secret.encode(), parts.encode(), "sha256").hexdigest()


def action_headers(secret, request, body):
    scope = conversation_scope(
        request["channel"], request["conversation"], request["from"], request["to"]
    )
    # One logical write per inbound ID. A new payload must conflict, never
    # silently acquire a new operation ID after an ambiguous commit.
    operation = _action_hash("livetxt.write.v1", scope, request["id"])
    fingerprint = _action_hash(request["input"], request.get("metadata", {}))
    return {
        "idempotency-key": operation,
        "x-livetxt-scope": scope,
        "x-livetxt-request": fingerprint,
        "x-livetxt-signature": _action_signature(
            secret, scope, operation, fingerprint, body
        ),
    }
