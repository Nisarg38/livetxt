"""One reviewed order per request, inside the application's SQLite backend.

The caller authenticates the account and verifies the exact approved review.
Never accept an account, approval or final status supplied by the model.
"""

import sqlite3
from contextlib import closing


def lookup(db, account, request_id):
    return db.execute(
        "SELECT review, status FROM orders WHERE account=? AND request_id=?",
        (account, request_id),
    ).fetchone()


def submit(path, account, request_id, review, *, approved_review):
    """A successful insert IS the order request. No external side effects."""
    if (
        not all(isinstance(v, str) and v.strip() for v in (account, request_id, review))
        or review != approved_review
    ):
        raise ValueError("Missing account, request ID or matching approval")
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("""CREATE TABLE IF NOT EXISTS orders (
            account TEXT, request_id TEXT, review TEXT, status TEXT,
            PRIMARY KEY(account, request_id))""")
        existing = lookup(db, account, request_id)
        if existing:
            if existing[0] != review:
                raise ValueError("Request ID reused for a different order")
            return existing[1]
        # Check price and availability here, in this transaction, after deduplication.
        db.execute(
            "INSERT INTO orders VALUES (?, ?, ?, 'submitted')",
            (account, request_id, review),
        )
        return "submitted"


def customer_message(status):
    """Use for both the action and follow-up status reads."""
    return {
        "submitted": "Request received. Fulfillment is still pending.",
        "fulfilled": "Your order has been fulfilled.",
        "rejected": "Your order was declined.",
    }.get(status, "I could not verify the outcome. Please check your order status.")


def check_status(path, account, request_id):
    """Called by the authenticated client for an explicit status action."""
    from pathlib import Path

    uri = Path(path).resolve().as_uri() + "?mode=ro"
    try:
        with closing(sqlite3.connect(uri, uri=True)) as db:
            row = lookup(db, account, request_id)
    except sqlite3.Error:
        return customer_message(None)
    return customer_message(row[1] if row else None)
