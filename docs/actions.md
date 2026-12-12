# Recovering a write after the response is lost

An agent can reserve a seat, lose the HTTP response and run the tool again on a fresh process. A model can even change its arguments or add a lookup on the second attempt. For a caller-owned service, LiveTxt can bind **one logical write to an inbound message**. The service commits the result and the write in one SQLite transaction. No database or live session runs in the Worker.

## Connect an existing tool

1. Choose a dedicated endpoint that the tool already calls with `httpx.AsyncClient.post(..., json={...})`. The destination service must implement the receipt protocol below. Configure `LIVETXT_ACTION_URL` on the direct Worker or Python runtime to match the complete URL exactly, including any query. Use HTTPS, or an explicit loopback IP for local tests. Disable redirects. Setup requests cannot use the endpoint.
2. Set the same dedicated, random `LIVETXT_ACTION_KEY` on that runtime and service. Use at least 32 random bytes encoded as hex. Keep it separate from the state signing key and bearer token. Use separate secrets and receipt stores per trust boundary. Keep keys outside source and signed conversation data.
3. Authenticate the inbound channel, choose the conversation ID and register its scope against the authorized account in your database. Reject untrusted sender or destination changes. The scope is a routing digest. Anyone who knows the inputs can calculate it. Only your application can decide who may act.
4. Pass a stable inbound `id` and the latest committed state to LiveTxt. Serialize turns for each conversation. Persist the next state and outgoing messages atomically. Keep receipts for the entire retry window.

No LiveTxt imports are needed in the agent. The runtime supplies its own `Idempotency-Key` at this endpoint, replacing any supplied by the tool. Other URLs keep the ordinary adapter behavior. Require valid signatures on the service even when callers omit the binding or change the URL.

## Caller implementation

For a plain HTTP conversation with default sender and recipient, register `conversation_scope("http", conversation, conversation, "")`. For SMS with an explicit conversation use `conversation_scope("sms", conversation, sender, recipient)`. Use the same normalized values as the inbound request. No call identifier is required.

This example assumes your authenticated application maintains a table of active bindings and has already created the bookings table.

```python
from livetxt.receipts import ActionConflict, ActionDenied, conversation_scope, transact

def authorize(db, scope):
    row = db.execute(
        "SELECT account FROM bindings WHERE scope=? AND active=1", (scope,)
    ).fetchone()
    return row[0] if row else None

def reserve(db, account, payload):
    quantity = payload.get("quantity")
    if type(quantity) is not int or not 1 <= quantity <= 4:
        raise ValueError("Invalid quantity")
    booking = db.execute(
        "INSERT INTO bookings(account, quantity) VALUES (?,?)", (account, quantity)
    )
    return {"booking": booking.lastrowid}

def post_booking(headers, raw_body, secret):
    try:
        result = transact("shop.db", secret, headers, raw_body,
                          authorize=authorize, apply=reserve)
    except ActionDenied:
        return 403, {}
    except ActionConflict:
        return 409, {}
    except (TypeError, ValueError):
        return 400, {}
    return 200, result
```

Pass the original request bytes and headers. Return the indicated status and JSON object, within 100,000 bytes on the wire. Limit incoming body size at the server. LiveTxt signs the scope, operation ID, input and metadata digest, and exact body digest with HMAC-SHA256. The service rechecks authorization on every attempt, including retries. A matching receipt returns the original result. A changed principal, input, metadata or body for a committed operation conflicts. The operation ID depends on the channel, conversation, sender, recipient and inbound ID. Changing any of these starts a different operation.

## Recovery and boundaries

- A lost connection can produce HTTP 503 after the write succeeded. An invalid acknowledgement can produce 502. Keep the previous state and retry the same inbound request. Never generate a fresh ID to bypass a conflict. Reconcile a 409 with the service.
- A retry can take a different model path and skip the tool. Confirm the committed result with the service before telling a customer that an operation failed or was reversed.
- The callback must validate business permissions, use the supplied connection and leave commit and rollback to `transact`. Put related edits in one command. A second distinct command in the same turn conflicts, even if the first already committed. Identical commands return the same receipt.
- The [example caller](../examples/caller.py) holds a SQLite write lock during the HTTP request. Use a separate database file for the action service if you use that caller. The business changes and their receipts must share the action database.
- Remote APIs, direct database drivers, arbitrary third-party SDKs and unconfigured URLs need their own idempotency or transactional outbox. Receipts protect only the changes in this database transaction. A new request ID or deleting a receipt can allow another write.
- Treat agents as trusted application code. The HMAC authenticates the runtime to the service. It cannot establish that a user consented to an action. Avoid storing sensitive results in the readable turn journal.

Run `python -m pytest -q tests/test_receipts.py` with the test dependencies and Wrangler installed. Both agent styles run on each engine using scripted inference and real loopback HTTP. Each case kills a writer process after commit, retries with changed arguments and an extra lookup, rejects a malformed acknowledgement, then recovers the original booking.
