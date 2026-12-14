"""Trusted backend example for offline Relay. Store the database privately.

Authenticate the principal before each call. Only the caller writes durable
effects. The SDK child uses disposable application data throughout.
"""

import json
import sqlite3
from contextlib import closing

from livetxt.core import TurnError
from livetxt.core.api import digest, encode


def submit(path, principal, request, *, run, apply):
    """Return the backend result. Never send its private state to an end user.

    run(request) is a trusted, isolated, checkpointed Relay simulation.
    apply(db, scope, request_id, previous, current) writes only via db, and
    must validate business constraints. It must never commit or call a service.
    """
    if "state" in request or not all(
        isinstance(value, str) and value.strip()
        for value in (principal, request.get("conversation"), request.get("id"))
    ):
        raise TurnError(400, "Expected an authenticated request without state")
    scope = digest([principal, request["conversation"]])
    rid = request["id"]
    fingerprint = digest(request)
    with closing(sqlite3.connect(path, timeout=10)) as db:
        db.execute("""CREATE TABLE IF NOT EXISTS relay_results(
            scope TEXT, id TEXT, fingerprint TEXT, result BLOB, completed INTEGER,
            PRIMARY KEY (scope, id))""")

        def duplicate():
            row = db.execute(
                "SELECT fingerprint,result FROM relay_results WHERE scope=? AND id=?",
                (scope, rid),
            ).fetchone()
            if row:
                if row[0] != fingerprint:
                    raise TurnError(409, "Changed Relay input")
                return json.loads(row[1])

        def latest():
            return db.execute(
                "SELECT rowid,result FROM relay_results WHERE scope=? ORDER BY rowid DESC LIMIT 1",
                (scope,),
            ).fetchone()

        cached = duplicate()
        if cached:
            return cached
        head = latest()
        previous = json.loads(head[1])["state"] if head else None
        result = run(dict(request, conversation=scope, state=previous))
        complete = not result["pending"]
        state = result["state"]
        if complete and (not state.get("memory") or state["steps"]):
            raise TurnError(422, "Expected a completed checkpoint")
        raw = encode(result)
        with db:
            db.execute("BEGIN IMMEDIATE")
            cached = duplicate()
            if cached:
                return cached
            if head != latest():
                raise TurnError(409, "Conversation advanced during simulation")
            if complete:
                prior = db.execute(
                    "SELECT result FROM relay_results WHERE scope=? AND completed=1 ORDER BY rowid DESC LIMIT 1",
                    (scope,),
                ).fetchone()
                apply(
                    db,
                    scope,
                    rid,
                    json.loads(prior[0])["application"] if prior else None,
                    result["application"],
                )
            db.execute(
                "INSERT INTO relay_results VALUES(?,?,?,?,?)",
                (scope, rid, fingerprint, raw, complete),
            )
        return json.loads(raw)
