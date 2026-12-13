# CLI and HTTP reference

## Check a repository and test a workflow

```sh
livetxt check examples/shop/worker.py
livetxt test examples/shop/worker.py --cases examples/shop/turns.json
livetxt test examples/shop/worker.py --cases examples/shop/turns.json --target python
```

The first command inspects imports without executing the application. It reports discovered modules, direct Agent subclasses, decorated tools, dependencies, text assets and source locations for known blockers. A clean report means no detected static blocker. The second command runs real workerd and sends a sequence of HTTP requests. The third runs the same transcript on CPython.

Copy [turns.json](../examples/shop/turns.json) to write a transcript for your own entrypoint. Each step has a `request`, optional expected HTTP `status` and an `expect` object. Object matching allows additional fields. Arrays and scalar values must match exactly. The runner provides IDs by default and carries signed state between successful turns per conversation. Model frames supply model decisions, never tool outputs. A mismatch exits nonzero. **Tests execute your application code**, including custom model nodes and tools. Use sandbox credentials, stub external writes and review code before testing. The isolated build directory and simulated model do not disable arbitrary network calls.

The [six-module shop](../examples/shop/worker.py) delays importing the ordering agent until a customer requests it. A router passes a cart into a second agent that takes constructor arguments. A customer can add items, return to the original router, then enter ordering again with their cart intact. [The SDK reference](../tests/shop_sdk.py) exercises the same agents with a real roomless AgentSession. Run `python tests/verify.py` with the test extra installed to compare that session to both local targets.

### How the builder handles different layouts

The builder walks reachable Python modules including regular packages, relative imports, local namespace directories and literal dynamic imports. The source root is the entrypoint directory or the parent of its outer package. It can inline literal `(Path(__file__).parent / "prompt.md").read_text()` calls for in-tree, non-hidden .txt and .md resources. The builder also recognizes static text paths made with `Path(__file__).with_name(...)` and `importlib.resources.files(__package__)` or a literal child package. Directory lookups can embed all immediate Markdown and text files in the directory. Review the asset list for private material. It does not copy the whole repository or read a .env. Computed module paths, arbitrary resources, custom Python search paths, package distributions and complex SDK extensions require additional work.

An import of a missing submodule in a regular local package may use the application's own fallback when the import is directly inside a `try` handling `ImportError` or `ModuleNotFoundError`. Existing modules still undergo normal build checks.

A Worker that imports Pydantic uses uvx and pinned pywrangler to sync Pydantic 2.10.6 and its WebAssembly dependencies. Those builds use a separate `-deps` directory and an external Workers SDK. Other third-party dependencies are conservative build errors on Workers. Python builds defer them to the host. The dependency versions in an application's own lockfile are not automatically reconciled.

### Conversation boundaries

Use `on_user_turn_completed(turn_ctx, new_message)` to inject retrieval results into the current generation. Edits to that temporary context expire before the next user turn. Use `update_chat_ctx()` for deliberate changes to the agent's history. A completed portable task returns its new user and assistant messages to the parent. Its private tool exchanges stay local to the task.

The SDK adapter waits for unawaited greeting and moderation speech before sending the response. Calling `shutdown(drain=False)` interrupts queued speech and prevents further model output. By default, an agent can construct LiveKit’s `EndCallTool` but invoking it returns HTTP 409 because no voice call exists.

### Closing a text conversation

Use `livetxt dev worker.py --end-call close` to let the built-in tool end a text conversation. Pass the same option to `build`, `test` or `deploy` for that behavior. The policy is part of the bundle revision. A request cannot enable it or resume a state issued under the other policy.

Both engines run the tool callbacks, use the resulting instructions for the farewell (unless the output is `None`), and run session cleanup. The default shutdown reason for this tool is `user_initiated`. Explicit job shutdown takes precedence. The response ends with a `closed` event and `state.closed=true`. No room deletion, SIP operation or carrier hangup is attempted, even with `delete_room=True`. A mixed batch containing this tool, a later tool request during farewell or an attempted handoff from its callbacks fails with HTTP 409.

When `session.start(room=ctx.room, ...)` uses the virtual room, `session.room_io.linked_participant` refers to the same text sender as `await ctx.wait_for_participant()`. This exposes identity and attributes only. No media stream or telephone leg exists.

The close policy only covers the built-in tool. Calling `ctx.api.room.remove_participant(...)` directly fails the turn with HTTP 409, including when a custom hangup tool catches the exception. Discard any provisional output after an error. Independently committed event or action receipts can still exist.

Persist the returned state before delivering the farewell. Repeating the last request with that state returns a duplicate with no new output. A fresh message against a closed conversation returns HTTP 409. Retrying from older state can run callbacks again. Use durable idempotency keys for any external writes in cleanup or callbacks. Portable agents with custom callbacks can require bounded replay.

An inbound message goes through `on_user_turn_completed`. A programmatic `generate_reply(user_input=...)` skips that hook. On portable, `generate_reply` accepts a temporary `chat_ctx`, a list of tool names in `tools` and a first-generation `tool_choice`. An empty list offers no tools. The portable runtime honors `ToolFlag.IGNORE_ON_ENTER` for greeting generation. It accepts `ToolFlag.CANCELLABLE` but cannot interrupt an already executing synchronous tool. A tool that calls `session.update_agent()` leaves the current agent in charge of the follow-up reply, then enters the requested agent.

### Job setup and shutdown

Prewarm receives a request-local `JobProcess`. Its `userdata` is rebuilt on cold turns. The executor type reflects worker configuration. On Workers, `pid` is `None`. The sender has a stable virtual `participant.sid` starting with `txtp_` within the same conversation identity. Use this for text correlation only. It carries no authentication or telephony authority.

Calling `ctx.shutdown(reason=...)` before session startup refuses the turn with HTTP 409. After startup it closes the session, suppresses further inference and passes the first reason to shutdown callbacks. Resubmit the returned signed state on retries to avoid repeating cleanup.

