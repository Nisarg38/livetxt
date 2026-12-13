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

## Bind text turns to an authenticated customer

Use this option when a caller owns the customer relationship and can authorize each inbound message. It works on the portable and SDK engines. Existing agents can keep their tool signatures. The caller supplies an opaque text session identifier, and the action handler resolves it to an active principal. LiveTxt never translates it into a call SID.

1. Generate an independent secret of at least 32 random bytes, encoded as hex. Configure it as `LIVETXT_SESSION_KEY` on the caller and runtime. Keep the existing bearer token, state key and action key separate. Enabling this key requires a signed header on every turn, including retries and streaming.
2. Authenticate the inbound channel. Load the authorized tenant and customer from trusted records. Generate `secrets.token_hex(16)` once per conversation and persist it with the routing scope, principal, permissions and expiry. Do not reuse an identifier after a tenant, account or permission change. Use separate secrets per trust boundary.
3. Hold the conversation lock, load the latest signed state and sign the final JSON request. Send it over HTTPS with the usual bearer credential.

```python
from livetxt.action_protocol import session_headers

path = "/v1/sms"
body = {
    "conversation": conversation_id, "MessageSid": inbound_id,
    "From": verified_sender, "To": verified_recipient, "Body": message,
    "state": latest_state,
}
headers = session_headers(session_key, path, session_id, body)
headers["Authorization"] = f"Bearer {token}"
response = httpx.post(base_url + path, json=body, headers=headers)
```

The signature covers the route, identifier, expiry and canonical JSON request, including previous state. Default lifetime is 60 seconds, maximum 300 seconds. Verification allows five seconds of future clock skew and rejects expired headers immediately. Re-sign retries with the same inbound ID and body. The header is short-lived and replayable until expiry. The caller must reject stale state, serialize competing turns, deduplicate deliveries and commit results atomically. The runtime binds the session without adding fields to the LiveKit job. The identifier may appear in readable state. It is neither a secret nor proof of consent.

4. When using signed actions, replace the plain authorization callback in the booking example with a lookup that runs inside the receipt transaction. This example assumes a unique active grant per scope, tenant-specific service and Unix expiry timestamps.

```python
from livetxt.receipts import TextBinding

def authorize(db, scope):
    row = db.execute(
        "SELECT principal, session_id FROM grants "
        "WHERE scope=? AND tenant=? AND active=1 AND expires_at > unixepoch()",
        (scope, trusted_tenant),
    ).fetchone()
    return TextBinding(*row) if row else None
```

The runtime signs the session identifier into the action request. The service verifies the signature and current binding before applying a write or returning an existing receipt. Revocation at the service takes effect even while an inbound signature remains valid. Also enforce permissions and tenant membership in the business callback. A bound request with a plain principal callback, or an unbound request with a bound callback, is denied.

For multiple active sessions on one scope, use `transact(..., authorize_session=lookup, apply=mutate)` with the three-argument lookup below. Choose one authorization callback per handler.

## Signed MCP mutations

An existing agent using LiveKit's Streamable HTTP MCP client can keep its source unchanged. The service must participate. Ordinary MCP servers can ignore idempotency headers and repeat a write.

1. Enable signed text turns as above. Set `LIVETXT_MCP_RECEIPT_URL` to the exact effective MCP URL, including path and query. Use HTTPS or an explicit loopback IP for tests. Use a distinct URL from `LIVETXT_ACTION_URL`. Configure the same dedicated `LIVETXT_ACTION_KEY` on the runtime and trusted service. Keep ordinary MCP authentication in place.
2. Both engines sign the raw JSON-RPC bytes of each `tools/call` at that URL. Initialization and discovery remain ordinary MCP requests. Route public reads separately. Check permissions for private reads. Never let a missing signature fall through to a mutation.
3. Pass raw ASGI header pairs or a multi-value header object to preserve duplicate detection. A plain dictionary loses same-name duplicates. For each mutating tool, call the helper before any business effect.

```python
from livetxt.receipts import TextBinding, transact_mcp

def lookup(db, scope, session_id):
    grant = db.execute(
        "SELECT principal, session_id FROM grants WHERE tenant=? AND scope=? "
        "AND session_id=? AND active=1 AND expires_at > unixepoch()",
        (trusted_tenant, scope, session_id),
    ).fetchone()
    return TextBinding(*grant) if grant else None

result = transact_mcp(
    database_path, action_key, headers, raw_body, authorize=lookup, apply=mutate
)
```

