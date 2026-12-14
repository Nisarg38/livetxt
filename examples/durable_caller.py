"""Caller-owned results for a single-host backend. No LiveTxt server storage."""

import hashlib
import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path

from livetxt.core import TurnError, run_turn


def canonical(value):
    return json.dumps(value, sort_keys=True, allow_nan=False, separators=(",", ":"))


def submit(
    root,
    principal,
    conversation,
    request_id,
    text,
    *,
    worker,
    key,
    metadata=None,
    agent_factory=None,
):
    """Use an authenticated tenant/user ID and private storage per deployment."""
    if not all(
        isinstance(v, str) and v.strip() for v in (principal, conversation, request_id)
    ):
        raise ValueError("Expected principal, conversation and request ID")
    scope = hashlib.sha256(canonical([principal, conversation]).encode()).hexdigest()
    request = {"conversation": scope, "id": request_id, "input": text}
    if metadata is not None and metadata != {}:
        request["metadata"] = metadata
    payload = (
        canonical([agent_factory, request]) if agent_factory else canonical(request)
    )
    # Independent files allow other conversations to run while this writer waits.
    folder = Path(root)
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    if os.name == "posix" and folder.stat().st_mode & 0o077:
        raise PermissionError("Select a private caller directory (mode 0700)")
    path = folder / (scope + ".sqlite")
    os.close(os.open(path, os.O_CREAT | os.O_RDWR, 0o600))
    with closing(sqlite3.connect(path, timeout=120)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("""CREATE TABLE IF NOT EXISTS turns (
            sequence INTEGER PRIMARY KEY, id TEXT UNIQUE NOT NULL, request TEXT NOT NULL, response TEXT NOT NULL)""")
        prior = db.execute(
            "SELECT request, response FROM turns WHERE id=?", (request_id,)
        ).fetchone()
        if prior:
            if prior[0] != payload:
                raise TurnError(409, "Request ID reused with different input")
            return json.loads(prior[1])
        last = db.execute(
            "SELECT response FROM turns ORDER BY sequence DESC LIMIT 1"
        ).fetchone()
        if last:
            request["state"] = json.loads(last[0])["state"]
        result = run_turn(worker, request, key=key, agent_factory=agent_factory)
        db.execute(
            "INSERT INTO turns(id, request, response) VALUES (?,?,?)",
            (request_id, payload, canonical(result)),
        )
        return result
