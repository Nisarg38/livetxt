# Stateless execution and deployment

## Decide what to run

Start with `livetxt check worker.py`. It follows local imports without starting the agent. Review its errors, replay risks, warnings, assets, discovered tasks and tools. Then exercise the actual entrypoint with a transcript. Each tool executes application code. Run against test integrations.

| Target | Local execution | Release operation |
| --- | --- | --- |
| `workers` (default) | Python running inside workerd via Wrangler | Wrangler builds and publishes a Python Worker |
| `python` | Loopback HTTP server | Build a CPython module and ZIP for a host you operate |
| `aws` | Same CPython HTTP server for development. Tests invoke the ZIP's Lambda handler locally | AWS CLI replaces the code of a named existing Lambda |
| `aws-image` | Docker with a local Lambda Runtime API double | Publish an image to an existing private ECR repository and update an existing image function |
| `docker` | Docker on a loopback port | Build and start a local detached container |
| `cloudflare` | Local workerd edge forwarding to a loopback Docker container | Wrangler packages an edge Worker, Durable Object binding and Cloudflare Container image |

Use the portable engine for direct Workers and wherever the compatibility APIs cover the project. Choose `--engine sdk` on CPython targets when the application needs the real LiveKit task scheduler, plugins or native libraries. It requires LiveKit Agents 1.8.11. Install the sdk extra locally, or supply the SDK on the Lambda host. SDK container builds install it automatically. Portable images require explicit requirements for third-party imports. The SDK runner creates a short-lived child for a turn, then discards its memory. It holds no process for a conversation. The SDK uses more memory and CPU than the portable engine. It imports SDK dependencies including native components, without starting a LiveKit worker or joining an RTC room.