The service supplies `mutate(db, principal, payload)`. Validate `payload["name"]`, permissions and `payload["arguments"]`, write through that connection without committing, and return the MCP result object including any required structured content. Attach the current JSON-RPC ID to the response outside this transaction. Map `ActionDenied` to HTTP 403 and `ActionConflict` to HTTP 409. Never place either inside a successful tool response.

Keep the compact JSON tool result within 96,000 bytes and the full JSON-RPC response within 100,000 bytes. This reserves space for the response envelope. A client timeout or result-validation failure in the mapped MCP client aborts the turn, even if application code catches the error. Recover with the original input ID.

The receipt covers one logical mutation per scope and inbound ID in a shared store. A public lookup can precede a retry. The same tool and arguments recover the saved result even if transport IDs or progress tokens change. A changed mutation conflicts. The service checks the active grant even for a saved result. After a lost response, retry with the original ID and input. Rotate the action key on both ends together. The runtime replays saved results without signing old calls again. Retain the original state key and receipt database across rotation. This guarantee ends at the database transaction. Separate stores, arbitrary external writes, stdio and unconfigured servers need their own recovery policy.

Run `python -m pytest -q tests/test_text_session.py tests/test_mcp_receipts.py` for local Worker and SDK coverage.

## Route one raw MCP child tool to a local service

For development, an application owner can replace one discovered tool on a local Python stdio server with a caller-owned HTTP transaction. Use this when the original write implementation depends on voice-only credentials. The new handler must implement the text business rules, permission checks and actual database mutation. This changes who performs the operation. Successful tests establish parity only against an SDK reference using the same handler.

```sh
livetxt dev worker.py --target python --engine sdk --simulate \
  --stdio-flag shop.server:SHOP_LOOKUPS_ONLY \
  --stdio-unset shop.server:SHOP_ACTION_CONFIG \
  --stdio-action shop.server:reserve
```

Use signed text turns and set `LIVETXT_ACTION_URL` to an HTTP or HTTPS endpoint on 127.0.0.1 or ::1. Configure a separate `LIVETXT_ACTION_KEY` as in the HTTP example. Store all secrets outside the project. Use synthetic test data. This mode requires the standard Python MCP client and a literal local module declaration. The child supplies its own catalog. The application must call `list_tools()` before the selected call. Other tools still run in the child. The runtime checks the selected input against the advertised schema, then posts a JSON object containing `module`, `name` and `arguments`. The caller owns authorization. Tool metadata is excluded and progress callbacks, timeouts passed to the call and interactive extensions are unsupported.

Use `transact(..., authorize_session=lookup, apply=mutate)` on the service. Check the exact module and tool, resolve the trusted tenant and customer from the binding, and validate the business request. Return a JSON MCP `CallToolResult` with `content` and any required `structuredContent`. A malformed acknowledgment can follow a successful commit. Preserve the operation ID and recover the receipt. The runtime never falls back to running a rejected action in the child.

This integration does not synchronize the child's internal memory with external mutations. Use it only for operations whose subsequent behavior can be reconstructed from the returned result or the caller's state. The local service must enforce one transaction per inbound ID. An ordinary SDK child can have additional side effects outside this boundary. Raw subprocess release builds remain blocked.

## Recognize one business operation across messages

The default receipt protects a single inbound ID. Two messages such as “confirm” and “please finish checkout” have different IDs. When the application knows both refer to one checkout, pass an optional `intent_key` callback to `transact` or `transact_mcp`. The agent does not need to change.

For example, a service that keeps a trusted checkout record can use the following callback for a particular tool.

```python
def checkout_key(db, principal, payload):
    if payload.get("name") != "checkout":
        raise ActionDenied()
    args = payload["arguments"]
    row = db.execute(
        "SELECT store, id FROM checkouts WHERE owner=? AND id=?",
        (principal, args["cart_id"]),
    ).fetchone()
    if row is None:
        raise ActionDenied()
    return json.dumps(["checkout", *row], separators=(",", ":"))

result = transact_mcp(
    database, secret, headers, body,
    authorize=lookup, intent_key=checkout_key, apply=mutate,
)
```