### Entrypoints that wait for session closure

The SDK adapter recognizes the following pattern in a coroutine, including inside an async context manager.

```python
closed = asyncio.Event()
session.on("close", lambda _: closed.set())
await session.start(agent=agent, room=ctx.room)
await session.generate_reply()
await closed.wait()
```

A second supported pattern uses a synchronous room callback and a local event.

```python
disconnected = asyncio.Event()

@ctx.room.on("disconnected")
def on_disconnect(*args):
    disconnected.set()

await session.start(agent=agent, room=ctx.room)
await disconnected.wait()
```

On `end: true` or after the session or job requests shutdown, the SDK adapter emits a virtual disconnect with `DisconnectReason.UNKNOWN_REASON`, resumes the waiting entrypoint and runs shutdown callbacks. A resumed entrypoint that attempts to delete the same virtual room receives an exception and a `room_cleanup_skipped` event with `deleted=false`. Its cleanup code may handle this exception. Unhandled deletion errors, deletion of another room and deletion during a conversation refuse the turn. LiveTxt never contacts a room service.

The builder rewrites the recognized wait in the generated SDK bundle. The original file stays unchanged. The entrypoint can hold its resources open while the SDK processes a text turn. On `end: true`, the session closes, entrypoint cleanup completes, then shutdown callbacks run. Other requests discard the interpreter and reconstruct from the caller's signed state on the next turn. A fresh interpreter cannot preserve external resources between messages. Unrelated events, arbitrary background loops, alternate listener shapes and waits for a real participant are outside this contract. Portable preflight directs the recognized pattern to the SDK. Replay and live-media checks still apply.

The application receives the bundled entrypoint path in `sys.argv`, without transport arguments such as a local server port. Check any initialization that expects a voice CLI subcommand. Audio prewarming and supported noise-filter configuration have no text effect. A synchronous HTTP client can appear in annotations, but instantiating one fails. Use the recorded async HTTP path.

### Local SDK integration fixtures

A complex repository may import live infrastructure even when the scenario under test only reads local data. An explicit fixture lets an operator exercise a reviewed version in local simulation while retaining the original preflight failures for release.

```sh
livetxt check worker.py --target python --engine sdk
livetxt dev worker.py --target python --engine sdk --simulate --fixture local_fixture.py
```

Inspect the full report before proceeding. A trusted Python fixture defines a literal `REVIEWED_SOURCE = "..."` using the report's `review_id` and a synchronous `install(turn)` function. The hook runs in the SDK child before the application's imports. It can install request-local adapters in `turn.modules`. This is an internal testing API. Keep fixtures outside the application source and out of version control if private. The fingerprint covers bundled application sources, paths and static findings. It does not validate the fixture, installed libraries, runtime inputs or dynamic dependencies. Changes to the fixture also invalidate previous conversation state.

**Fixtures accept the reviewed project's static findings for local testing only.** Media-only builds remain refused. Run trusted code in an isolated environment without production credentials. Python audit hooks reject common file writes, subprocesses and non-loopback connections. They provide no security sandbox. Only use disposable loopback services. Replay must consume recorded external results, and application-specific adapters must enforce that property. A passing fixture run cannot certify crash safety, production compatibility or successful deployment. Build and deploy commands reject the flag.

### Tool recovery

For LiveKit Agents 1.8.11 compatibility, portable tool outputs use Python string formatting. A boolean result becomes `True` or `False`, a dictionary becomes Python dictionary text, and `None` produces empty output. Raw dataclass and Pydantic instances produce an error result. Typed arguments and structured session userdata remain supported. To give a model JSON text, return an explicitly serialized string.

Both simulators accept a model frame such as `{"content":"Checking","calls":[{"name":"lookup","args":{"sku":"A1"}}]}`. The portable stream emits the accompanying text as a delta before the tool result. The SDK can execute independent tools concurrently. Avoid batches with order-dependent side effects.

The portable import surface includes `livekit.plugins.anthropic`, `google` and `groq` for text configuration. These adapters require simulation or a configured OpenAI-compatible endpoint. They do not implement those providers’ native protocols. The shared HTTP adapter supports `AsyncClient.head()` and the `HTTPError`, `HTTPStatusError`, `RequestError`, `TimeoutException` and `ConnectError` hierarchy. Replay limits and SDK transport faults still abort the turn.

On the portable engine an unknown tool or invalid arguments produce an error result for the model. A Python tool exception or an unsupported result also produces an error event with a generic message. Intentional `ToolError` messages are visible to the model. The model can correct the call. Runtime failures such as a replay conflict or denied voice operation still fail the request. After a handoff or when the tool budget runs out, LiveTxt requests a text reply with `tool_choice="none"`. Simulations need a final text frame for that reply. If the model asks for another tool at that point, the portable engine returns HTTP 502 without executing that extra tool. Previously completed external writes still require idempotency.

The portable engine asks the provider to disable parallel calls. If the model nevertheless returns several calls, LiveTxt accepts up to 16 in one batch and invokes them sequentially. A handoff or immediate shutdown stops the remaining calls. Each tool can have external effects. A batch has no transaction or rollback. Empty argument strings are interpreted as `{}`. Malformed argument JSON produces a recoverable error without invoking the target.

### State restoration

The portable engine first tries to sign a snapshot of the reachable application objects. It stores module-qualified agent classes, tool bindings by module and symbol or agent method, loaded modules, instance attributes, dataclasses and shared references. It reconstructs stored agents without calling their constructors. The entrypoint itself still runs on every request, including any constructors it calls. On snapshot resume, the portable engine applies the committed graph after the entrypoint returns. Setup defaults written after `start()` cannot replace the saved userdata. Keep setup repeatable because external effects outside the recorded adapters can still run again.