The portable runtime chooses snapshot or replay automatically. An unqualified Cloudflare deploy also selects the engine at build time. Inspect the decision with `livetxt deploy worker.py --plan`. Pin `--target workers` for direct Workers only. See [deployment](reference.md#build-and-deployment) for container costs and dependency rules.

## Run the approval workflow

Using Python 3.12 and Node 22 from the project root, install the test extra and run `npm ci` as described in [verification](verification.md). Docker targets need a running Docker daemon.

```sh
agent=examples/approval/worker.py
cases=examples/approval/turns.json
sdk=examples/approval/sdk.json
livetxt check "$agent"
livetxt test "$agent" --cases "$cases"
livetxt test "$agent" --target python --cases "$cases"
livetxt test "$agent" --target python --engine sdk --cases "$sdk"
livetxt test "$agent" --target docker --engine sdk --cases "$sdk"
livetxt test "$agent" --target cloudflare --engine sdk --cases "$sdk"
livetxt test examples/shop/worker.py --target python --engine sdk --cases examples/shop/turns.json
python tests/concurrent_tasks.py
python tests/replay.py workers
python tests/replay.py python
python tests/replay.py python sdk
livetxt deploy "$agent" --target cloudflare --engine sdk --name livetxt-approval --dry-run
livetxt deploy worker.py --target aws --engine sdk --name livetxt-demo --dry-run
```

The approval example uses only LiveKit imports and Python's standard library. Model frames supply tool choices and generated text. The order, quantity, nested confirmation and mutation run in the application. The two case files differ only in the expected state strategy.

| Request | Newly emitted message | Portable state | SDK state |
| --- | --- | --- | --- |
| Hello | Hi | Snapshot | Replay |
| Order | How many? | Replay, Quantity task | Replay |
| Three | Confirm 3? | Replay, Confirm task | Replay |
| Yes | Done | Snapshot, quantity 3, one confirmation | Replay |
| Retry with same ID | None | Unchanged | Unchanged |

The separate ledger harness instruments a temporary copy with four real HTTP writes. It starts a fresh server for every row and passes only signed state forward. The ledger received exactly one setup, reservation, question and confirmation on each tested engine. This exercises clean restarts between turns. A crash after a remote commit and before receipt of state still requires an idempotent receiver.

The concurrent SDK test runs three conversations with quantities 3, 7 and 11. It rejects one order, confirms the other two and retries all three. Injecting the second conversation's signed state into the first returns HTTP 409. This measures isolation at small concurrency. Plan native process memory for peak simultaneous turns.

## What crosses a turn

1. The caller supplies the prior signed state, current message, identity and request ID. LiveTxt validates the signature, revision, sender, recipient, channel and conversation. Duplicate IDs with identical requests return no new messages. Conflicting content fails.
2. A portable snapshot stores supported agent fields, module-qualified function or agent method bindings, history, userdata, local participant attributes and references. Two agents may use tools with the same display name. Each invocation runs fresh project modules and the entrypoint. Setup HTTP results and supported random draws are recorded together in order. A different request or draw during restoration causes a conflict.
3. A pending text AgentTask, a captured tool closure, a partial function, a helper-bound method or a value without graph encoding selects replay when known risks allow it. The state holds a base snapshot if available, normalized requests, recorded default model responses, supported HTTP responses and digests of observed operations. Python stacks never enter JSON. The runner reconstructs prior turns and suppresses replayed output. It checks the observed sequence before advancing. A mismatch returns 409. When the graph is representable again the portable engine discards the journal.
4. The SDK runner uses replay throughout. It awaits SDK run results, including suspension at a pending AgentTask. It compares semantic history inputs, emitted messages, tool outputs, active class, visible userdata and task status. It never restores internal SDK futures. Full replay costs grow with conversation length.
5. The caller atomically commits the next state and outgoing work. Use per-conversation serialization, durable inbound ID claims, version checks and a transactional outbox. Only deliver final committed messages.

Both modes accept up to 256 requests per conversation, including cancellations. The 500,000-character state cap can end the conversation sooner. End or archive before exceeding a bound. A state signature provides integrity. Encrypt stored state and keep it server-side. Journals can contain prompts, message content, setup data and full tool HTTP response bodies. Never record credentials or return state to an end user.

## Effect boundaries and failure modes

- The project loader adapts a subset of `httpx.AsyncClient` for text and JSON requests, basic headers, URL-encoded form dictionaries, query parameters and response status, text, JSON, bytes and case-insensitive header lookup. The adapter omits Set-Cookie, Authorization, Proxy-Authorization and X-API-Key from stored response headers. Other response data may still be sensitive. The portable engine records setup requests made directly after `session.start()` as well as before it. A numeric timeout or the read limit of an `httpx.Timeout` sets the whole request deadline. Separate connect, pool and write limits are unsupported. The CPython transport limits upstream responses to 100,000 bytes, including portable model responses. Non-read requests receive an Idempotency-Key when absent. During replay the adapter compares request digests and returns recorded responses. A downstream service must enforce keys across crash retries. Use an explicit business key for high-value operations.
- The static scanner rejects several known unrecorded operations in detected task projects and SDK builds, including SQLite, raw file writes and subprocess calls. The SDK child also checks selected CPython audit events during replay. A regression test uses an external package that appends to a file. Its attempted second append is rejected. These checks cannot see every native call or arbitrary external package. They do not sandbox untrusted code.
- LiveTxt journals draws from random.choice (JSON-compatible sequences), random.randint, random.randrange, random.uniform and random.random using a request-local module. Other randomness needs separate review. Custom model nodes, constructors, imports, callbacks and tool bodies can run again. Hidden state, changing external data, time, randomness, non-idempotent effects, background jobs, asynchronous cleanup and parallel task scheduling need individual verification. An observed trace match cannot guarantee equality of all hidden Python values. The portable task implementation unwinds on suspension. Avoid cleanup code with observable effects across a suspended await.
- No general TaskGroup, indefinite waits, parallel tools, arbitrary RTC behavior, or live transfer guarantee. The SDK adapter substitutes registration, context, session start and model plumbing. The portable runtime emulates a smaller API surface. Neither engine replaces a telephony system.
- The build revision covers bundled code and runtime settings. Pin external packages separately. Rotate signing keys or start new conversations for incompatible host dependency changes.

## Container and AWS operations

The replay check flags direct `http.client` imports, including `from http import client`. SDK builds and portable task builds reject this unrecorded I/O. Use the supported `httpx` adapter and service-side idempotency keys for mutations. A greeting generated after session start can invoke recorded tools without adding their effects to the list of setup operations that must recur on snapshot restore. A denied room deletion, oversized HTTP response or HTTP timeout inside an SDK tool aborts the turn even if the SDK catches the exception. A failed turn cannot undo a completed external write.

Use `--requirements path/to/requirements.txt` for extra container dependencies. Supply a self-contained, pinned public dependency list without secrets or local paths. The Docker context allowlists the generated module, Dockerfile and explicit dependency file. Cloudflare release builds use Linux x86-64 binary wheels. Local development uses the host architecture. Verify native libraries on the deployment architecture before release.

The Cloudflare release uses a two-instance pool with a two-minute idle sleep setting. The edge checks authorization before choosing one of two named Durable Objects. Each uses [Durable Object scheduling](https://developers.cloudflare.com/containers/guides/migrate-to-durable-object-scheduling-policy/) to start the named base image, probes the health endpoint and forwards a turn once. Existing instances can continue running the old image until they stop. Review rollout and secret rotation before deployment. Conversation state stays with the caller. The local Wrangler Containers bridge timed out on the ARM host before the application started. The local dev command therefore launches Docker directly and routes through a real Wrangler Worker. The local route does not exercise the production Durable Object, container scheduling, secret propagation or cloud resource limits. A separate `python tests/edge.py` test exercises authorization and forwarding on an actual local Durable Object, substituting the managed Container API with loopback HTTP to an authenticated release. The release dry run built the image and bundled the Worker. It did not execute the x86-64 image on the ARM host.

The AWS ZIP target uses `main.handler`, an HTTP API v2 event and a ZIP containing the application module. Supply dependencies through a compatible runtime or layer and allow sufficient time, memory and subprocess support. The local test imports the actual ZIP. The [image path](live.md#lambda-images) also ran the AWS Python runtime client locally. No managed Lambda service was invoked. Docker and hosted releases require independent LIVETXT_KEY and LIVETXT_TOKEN secrets. Never put signing keys or provider credentials in source. No deployment command without a dry-run flag was used for remote resources.