Import `json` and the receipt functions and exceptions from the examples above. The service must validate permissions and arguments. Keep the checkout record available for retries. Use a new business key for a genuinely new purchase. A product name alone would incorrectly collapse two purchases.

The callback runs inside the transaction after authorization for a new message ID. Return a nonempty string of up to 1024 UTF-8 bytes or `None` for independent operations. Use trusted records to choose the key. LiveTxt scopes it by protocol, conversation and authorized principal. An identical action under a new ID gets the saved result. Changed action content raises `ActionConflict`. Each ID also gets its own receipt, so an altered retry cannot change operations. Authorization still runs on retries. The callback must not commit or perform external work.

Keep timestamps and tracing IDs out of action bodies. Generate them in `apply` on the first commit. Raw HTTP uses the signed body bytes. MCP compares the canonical tool name and arguments. The additional SQLite table `livetxt_intents` is created only when a business key is used. Existing receipts are not backfilled. Coordinate retention and migration with your application. Enforce any uniqueness rules across conversations in the business tables themselves.

## Keep an MCP tool's own validation in local SDK tests

Some tools validate an offer, submit a request to a service, then update local state from its receipt. To exercise the original tool in a simulation, bind the service module it imports.

```bash
livetxt dev worker.py --target python --engine sdk --simulate \
  --stdio-service shop.server:shop.store=adapter.py
```

Here `shop.server` is the child, and `shop.store` must be a reachable local Python module distinct from the server. The caller writes a trusted adapter with the same interface. For example, if the child imports `purchase` from `shop.store`, the adapter can contain

```python
async def purchase(product):
    return await submit_action({"product": product})
```

The build embeds this file (up to 16 KiB) and includes it in the revision. Keep secrets out of it. The isolated child loads the adapter only for that module and supplies `submit_action`. The parent signs a JSON object with `module`, `service`, `name` and `arguments`. The last field is the validated payload sent by the adapter. Set up the same signed text session, loopback action endpoint and transaction handler described above. The service must independently validate all four fields and return the receipt expected by the application. The parent records that response for replay.

This requires a discovered public tool, a signed turn and one active call per child. The action frame including its JSON wrapper is capped at 65536 bytes. Other HTTP requests still require explicit GET bindings. It cannot be combined with `--stdio-action`, which replaces an entire tool. This is an explicit dependency substitution in a trusted test environment. It does not verify a production service, replace application authorization, or make raw subprocesses deployable.

## Map a Python MCP client to an HTTP service

Use this when the worker imports the Python MCP client's `stdio_client` and declares a single local server with `StdioServerParameters(command=sys.executable, args=["-m", "shop.server"])`. The caller must already operate the same tools over stateless Streamable HTTP. Compare validation, error messages, tool results and state with the original server before switching.

```sh
livetxt check worker.py --mcp-http shop.server
livetxt dev worker.py --mcp-http shop.server --simulate
livetxt deploy worker.py --mcp-http shop.server --plan
livetxt deploy worker.py --mcp-http shop.server --dry-run
```

The mapping selects the SDK engine. Automatic Cloudflare deployment uses a container. Local development requires the SDK and MCP extras. The generated runtime keeps the real MCP ClientSession and replaces its stream connection. It refuses application subprocess launches, working-directory overrides, dynamic launch options, and combinations with simulation-only child bindings. The local server is never started by the mapping. Put backend credentials on the service.

By default a child with an explicit environment also fails preflight. Add `--mcp-env caller` alongside `--mcp-http MODULE` only after configuring the service independently. The agent still evaluates its environment expression. The bridge discards the resulting child environment, including any tenant settings. It never sends those variables to the service. Keep secrets out of source and tool arguments. Resolve tenant policy from the authenticated session on the server and verify the same tool behavior before switching. With this option the service must verify discovery before selecting a tenant catalog. Use `livetxt.receipts.discover_mcp(db, secret, headers, body, endpoint=url, authorize=authorize, read=read)` for initialize, initialized notifications, ping and listing tools. Pass the configured endpoint verbatim and the original header pairs and body. The helper verifies a separate endpoint-bound signature, checks the current session grant and passes the verified JSON-RPC packet to `read(conn, principal, packet)` on a read-only SQLite connection. It creates no receipt. The service must keep discovery free of side effects. Ordinary HTTP store lookups remain subject to the application's own authentication.