When an AgentTask needs input or the graph cannot encode a value, the portable engine can switch to bounded replay and later return to snapshots. The SDK engine always replays. Both paths can re-execute application code. Review [effect boundaries](stateless.md#effect-boundaries-and-failure-modes) before using real integrations. The public `state.userdata` view is included when JSON-compatible. Keep the full signed state private on your server. It may include instructions, private fields, HTTP responses and tool results. Old alpha states are incompatible with this revision.

### CPython and AWS Lambda

```sh
livetxt dev worker.py --target python --port 8789
livetxt build worker.py --target python
livetxt deploy worker.py --target aws --dry-run
```

CPython defaults to the portable engine. Add `--engine sdk` for the native LiveKit implementation. Its loopback HTTP server is for development. The release module exports `main.handler` for [Lambda function URL and API Gateway v2 events](https://docs.aws.amazon.com/lambda/latest/dg/urls-invocation.html). Dry run writes a local ZIP and never contacts AWS. Test coverage includes loading the ZIP, authorization and two tool turns on each engine. The package contains the generated module. Supply any external dependencies through the host environment or a compatible Lambda layer. Streaming is currently Workers-only.

For a separately authorized deployment to an existing, configured Python Lambda function, `livetxt deploy worker.py --target aws --name existing-function` invokes the AWS CLI [update-function-code](https://docs.aws.amazon.com/cli/latest/reference/lambda/update-function-code.html) operation. It replaces function code. It does not provision infrastructure, set handler configuration, attach dependencies, create URLs or configure secrets. No AWS deployment has been performed.

### Try the unchanged official agent

```sh
livetxt dev examples/basic_agent.py --simulate --port 8788
```

```sh
curl -fsS http://127.0.0.1:8788/v1/run -H 'Content-Type: application/json' \
  -d '{"conversation":"demo","id":"first","input":"Weather in Oslo?",
       "model_frames":["Hello",{"name":"lookup_weather","args":{"location":"Oslo","latitude":"59","longitude":"10"}},"Thanks"]}'
```

The caller supplies model decisions only in explicit dev simulation. Inspect the tool event for the output of LiveKit's own method. The upstream example itself returns a constant weather string. No forecast was fetched. For local OpenAI access, omit `--simulate` and configure `OPENAI_API_KEY` and `LIVETXT_MODEL` in the generated dev directory's `.dev.vars`. Restart after edits. This selects OpenAI Chat Completions explicitly, including for agents that originally requested LiveKit Inference. External model use can incur charges and transmit input, history and tool data. The deterministic suite uses simulated inference. Separate real-model tests use a local server.

### Use an existing project

Install this package into your CLI environment. In the agent directory run `livetxt dev worker.py`. A local Wrangler installation takes precedence, with pinned npx fallback. The builder resolves the entrypoint and reachable modules. It compiles the source into a generated module under `.livetxt/<name>-dev/` or `.livetxt/<name>-deps-dev/` and starts Wrangler on loopback. Restart the command after editing sources. Inspect `GET /health` for revision and mode. Keep the generated directory private. Dev has no bearer check and may include diagnostic details.

Only build trusted projects. All bundled code can execute on each turn. Review the import closure, logging, embedded literals and side effects before deployment. Existing top-level code, prewarm and entrypoint must be safe to repeat. No automatic .env loading or credential copying. A voice command importing the real LiveKit package still uses the original file.

### Application configuration

The portable Worker recognizes `os.getenv("CATALOG_URL")`, `os.environ.get("SHOP_TOKEN")`, `os.environ["SHOP_TOKEN"]`, `os.getenv(key="SHOP_TOKEN", default="")` and `"SHOP_TOKEN" in os.environ`. It looks up those literal names in the current request's string bindings. The build records names only. Computed keys and enumerating every binding are unsupported. LiveTxt reserves `LIVETXT_*`. For local Workers, add application bindings to the generated development directory's private `.dev.vars` and restart `livetxt dev`. Configure deployed bindings separately.

For Docker and Cloudflare Containers, list every extra name explicitly. For example, with the two variables already set in the host environment, run

```sh
livetxt dev worker.py --target docker --env CATALOG_URL --env SHOP_TOKEN
livetxt build worker.py --target cloudflare --env CATALOG_URL --env SHOP_TOKEN
```

Local containers inherit the named host variables. The Cloudflare build embeds a list of names for the edge Worker to forward from its own configured bindings at container start. Repeat the flags on deploy because that command rebuilds. Never pass `NAME=value`. Rotate secrets and restart containers as needed. Agent code can still expose secrets through logs, messages, tool results, saved HTTP responses or userdata. Signed state is readable. Keep it private and avoid storing credentials even under accepted fields such as `authorization_code`.

### Text workflows and voice boundaries

The portable build includes adapted LiveKit 1.8.11 workflow sources when imported. The [scored paths](verification.md#text-compatibility-score) cover GetNameTask, GetEmailTask and a TaskGroup using GetNameTask and GetDOBTask. Other bundled task paths, including corrections, out-of-scope redirects and payment collection, have no general parity guarantee. Avoid sensitive data. Registration of room RPC handlers and background audio setup have no text effect. Neither RPC calls nor media are delivered. A program that fundamentally requires live tracks can fail preflight on both engines.

The default warm transfer policy returns HTTP 409 without new state. Set the runtime binding `LIVETXT_WARM_TRANSFER=request` to convert supported warm transfer tasks into a `handoff_requested` event. Its stable `id` identifies the request and `connected` is false. The tool reports a recoverable error so a voice-only success branch cannot run. Your server must persist the event with the new state and arrange follow-up. Application-authored hold messages may still appear. No human has joined. Direct voice actions remain unsupported.

The checker warns about `asyncio.create_task` and `datetime.now`. Background work can disappear at the end of a turn and wall time can change during replay. Do not use either for unrecorded mutations. Hand durable work to the caller. Checked replay hazards can still block an SDK or task build. The SDK engine records application calls to `datetime.now()`, `datetime.utcnow()`, `uuid.uuid4()`, `time.time()` and `time.monotonic()` in the signed journal. The last two share a limit of 1,024 new reads per turn. Across processes the first new monotonic reading estimates elapsed time from wall clocks, clamping negative gaps to zero. Clock skew can affect this estimate. SDK internals and event-loop timers stay on their own clocks. Values are readable by the caller. Do not use them as secrets or as the sole protection against duplicate external writes. A retry without the committed state can generate new values.

### Realtime models

`check` reports `realtime_models` and `text_model_replacements`. The planner detects LiveKit realtime constructors, imported aliases, common realtime model IDs and duplex models. A known session-level model or directly started realtime agent fails preflight. A model inside a potential handoff target produces a warning so the other text paths remain usable. Activating a recognized realtime model fails with HTTP 422 even in simulation. Static analysis cannot resolve every dynamic factory or import. Test every route.

For a mixed project with its own text model selection, use `livetxt deploy worker.py --guard-realtime --plan`. This selects the SDK container. Local testing uses `livetxt dev worker.py --guard-realtime --simulate`. The builder lists guarded helper locations and refuses a recognized realtime constructor on assignment or return inside a function with HTTP 409, even if application code catches the exception. Configure the application's existing text route before starting a conversation. The guard does not choose that route or supply a replacement model. Imports and earlier statements in the helper still run. Direct session model requirements and duplex callbacks remain build blockers. Use this option separately from `--text-model`.

With `--text-model openai/gpt-4o-mini`, the builder can replace an inline `llm=openai.realtime.RealtimeModel(voice="alloy")` or a recognized realtime model string on LiveKit agent, task and session constructors. Only the bundled copy changes. Literal voice, modalities, temperature and model settings from the old constructor are discarded. A factory call with dynamic configuration, tools or additional arguments needs manual review. Duplex models and access to live session callbacks are unsupported. The switch applies to every eligible constructor in the project. Inspect the listed file locations before deploying. The option is available for check, test, dev, build and deploy. Repeat it on each command.

Use the usual provider configuration. The SDK resolves model strings via LiveKit Inference unless a provider override is configured. The portable OpenAI path uses `OPENAI_API_KEY`. An explicit `LIVETXT_MODEL` or custom endpoint can override the selected model. A new model changes the bundle revision. Start a new test conversation.

### Offline SDK exercise

`livetxt dev worker.py --target python --engine sdk --simulate --offline-sdk` runs trusted applications with scripted inference in a fresh SDK subprocess for each turn. It records random seeds, choice draws, SDK short IDs and clock reads in readable signed state. Use synthetic inputs only. Keep secrets and real services out of this mode. The process audit hook rejects common writes, socket operations and subprocess launches even on the first turn. The APSW adapter permits in-memory databases. Python audit hooks do not sandbox arbitrary native libraries. Only local simulation accepts these relaxed preflight rules. There is no deployment flag for them.

A virtual job has no simulation scenario. `ctx.simulation_context()` returns `None`. Job tags and outcomes are returned as `tag`, `tag_removed` and `outcome` events. A virtual participant cannot perform room RPC. No RTC messages or observability uploads are sent by these adapters.

### MCP connections and handoffs

Keep the agent's existing MCP definitions. Both engines recognize `livekit.agents.mcp` and `livekit.agents.llm.mcp`. The location of a toolset controls its lifetime.

| Registration | Visibility |
| --- | --- |
| `AgentSession(tools=[mcp.MCPToolset(...)])` | Shared across agent switches and nested tasks |
| `Agent(tools=[...])` or `AgentTask(tools=[...])` | Active only for that agent or task. The parent regains its tools on return. |
| Legacy `AgentSession(mcp_servers=[...])` | Inherited unless the active agent specifies its own list. An explicit empty list or `None` disables that inheritance. |

A handoff does not transfer the former agent's exclusive tools. Keep tool names and toolset IDs unique within an active scope. LiveTxt rejects ambiguous MCP registrations. An explicit `allowed_tools=[]` exposes no tools, even on SDK versions that treat an empty list as unrestricted. The MCP server must check permissions on every call. Tool filtering alone cannot revoke information already in conversation history.

| Transport | Runtime |
| --- | --- |
| Stateless Streamable HTTP with JSON or finite event-stream replies | Direct Workers or SDK |
| Streamable HTTP requiring a server session | SDK |
| Legacy SSE or stdio | SDK |

The portable adapter speaks protocol 2025-06-18. Use an explicit SDK target when the endpoint needs a session or its transport is only known at runtime. Automatic Cloudflare selection recognizes literal legacy SSE URLs, explicit SSE transports, stdio constructors and HTTP result resolvers. A direct Worker cannot launch a process. The SDK host must already have each stdio executable, script and dependency available. A Cloudflare build packages the MCP client when detected. It cannot install arbitrary server programs from a command string.

```sh
uv pip install -e '.[sdk,mcp]'
livetxt dev worker.py --target python --engine sdk
livetxt deploy worker.py --plan
```

Some applications use the Python MCP package directly. For a literal `StdioServerParameters(command=sys.executable, args=["-m", "shop.server"])` pointing to a local module, use `livetxt dev worker.py --target python --engine sdk --simulate`. Install the application's Python dependencies in that environment. The builder collects reachable Python sources for the module, excluding unrelated files. Each SDK request gets a temporary directory. The real child process can rebuild local memory from replayed inputs. Its Python audit hook rejects common writes, network operations and nested process launches. Use only trusted code and isolated test data. Native libraries and background tasks can escape Python audit coverage.

If a server already has a lookup-only mode, enable its own flag for the named child and strip any credentials that the application would pass to it. For example, a shop server might support this local configuration.

```sh
livetxt dev worker.py --target python --engine sdk --simulate \
  --stdio-flag shop.server:SHOP_LOOKUPS_ONLY \
  --stdio-unset shop.server:SHOP_ACTION_CONFIG
```

Each repeatable option names a declared module and an application variable. The first sets the variable to `1`, the second removes it from the application's child environment. These options cannot supply arbitrary values. They are part of the build revision. They do not change the parent environment, remove tools from the model's catalog or add a permission check to the server. Confirm the server actually denies writes. Keep real credentials out of the test environment.

In this local subprocess mode, LiveTxt waits up to five seconds at each model and turn boundary for tasks scheduled by the application through `asyncio.create_task`. This keeps background lookups from recording results in a later turn. Failed or unfinished work can refuse the turn. Long-lived application tasks and tasks waiting for the next model response are unsuitable for this mode. Raw child calls run again during replay, with outbound access restricted. Use a deterministic local data source.

To exercise an unchanged child that reads a local HTTP fixture through `httpx.AsyncClient`, declare each GET path separately. For example, start a trusted read-only catalog fixture on port 8877 and run

```bash
SHOP_ORIGIN=http://127.0.0.1:8877 livetxt dev worker.py --simulate --engine sdk --target python \
  --stdio-read shop.server:SHOP_ORIGIN/catalog
```

This POSIX simulation requires the application to supply its child with the matching URL. The origin must use HTTP or HTTPS on `127.0.0.1` with an explicit port. Queries are allowed on that exact path. Use a fixture where every possible query is safe and contains no credentials. LiveTxt rejects redirects, request bodies, custom headers, other methods and responses over 100,000 bytes. It forwards the Accept header and preserves response content type and language. Keep the origin stable through replay.

The child has no direct network access. Its parent journals responses in signed, readable state. Cold replay runs the original tool again to rebuild its caches and reuses the recorded response. With this binding the child’s bundled application imports also replay `uuid.uuid4()`, `datetime.now()` and `datetime.utcnow()`. Third-party library clocks, other randomness and scheduling remain uncontrolled. A changed operation sequence can refuse the turn. This option is unavailable in release builds. Use only synthetic local data.

For one explicitly selected mutation, see [routing a child tool to a local transaction](actions.md#route-one-raw-mcp-child-tool-to-a-local-service). This direct subprocess path is for development. It requires the standard MCP client imports and default working directory. It excludes `--asset` and `--offline-sdk`. Release planning refuses an unbound raw subprocess because it can repeat business effects during replay. If you host equivalent tools, [map one local module to a signed HTTP service](actions.md#map-a-python-mcp-client-to-an-http-service) with `--mcp-http MODULE`. LiveKit's own `MCPServerStdio` follows the recorded transport path below.

The SDK uses the LiveKit transport and MCP client for discovery and fresh calls, including configured authentication headers. Each exchange opens and closes its own connection. A server relying on conversational state held in a connection or process needs external storage. Stdio commands should tolerate repeated startup. The SDK supports the application's synchronous or asynchronous `tool_result_resolver`. Default handling returns text content. By default a tool requesting nonblocking progress is rejected. To wait within the HTTP turn and collect progress with the result, set `LIVETXT_MCP_PROGRESS=events`. Each `mcp_progress` event contains `toolset`, `name`, `progress`, `total` and `message`. The client receives the updates after the tool finishes. Replay and duplicate inputs suppress prior updates. The limit is 64 updates and 16,000 encoded characters per invocation. Keep progress messages free of sensitive information. A budget failure can happen after a tool has run, so use downstream idempotency. The SDK child has an 80-second turn budget. Tools needing duplicate policies or cancellation flags require the SDK. Background jobs, speech during execution and cancellation from a later request remain unsupported.

Discovery follows up to 32 pages and accepts up to 512 tools per server. LiveTxt records completed exchanges for replay, validates the current schema before a new tool call and rejects changed or missing tools. A schema conflict requires reconciliation. A lost acknowledgement before state commit can still repeat a call. Use downstream idempotency for mutations. A cooperating Streamable HTTP service can use [signed MCP receipts](actions.md#signed-mcp-mutations) to recover one write per inbound message across lost acknowledgements and changed tool order. Keep signed state private because results, catalogs and HTTP responses can contain sensitive data.

For a single credential-free server, `LIVETXT_MCP_URL` can redirect an existing definition to a stateless HTTP endpoint. The override uses the portable protocol on either engine. Do not use it for authenticated servers, multiple destinations or stdio. For an unchanged authenticated setup, configure the application variables referenced by the agent itself.

### SDK data files and output events

Use `--asset` to bundle a prepared data file alongside an unchanged Python agent. Repeat the option for each input. For a vector index, supply every JSON component. Prepare the index once in a trusted environment before building. LiveTxt never crawls the project for documents.

```sh
livetxt dev worker.py --target python --engine sdk --asset data/catalog.json
livetxt deploy worker.py --asset data/catalog.json --plan
livetxt deploy worker.py --append-event results.csv --plan
```

- Only visible UTF-8 `.yaml`, `.yml`, `.json`, `.txt` and `.md` files within the project are accepted, up to 8 MB total. Symlinks are rejected. The bundle contains their contents. Exclude secrets and private documents you cannot distribute. Changing data changes the revision and invalidates prior state.
- With assets enabled, direct built-in `open()` reads in bundled application modules resolve only declared inputs. Undeclared files fail the turn. Supply parser dependencies such as PyYAML through `--requirements` for containers.
- Each SDK request gets a fresh temporary working directory when assets are supplied. The original project-relative paths are preserved. Other local files are unavailable by relative path. Writes there do not persist. This mechanism provides isolation between turns, without sandboxing arbitrary Python.
- With `--append-event results.csv`, an application using `async with aiofiles.open(filename, "a", newline="")` can emit one self-contained UTF-8 text fragment per input. The adapter supports awaited `tell()` and `write(text)`. The buffer starts empty every time, so CSV fragments can each include a header. Other destinations, a second nonempty fragment or more than 100,000 bytes fail the turn. Filename extensions are limited to CSV, TXT and JSONL. Arbitrary filesystem writes remain unsupported.
- A successful turn returns a `file_append` event containing `id`, `filename` and `text`. The caller must persist the fragment or an outbox entry with the next state, deduplicate on event ID and reject changed content for that ID. Treat the filename as a logical destination. Never join untrusted filenames to a disk path. Replayed turns suppress already recorded events. LiveTxt writes no shared CSV file.
- Both options work with local Python SDK development and Cloudflare SDK builds. Automatic deploy selects the container path. The SDK still needs its Python dependencies installed. In text mode `Agent.chat_ctx` omits SDK configuration records added on resume. The full session history retains those events. A completed `on_enter` that raised an error fails the turn.

### Conversation-private SQLite

For an SDK agent using a small database as private conversation memory, declare its exact relative path. This opts into an empty in-memory database. LiveTxt never opens or updates a database file at that path.

```bash
livetxt check worker.py --target python --engine sdk --session-sqlite data/items.db
livetxt dev worker.py --target python --engine sdk --session-sqlite data/items.db --simulate
livetxt deploy worker.py --session-sqlite data/items.db --plan
```

Automatic deployment selects the SDK container. Supply application dependencies with `--requirements` and read-only resources with `--asset` as needed. The worker must initialize its tables on startup. Connections to the declared path share a database inside one SDK turn. The next request reconstructs the database by replaying the signed journal and checks the database digest at each prior boundary. Commit or roll back open transactions before returning.

- Return the complete signed `state` on each turn. For a **new** conversation after `end: true`, optionally supply the prior closed state in `sqlite_seed` instead of `state`, on the first turn only. Use the same build, channel, conversation ID, sender, recipient and authenticated text identity. A seed carries the database forward. Chat history starts fresh. Use a new request ID and preserve the original seed on an identical retry.
- A database image is compressed and encoded in `state.sqlite_image`. Signatures protect integrity. The caller can read the data, including private fields. Store it on a trusted server. The raw database limit is 1 MiB and the total state limit is 500,000 characters, including the replay journal and any initial seed.
- Use one authoritative caller per conversation. Serialize requests and atomically persist the next state, inbound ID and outgoing messages. Concurrent branches can lose updates. A process exit before the caller saves state discards private commits. External writes still require their own idempotency mechanism.
- This mode cannot provide a shared inventory, cross-user transactions, imported database files or a durable server-side ledger. Use a caller-owned service for those. Undeclared paths, attachments, file deletion, many pragmas and nondeterministic SQL functions fail the turn. Supported SQL clocks include `datetime('now')`, `CURRENT_TIMESTAMP`, `CURRENT_DATE` and `CURRENT_TIME`, including column defaults. Creating the declared parent with `Path.mkdir` or `os.makedirs` and `exist_ok=True` is virtual. SQLite bundles accept request bodies up to 1,100,000 bytes so a retry can carry both the seed and the new state. Run trusted code only.

### Build and deployment

```sh
livetxt deploy worker.py --plan
livetxt build worker.py
livetxt deploy worker.py --dry-run
```

The plan prints the choice without building or publishing. The build command targets direct Workers by default. The deploy dry run builds the automatically selected target locally. A container dry run needs Docker and may download dependencies. Only a deploy without `--dry-run` or `--plan` publishes.

With neither target nor engine specified, deploy checks direct Workers first. A failed portable check, an explicit requirements list, a container environment name, SDK assets or an append policy selects the SDK on Cloudflare Containers if SDK preflight and replay checks allow it. This can provision billable infrastructure on a real deploy. Use `--target workers` to forbid fallback. No runtime error triggers a second deployment. Local dev, check and build keep their explicit defaults.

The SDK image includes OpenTelemetry and Pydantic. For additional imports, automatic discovery accepts a source-root `requirements.txt` of plain exact pins whose names match the import names after replacing hyphens with underscores. A pin for `PyYAML` covers `import yaml`. A pin for `llama-index-core` also covers imports confined to `llama_index.core`. Separately pin the providers your application loads dynamically. For other layouts, review and supply a safe `--requirements` file. Preflight cannot prove packages, credentials or application logic will work. Choose a unique `--name` when several projects use the same entrypoint filename. The default name is `livetxt-<filename stem>`.

**`livetxt deploy worker.py` publishes** to the selected Cloudflare account via Wrangler's normal login or API token environment. It can replace an existing Worker of that name. Confirm account, name, routes and source first. This path has only been exercised through dry run. Use [Wrangler secrets](https://developers.cloudflare.com/workers/configuration/secrets/) for independent random `LIVETXT_KEY` (state HMAC) and `LIVETXT_TOKEN` (server bearer), plus optional model credentials. The release rejects turns until both required bindings exist. For example, after authorized deployment run `npx wrangler secret put LIVETXT_KEY --name livetxt-worker` and repeat for the token. Never put values in source or CLI arguments. State is invalidated by changing the signing key or source revision. Health remains public wherever the Worker is reachable.

## HTTP contract

POST JSON to these paths. In release send `Authorization: Bearer <LIVETXT_TOKEN>` from a trusted server.

| Path | Behavior |
| --- | --- |
| `/v1/run` | Required string fields `conversation`, `id`, `input`. Optional `from`, `to`, object `metadata`, prior `state`, boolean `end` or `cancel`. Empty input permits greeting-only or shutdown. |
| `/v1/stream` | Direct Workers only. Same identity as run. Invalid signed state fails before the SSE headers. Custom nodes can yield incremental deltas. The built-in provider sends one delta after receiving the complete reply. Commit only the terminal `result`. An `error` event invalidates provisional output. |
| `/v1/webhook` | Generic trusted JSON event with the run fields, separate identity. |
| `/v1/sms`, `/v1/whatsapp` | Accept JSON or form-encoded `From`, `To`, `Body`, `MessageSid` (or lowercase `from`, `to`, `input`, `id`). Both sender and recipient are required. Conversation defaults to a hash of the address pair. A form value of `transfer=false` skips transfer. Encode form state and metadata as JSON and use lowercase true or false for flags. |

Channel endpoints adapt inbound data. Whitespace-only sender, recipient, conversation and request identifiers are rejected on messaging routes. Only normalized protocol fields enter the replay journal. Pass application-specific information through `metadata`. The upstream server must verify provider signatures, authenticate users, normalize addresses, persist state and dispatch replies. No provider-specific webhook challenge, TwiML, outbound SMS, WhatsApp send or voice transfer is implemented. Phone attributes are virtual. No call SID is fabricated.

Successful responses contain `events`, ordered `messages`, `duplicate` and signed `state`. HTTP 409 indicates conflicting identity, request ID, versioned source, closed conversation or blocked voice operation. Invalid requests can return 400, 413 or 422. Provider errors can return 502 or 503. A failed turn returns no new state. Dev errors can expose application text. Treat state, logs and tool events as sensitive.

## State and retries

- Metadata is fixed at conversation creation. Omit it on later turns to reuse the original value. Changing it returns 409 because setup and captured variables may depend on the original value.
- Store the latest state on your server. Bind each conversation to the authenticated tenant and sender. Preserve JSON values exactly. HMAC provides integrity only. State is readable and an old signed version can be replayed.
- With returned state, an identical ID and body deliver no additional messages. Conflicting reuse fails. Boundaries are 256 committed turns, 500,000 encoded state characters, 16,384 input characters, 512 events and five tool steps by default. Archive or start a new conversation before the limit.
- Serialize turns per conversation, or atomically claim the inbound ID and compare the prior version before committing state and an outbox. [Example caller](../examples/caller.py) holds a SQLite write transaction across HTTP for simplicity. Use finer-grained locks in production. Never commit partial SSE output.
- Concurrent stale snapshots, crashes before commit and external writes require downstream idempotency. Each portable tool gets a stable `context.idempotency_key` derived from identity, turn ID and journal position. Also validate operation and arguments at the write boundary. An arbitrary existing side effect cannot be made exactly-once by a stateless Worker.
- [Authenticated text sessions](actions.md#bind-text-turns-to-an-authenticated-customer) bind the request, state and signed actions to a caller-controlled identity.
- [Signed action receipts](actions.md) let a cooperating service commit one logical JSON write per inbound ID by default. With explicit routed actions each independent slot has its own receipt. These writes do not form a single transaction.
- Choose at most one of `cancel:true` and `end:true`. `end:true` runs exit and shutdown callbacks and closes the state. `cancel:true` with prior state discards the incoming turn and commits the ID and a new state version. It cannot revoke an already running request or roll back a tool.

See [reproduction and compatibility](verification.md) and [optional hosted product](hosting.md).

### Mutable module collections

The CLI refuses detected direct appends to an empty list imported via `from module import name` unless the caller binds it with `--shared-append`. This prevents a worker from reporting a successful write that disappears after the request. For other collection mutations the CLI warns when it recognizes a function mutating a module-level collection, including collections imported from a neighboring Python file. The analysis covers direct method calls on named list, set and dictionary literals. Aliasing, attribute assignment and dynamic loads can escape detection. LiveTxt isolates conversations. A module-global list used as an order ledger in a long-running process cannot coordinate different customers here. Store shared business records in a caller-owned service with idempotent writes. A diagnostic does not establish equivalent behavior.

### Persist an append-only list

Suppose `records.py` declares `ORDERS = []` and a tool calls `ORDERS.append({"sku": sku})`. When that list is a write-only destination, bind it at build time. Keep the agent source unchanged.

```sh
livetxt check worker.py --shared-append records.ORDERS
livetxt dev worker.py --shared-append records.ORDERS
livetxt deploy worker.py --shared-append records.ORDERS --dry-run
```

Use the same option on each command. It works on the portable and SDK engines. For a list in the entrypoint itself use `__main__.ORDERS`. One binding is supported per build. The worker emits a record for each append. **The caller must persist the records.** The CLI does not provision a database or choose who can see a customer's data.

```json
{"type":"collection_append","collection":"records.ORDERS","id":"<operation digest>","value":{"sku":"A17"}}
```

1. Authenticate the caller and route requests to the correct tenant before invoking LiveTxt. Use one tenant and trust boundary per database in the [SQLite example](../examples/caller.py).
2. Commit only a successful final response. On SSE the records are in the terminal result. Store collection records, signed state, the input receipt and the outgoing message outbox in one transaction. Deduplicate by request and reject a changed payload for the same ID. The record ID incorporates the conversation scope, inbound ID, collection and append position. Two identical appends in a turn are distinct operations.
3. Serve shared reads from your authorized business backend. The agent cannot query the collection through this binding. Replay verifies prior writes without emitting them again. Retry the same input with the last committed state if the worker dies before commit.

The binding requires one empty list declared at module scope and ordinary direct `.append(value)` calls. Recognized reads, reassignment and other list operations fail at build time. Computed access, reflection and arbitrary aliasing are outside the supported contract. Pass JSON values that remain unchanged after append. Observed edits within the request fail the turn. The limit is 128 records and 100,000 encoded bytes per turn, subject to the overall event limit. Portable startup writes are rejected. Keep secrets out of records and signed state.

The local example serializes writers while waiting for the worker. For production use per-conversation serialization and atomic version checks. This transaction covers records written by the caller. External charges, API requests or messages sent inside tools require [their own idempotency protocol](actions.md).

### Mixed voice and text entrypoints on the SDK engine

The SDK container plan lists guarded branches. Importing LiveKit API request types is allowed. Constructing a LiveKit server client or asking the virtual job context to create or transfer a SIP participant rejects the turn with HTTP 409. Catching the exception in a tool cannot commit the turn. Configure the supported warm transfer workflow separately to request a human handoff.

The SDK child exits without unwinding suspended jobs. A finally block around a session close wait runs when the job actually exits. Code that completes before that point can execute again during replay. Keep business effects behind recorded adapters. Application calls to asyncio.gather can join scheduled tasks and futures, or gather aclose coroutines with return_exceptions=True. Local `--offline-sdk` simulation also permits a single coroutine with `return_exceptions=True`, for example a best-effort update for a virtual participant. Other coroutine batches are refused. Ordering of independently scheduled work can still vary.

A cached SDK model or HTTP response can arrive before callbacks from `session.say()`, even after its speech handle completes. When the exact response key appears later in the current turn, replay waits up to five seconds for the callbacks to consume the intervening journal entries in order. Missing or changed entries fail with HTTP 409. This does not make arbitrary background tasks deterministic.

In SDK bundles the compiler replaces detected os.open, write_text, write_bytes, path mkdir and positional exclusive open calls with a refusal at the point of use. This keeps optional debug and voice branches dormant. The guard runs before evaluating call arguments. No file is created by the replaced expression. Some unrelated methods with these names can also be refused. Use declared assets for supported reads. This analysis covers direct calls in bundled application modules and is not a sandbox. A failed turn cannot roll back an external write that already completed.


### Synchronous Requests in SDK projects

An SDK bundle importing `requests` supports sequential `requests.get(url, params=..., headers=..., timeout=...)` calls and `requests.post(url, json=...)` to the exact [signed action endpoint](actions.md). This includes calls made via `await asyncio.to_thread(requests.get, ...)`. The SDK extra installs Requests. Automatic Cloudflare selection uses the SDK container.

The adapter uses the same setup and turn journal as HTTPX. It returns buffered Requests responses with status, headers, content, JSON decoding and `raise_for_status()`. Keep responses under 100,000 bytes and use a positive numeric timeout. GET endpoints must be side-effect free. Protect stored state as private data. For a JSON object POST before session start, use the [signed setup endpoint](actions.md#opening-a-backend-record-before-session-start). It must deduplicate the operation even after the connection drops.

Session clients, file uploads, arbitrary writes, redirects and overlapping calls are unsupported. An attempted redirect fails the turn unless `allow_redirects=False` requests the raw response. In a Requests-enabled bundle, overlapping journaled HTTP calls fail with 409. Synchronous calls block their calling thread. The adapter does not replace networking inside third-party packages.

SDK builds also flag direct `.sip.create_sip_participant(...)` and `.sip.transfer_sip_participant(...)` calls, including calls on named clients. A text session can use another branch. Activating either operation rejects the turn with 409 before evaluating the call arguments.

### Buffered aiohttp clients

The SDK supports sequential `aiohttp.ClientSession` lookups with GET and JSON POST to the configured signed action endpoint or [pre-session setup endpoint](actions.md#opening-a-backend-record-before-session-start). Use `async with session.get(...)` or `await session.get(...)`. Responses expose status, headers, buffered text, bytes, JSON and HTTP error handling. JSON decoding checks the response content type by default. The adapter accepts numeric timeouts or a total-only `ClientTimeout`. It rejects non-action POSTs, redirects followed automatically, overlapping requests and unsupported transport options. Streaming downloads, cookie persistence, uploads and websocket sessions require other bindings. Installed library internals continue to use their own networking.

### Dormant I/O paths in mixed projects

Use `livetxt deploy worker.py --guard-io --plan` to inspect the SDK container route. Test locally with `livetxt dev worker.py --guard-io --simulate`. This option can accompany `--guard-realtime`. Use it only if the application's selected text path avoids AWS. A plain `import boto3` in bundled application source can load, but accessing a client or resource rejects the turn with HTTP 409, even inside an exception handler. No AWS client is created. An initializer that constructs an SQS client even when its queue is disabled will still fail. During setup before session start, this option also allows construction and closure of an inactive `api.LiveKitAPI` handle. Accessing a service on that handle refuses the entire turn with HTTP 409 even when the application catches the error. This option does not cover third-party imports or provide a sandbox.

Read-only built-in `open()` calls in bundled source are restricted to files supplied with `--asset`. Undeclared reads reject the turn with HTTP 409. Writes remain blocked. Additional container dependencies require one self-contained requirements manifest. Flatten local `-r` and `-c` includes with the project's dependency tooling before building.

### Mixed audio and text imports

The portable engine accepts Hume TTS and VoiceById, AssemblyAI STT, MiniMax TTS and the ElevenLabs pronunciation dictionary configuration as voice settings. Audio is elided. SDK simulation also accepts AWS and Baseten LLM constructors for scripted turns. Real text model plugins still require their dependencies. SDK startup reports an uncaught missing module as HTTP 503, with the module name in development. A name used only for type checking can stay unresolved in a dataclass. An annotation needed to validate a tool must still resolve at runtime.

For SDK templates, repeat `--asset support/prompts/nested/facts.md` for each file in the template tree. A dynamic `importlib.resources.files("support")` resolves to the package directory in the fresh child process when it contains declared assets. Nested templates can be loaded by path, including through a Jinja filesystem loader. Include every template dependency explicitly. The build does not copy surrounding directories.

### Voice timers in SDK workers

An SDK worker that schedules a long-running media timer can block task
completion at a text boundary. Use the repeatable option
`--omit-voice-timer __main__:monitor_playout` only after reviewing the
entire coroutine. For a helper use `module:Class.method`. The build checks
for one async function containing a reference to `sleep` and includes the
selection in the revision. This check cannot infer whether the function
performs business work.

The SDK cancels that entire coroutine when scheduled through the bundled
application's `asyncio.create_task`, before its body runs. Direct awaits,
other scheduling APIs and library tasks are outside this policy. Do not
select callbacks that also deliver events, modify data or perform cleanup.
Other tracked tasks still have to finish within the five-second drain window.

When tracked application tasks exceed the drain window, SDK development
responses include up to four module and coroutine names in `detail` when
available. Task names and arguments are excluded. Review each identified
coroutine before considering a timer exclusion. Production responses omit
this diagnostic.
