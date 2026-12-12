"""Optional caller-side inbox and outbox. Never performs channel delivery."""

import json
import sqlite3
from contextlib import closing
from urllib.request import Request, urlopen


def submit(database, base_url, body, token=None):
    """One local writer at a time. Use a per-conversation lock at scale."""
    if "state" in body or "from" in body or "to" in body:
        raise ValueError("This HTTP example owns state and keys by conversation")
    conversation, request_id = body["conversation"], body["id"]
    payload = json.dumps(body, sort_keys=True)
    with closing(sqlite3.connect(database, timeout=30)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute(
            "CREATE TABLE IF NOT EXISTS conversations (id TEXT PRIMARY KEY, state TEXT)"
        )
        db.execute("""CREATE TABLE IF NOT EXISTS outbox (
            conversation TEXT, request_id TEXT, payload TEXT, messages TEXT,
            delivered INTEGER DEFAULT 0, PRIMARY KEY(conversation, request_id))""")
        old = db.execute(
            "SELECT payload FROM outbox WHERE conversation=? AND request_id=?",
            (conversation, request_id),
        ).fetchone()
        if old:
            if old[0] != payload:
                raise ValueError("Conflicting delivery")
            return []
        row = db.execute(
            "SELECT state FROM conversations WHERE id=?", (conversation,)
        ).fetchone()
        data = dict(body, state=json.loads(row[0]) if row else None)
        request = Request(
            base_url + "/v1/run",
            data=json.dumps(data).encode(),
            headers={"Content-Type": "application/json"},
        )
        if token:
            request.add_header("Authorization", "Bearer " + token)
        with urlopen(request, timeout=20) as response:
            result = json.load(response)
        db.execute(
            "INSERT OR REPLACE INTO conversations VALUES (?,?)",
            (conversation, json.dumps(result["state"])),
        )
        db.execute(
            "INSERT INTO outbox VALUES (?,?,?,?,0)",
            (conversation, request_id, payload, json.dumps(result["messages"])),
        )
        return result["messages"]