For a worker written against the older MCP client API, put `mcp==1.30.0` on its own line in the supplied container requirements. The default mapped client is 2.3.0. Choose the version your application expects, including its result field names.

- Set `LIVETXT_MCP_RECEIPT_URL` to the exact endpoint over HTTPS or IP loopback HTTP. Use a separate endpoint from `LIVETXT_ACTION_URL`. Leave `LIVETXT_MCP_URL` unset. Redirects and server-assigned MCP session IDs are rejected.
- Configure distinct state, bearer, action and session secrets. Follow [signed text turns](#bind-text-turns-to-an-authenticated-customer), including in simulation. The mapping makes real requests even with scripted model frames. Use isolated test services.
- During startup, signed discovery and application HTTP calls can complete in either order. LiveTxt replays each sequence independently. A missing or changed request within either sequence rejects the turn with HTTP 409. Keep discovery independent of application setup writes. Large catalogs are compressed against the first compressed catalog in the same signed conversation. This preserves the response order and content of each live check. Compression does not encrypt state or increase the state limit.
- Without `--mcp-env caller`, initialization, ping and tool discovery are unsigned. Keep that catalog public and free of private data. Every tool call requires a signed turn after session startup. Validate private reads on the server. Use [transactional MCP receipts](#signed-mcp-mutations) for writes. Only one distinct write may commit per input ID. For deterministic argument errors use the validation exception below. Returning an error as a normal result commits it and consumes the ID.
- The bridge checks the current catalog and input schema before dispatch. It supports a matching negotiated protocol version and rejects interactive extensions such as progress callbacks. It journals responses for cold replay. A retry after a lost acknowledgment still needs the service's atomic receipt and the same request ID.
- The service owns any state previously held by the child, such as pending offers. The mapping does not migrate that state. Use the authenticated session and principal to isolate it. Keep signed state private because it can include tool results. A successful build alone cannot establish equivalence with the original server.

### Session updates on the caller's MCP service

For a server-owned bookkeeping tool that stores one session update per input, use `sync_mcp(db, secret, headers, body, tool="set_context", authorize=authorize, apply=apply)` from `livetxt.receipts`. Select the tool name from a fixed server policy. Bind the storage key to the verified session and owner. The transaction deduplicates by session, inbound operation and tool name. Changed arguments under that key conflict. This leaves the business receipt available for one order or other mutation. Never select the receipt policy from client flags or use session receipts for business writes. Each update commits independently, so a failed turn can leave a committed update. Retry with the same input ID.

### Correcting invalid tool arguments

Inside the caller service, raise `MCPValidationError` from the `transact_mcp` apply callback for deterministic argument errors. Use a safe message the model can see.

```python
from livetxt.receipts import MCPValidationError

def apply_order(db, principal, payload):
    quantity = payload["arguments"].get("quantity")
    if type(quantity) is not int or quantity < 1:
        raise MCPValidationError({
            "isError": True,
            "content": [{"type": "text", "text": "Enter a positive quantity."}],
        })
    db.execute("INSERT INTO orders(owner, quantity) VALUES (?, ?)", (principal, quantity))
    return {"content": [{"type": "text", "text": "Order submitted."}]}
```

The helper rolls back the callback's SQLite changes and remembers the rejection separately. A corrected call may then commit once. If its acknowledgement is lost, the model can repeat the earlier rejected call and receive the same error before recovering the corrected receipt. Every request still needs an active grant. An unseen change after commit conflicts. Keep rejection records with their corresponding receipts for the entire retry window. Each input can retain eight distinct rejections of up to 16 KiB each. More distinct rejections conflict.

Use this only when the error is fixed for the same principal, input and arguments throughout the retry window. The rejection is replayed immediately, even before a correction commits. If another tool could make the same arguments valid in this turn, handle that prerequisite separately. Reserve this exception for the business callback. It does not apply to session updates, queries or setup. Its result must have exactly `isError: true` and a nonempty `content` list of plain text blocks. Keep authorization and intent lookups read-only. If invalid arguments prevent deriving an intent key, return `None` from `intent_key` and reject them in `apply`. A callback must never commit its own transaction or perform external effects. SQLite cannot undo those. For transient failures, raise the original exception to roll back and handle it as a failed request. A previously rejected call alone does not establish whether a subsequent call committed. Reconcile ambiguous outcomes against the caller's ledger before accepting new state.

### Requiring a mapped tool on a specific turn

If the caller knows an accepted order must reach the service, include `"require_mcp_tool": "order"` in the signed JSON body of `POST /v1/run`, `/v1/sms` or `/v1/whatsapp`. The name refers to the mapped MCP server tool, which may differ from the model-facing function name. The SDK checks for a completed call with a successful MCP result in the live turn. Model text, replayed calls, a successful lookup with another name and MCP error results do not satisfy it. A missing acknowledgement returns HTTP 409 without new state or messages. An identical duplicate of an accepted turn with its returned state still uses normal deduplication.

This optional check does not force the model to act, validate the order details or prove a database commit. Require it only when the caller can identify a mandatory operation before inference. A clarification or validation response without that operation will also be withheld. Verify the service receipt before retrying an ambiguous write and reuse the same input ID. The service must still authorize and deduplicate mutations. Other transports and bundles reject this option.

### Private reads in the same turn as a write

A service can verify a signed lookup without spending the turn's write receipt. Route a fixed read-only method to `query_mcp`. This example uses the active grant lookup from the mutation handler.

```python
from livetxt.receipts import query_mcp

def read_orders(db, principal, payload):
    count = db.execute(
        "SELECT COUNT(*) FROM orders WHERE owner=?", (principal,)
    ).fetchone()[0]
    return {"content": [{"type": "text", "text": str(count)}]}

result = query_mcp(
    "orders.db", action_key, scope["headers"], raw_body,
    tool="order_count", authorize=lookup, read=read_orders,
)
```

The signature covers the exact MCP call including the tool name. The server chooses the fixed name and callback. Keep read and write names disjoint. The helper checks the grant on each live request and opens the existing SQLite database read-only. The callback must have no external effects. It can run again after a crash. Historical replay returns recorded results, so the caller must also enforce current access before serving stored state or duplicate responses.

## Opening a backend record before session start

Some entrypoints create a ticket before calling `session.start()`. For this case configure a dedicated `LIVETXT_SETUP_URL` on the runtime. The URL must exactly match the application's HTTPS destination, including the path and query. Use an explicit loopback IP for local HTTP tests. Keep this URL separate from tool and MCP endpoints. Use signed text sessions and the same dedicated action secret configuration described above. The caller must allocate a fresh random session ID per conversation and retain it across retries.

The original application can make one JSON object POST to that URL during setup using asynchronous HTTPX, or Requests or aiohttp on the SDK engine. The destination service must implement the following transaction using the raw body and original header pairs.

```python
from livetxt.receipts import transact_setup

ticket = transact_setup(
    database, action_key, headers, raw_body,
    endpoint=configured_setup_url,
    authorize=resolve_active_session,
    apply=create_ticket,
)
```

Supply the configured URL from trusted service configuration. The signature covers this URL. The authorization callback receives the transaction, conversation scope and session ID. It must return an active `TextBinding` or deny access. The apply callback receives the transaction, principal and JSON object. It must commit no independent effects. Return the resulting JSON object as HTTP 200. Map denial to 403 and conflict to 409.

Initialization has its own receipt per scope and session, separate from the normal tool write for that message. If a response is lost, retry with the original signed input and prior state. The same body recovers the stored result. A changed endpoint, first message ID, body, user input or metadata conflicts. A GET or HEAD to the same collection remains an ordinary unsigned read. Require independent authorization for private reads. Keep timestamps and random IDs out of the submitted body unless they remain stable across retries. Cold turns replay the stored response without consulting the service. Enforce revocation at ingress on **every** turn. A committed initialization survives later model or tool failures. It does not make the whole turn atomic.

## Ordered callback events on the SDK engine

For deterministic agents that already POST JSON objects with `aiohttp`, set
`LIVETXT_EVENT_URL` to one HTTPS endpoint, for example
`https://events.example.org/conversations/{participant}/events`. Plain HTTP
is allowed on loopback IPs for testing. The optional literal `{participant}`
occupies one path segment and resolves to the virtual participant ID. It
identifies a text participant and grants no authority. Use a separate URL
from setup, actions and MCP. Custom headers and redirects are unsupported.

Configure signed text sessions and a dedicated action key. The receiver
must derive the expected endpoint from trusted configuration and, when
templated, the participant stored during authenticated setup. Never trust
the incoming Host or path to select that identity. Use the same authorization
callback as for setup and check the session and scope against current grants.

```python
from livetxt.receipts import transact_event

receipt = transact_event(
    database, action_key, raw_header_pairs, raw_body,
    endpoint=expected_url, authorize=authorize_session, apply=append_event,
)
```

Append using the supplied SQLite transaction and return a JSON object.
Reply with HTTP 200, that object and the exact incoming `Idempotency-Key`
header echoed back. Map ActionDenied to 403 and ActionConflict to 409.
The optional receiver argument `timestamp_field="sent_at"` permits one
top-level timezone-aware ISO timestamp to vary on a fresh attempt. The
signature still covers every byte. Changing presence or any other field
conflicts. Cold replay checks the entire payload, including timestamps,
and returns the journaled acknowledgement without a network request.

Events are serialized in POST arrival order after session start, with up
to 128 positions per signed input. Use stable ordering. The receiver
deduplicates each position independently. It cannot roll back a partial
batch, detect a shorter retry or prevent a longer retry adding events.
A missing acknowledgement gives 503 without state. Retry with the same
input ID and identical effects. A regenerated reply, tool ID or timing
measurement can produce 409. Reconcile with the receipt ledger before
continuing. For variable model output, prefer writing response events
atomically with state at the caller. Do not use this append channel for
business mutations.

## Agents with multiple HTTP actions

For a worker that already posts JSON to several URLs, configure
`LIVETXT_ACTION_URLS` instead of `LIVETXT_ACTION_URL`. This mode requires
signed text sessions. For example, a shop might use these bindings.

```json
[
  "https://shop.example.org/orders",
  "https://shop.example.org/returns",
  {"url": "https://shop.example.org/customer/resolve", "slot": "customer"}
]
```

Use one to 32 distinct exact URLs. Use HTTPS or explicit loopback HTTP
for tests. Do not include credentials, queries, fragments, templates or
percent escapes. Setup, events and MCP need separate endpoints. The
application HTTP adapters reject undeclared writes in this mode. HTTPX
works on both engines. The SDK engine also supports Requests and aiohttp.
GET handlers must be read-only. This policy applies to these adapters,
not to arbitrary networking inside installed packages.

All plain URL entries use the same `default` slot. A retry that switches
from orders to returns conflicts even if both POST bodies are identical.
Only name another slot for an independent operation that is safe to
commit separately. In this example, customer resolution can run alongside
an order in one input. A slot is a lowercase letter followed by up to 31
lowercase letters, digits, underscores or hyphens.

Each receiver must pass its **own configured endpoint and slot** to
`transact`. Derive neither from the incoming Host header, request body
nor any other client input. Use a common receipt database and verify the
session grant for each operation.

```python
receipt = transact(
    database, action_key, raw_header_pairs, raw_body,
    endpoint="https://shop.example.org/customer/resolve",
    slot="customer", authorize_session=authorize_customer, apply=resolve_customer,
)
```

The endpoint and slot are bound to the signature and stored content.
The signed idempotency header identifies the inbound input across slots.
The receiver checks the same principal, session, input and metadata in
`livetxt_route_inputs` before deriving its slot-specific receipt key.
Keep that table for the full receipt lifetime. Do not deduplicate different
slots by the header alone. Do not rename slots or move operations between databases while
retries are outstanding. Each receiver must commit its write and receipt
together. There is no transaction across slots. A later failure can leave
an earlier write committed. A retry can add a previously unused slot.
Keep the caller's input lock, reuse the input ID and reconcile an uncertain
outcome before continuing. Inspect business results independently of the
HTTP status or the model's words. Never infer a voice call or permission
to contact a customer from a channel label supplied by an agent.
