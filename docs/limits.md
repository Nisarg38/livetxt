# Text runtime limits

The supported unit is a completed text turn. The runtime snapshots the active agent's text ChatContext and instructions, cumulative session history and userdata. It never replays previous tool calls.

| Worker behavior | Outcome |
| --- | --- |
| Realtime or duplex model | Recognized voice IDs in `llm=` and direct constructors fail CLI preflight, with the [secondary agent exception](#mixed-text-and-realtime-workers) below. The SDK adapter checks dynamic model strings, including with a host model factory. Choose a text LLM. No automatic provider substitution. |
| Microphone, media tracks, background audio, audio passed to speech, or images/audio in chat state | Constructing an SDK background player, attaching an audio or video device to the session, or supplying audio to `say` fails the turn with 422 even if the worker catches the exception. A background player allocates an RTC source at construction. Leave audio unset or use `agents.NOT_GIVEN` for text. Speech configuration alone is ignored with a text-mode warning. |
| SIP dial, transfer, Twilio connector transfer, room control | Recognized calls are rejected. No phone numbers or call SIDs are invented. Application-specific phone operations made over HTTP are ordinary tool side effects. |
| Recording and egress | Explicit recording requests and recognized egress calls fail. Session startup disables recording. |
| Suspended AgentTask, running timer, open stream | An AgentTask can finish within a turn. An active AgentTask at the end of startup or a run returns 422 without state. This includes tasks launched by an entrypoint reply after `start()`. Tool effects before the pause may already have committed. Other waits for future input may time out. Background activity cannot survive the process. |
| SDK handles, database or service instances in userdata | Unsupported types return 422. A dataclass field with synchronous `serialize() -> bytes` and a `from_bytes` constructor can be rebound read-only. See below. |
| Local participant attributes | Changes are readable by the running agent for this turn. They do not propagate to RTC or the next request. |
| Private agent attributes, closures, non-field dataclass attributes, or untyped nested Python objects | Outside the default state contract. Values can reset or lose type information. Dynamic state belongs in typed userdata. A newly constructed callback is not a saved closure. |
| Participant RPC | Calling `perform_rpc` raises a live-room error. Workers that catch it can continue without delivering UI updates. |
| Room events, subscription and shutdown callbacks | Registration is possible for startup compatibility. Live room notifications and shutdown delivery are unavailable. |
| Constructor dependencies or setup mutations | The original entrypoint, prewarm and constructors run each turn. Repeated external writes must be deduplicated. An unsupported handoff can fail at the turn boundary or on restore. |

Preflight checks direct calls in the entrypoint. Dynamic imports, aliased factories, installed plugins and arbitrary Python are not statically verifiable. Treat an untested worker as unverified even if it starts. LiveTxt is not an execution sandbox. Run trusted code with least-privilege credentials. Normal model, tool, file and network operations run as written.

## Mixed text and realtime workers

A worker can start with a text agent and contain a separate voice-only agent. The CLI names the realtime agent and warns that a transfer to it will fail. Selecting that agent returns 422 without next state, even if the SDK catches the tool exception. Keep the last successful state and provide a text model for the specialist before using that route. Earlier tool side effects are still possible.

This check recognizes a top-level `from livekit.plugins import openai`, direct `Agent` or `agents.Agent` subclasses, explicit `.start(agent=TextAgent(...))` calls and a different class whose constructor directly passes `llm=openai.realtime.RealtimeModel(...)` to `super().__init__`. Ambiguous starts retain the static refusal. Install the worker's OpenAI plugin even for the text path. The runtime blocks inherited SDK realtime and duplex constructors in the worker child, including import aliases. A custom constructor can run its own code before delegating to the SDK. SDK voice model instances detected during session startup or agent activation also fail. LiveTxt never swaps a realtime model for a text provider.

## What survives a handoff

The active agent's chat context and the cumulative `session.history` survive a restart independently. A specialist can read earlier messages and tool outputs through the session even if its own context starts empty. The signed state can therefore disclose messages and tool outputs from **all** agents to its holder. Keep it on a trusted backend. Only serialized SDK fields survive, including configuration records but excluding their in-memory tool objects. LiveTxt suppresses the active agent's `on_enter` during restore to avoid repeating a greeting. Hooks installed only there are lost. Code after `session.start()` runs again. See [entrypoint code after start](#entrypoint-code-after-start).

An unchanged entrypoint rebuilds the initial agent. A handoff to another instance, even one of the same class, requires an importable top-level class. LiveTxt records how to reconstruct its named arguments without storing arbitrary instance values. Each named parameter must have a corresponding public field in the instance dictionary. An optional `chat_ctx=None` can be omitted because the SDK chat context is restored separately. Use a value matching its default, the current job context, the complete `userdata` object under that name, or a matching dataclass or dictionary field in userdata. Scalars must have the same type and value. Mutable values must be shared by identity. For example, `Specialist(store=session.userdata.store)` can resume when the constructor sets `self.store = store`. A conflicting store value returns 422. Constructors must reproduce the same behavior across requests.

The signed state carries the agent ID and ordered top-level tool IDs. Duplicate tool IDs are unsupported. A worker can remove or reorder constructor tools with `update_tools`. Rebuilding a different agent ID or missing a selected tool returns 422. Adding a tool without a declared factory, replacing a constructor tool or changing public scalar fields also returns 422. Keep counters in userdata.

For direct SDK function tools, the signed state includes a conversation-specific HMAC of the ordered tool schemas, flags and duplicate policies. A changed description or argument schema under an unchanged ID returns 422 before the next input reaches the model or tool. The fingerprint adds no raw schema to state. Older v1 states without this field acquire it on the next successful turn. The check excludes provider tools and members discovered inside toolsets.

At activation, LiveTxt records a conversation-specific HMAC of public instance fields whose values are plain strings, integers, finite floats, booleans or `None`. It checks the original values on turn completion and the reconstructed values before accepting the next input. A changed environment setting can therefore require a new conversation. The fingerprint does not add the field values themselves to state. Instructions, history and userdata remain visible. The single-turn worker receives a derived configuration key, never the parent state signing key.

The default check also fingerprints public fields that are plain lists, dictionaries or tuples. It includes their contents, iteration order and shared references. For example, appending an item to a new list stored only on `self.cart` fails the turn with 422. If `self.cart` refers to `session.userdata.cart`, the check tracks that reference and the items travel in userdata. This works through nested containers. Opaque elements outside userdata require an agent codec. States issued before this check for agents with public containers can require a new conversation.

When you supply both agent codec functions, they take responsibility for all agent containers. Decide explicitly what to save. The scalar, tool and constructor checks still run. Neither path can establish equivalence of same-ID tool implementations, nested toolsets, slot attributes, private fields, closures or arbitrary objects. For example, a private list kept only on `self._cart` can still silently lose data.

## Entrypoint code after start

On the first turn, assignments after `await session.start(...)` initialize the conversation normally. On resume, the entrypoint still runs to completion so it can register listeners. LiveTxt keeps a keyed fingerprint of the first startup’s top-level scalar fields on a dataclass or plain dictionary. When setup changes those fields back to exactly that set of defaults, LiveTxt restores the signed values in place before `session.run`. If any scalar differs from those defaults and the signed state changed during setup, the turn fails with 422. For example, setting `session.userdata.count = 10` after start initializes the counter once. If a tool raised it to 11, that tool sees 11 on the next turn.

During resume, replacing the restored userdata object or a nested list or dictionary, switching agents, calling `session.run` from setup, or leaving a different serialized history, instruction set or nested value returns 422 without new state. The check covers the restored active agent. A separate, unused initial instance may still be constructed by the entrypoint on a handoff. The check covers the state LiveTxt carries. It cannot undo external writes, repair closure values captured during setup, or guard background tasks that outlive the entrypoint. Setup can observe intermediate values. Use the active session in callbacks and keep external writes idempotent.

## Userdata references

Handlers can retain references to records created by the entrypoint. During restoration, LiveTxt updates plain dictionaries, lists, nested dataclasses and Pydantic models in place. For example, a handler that captured `cart.lines[0]` before startup sees the quantity restored by the previous turn. Containers match by key and index. If your application reorders records, resolve the current record by its business ID within the handler. It removes stale entries and preserves an explicit null in place of fresh defaults. If the new initializer shares one container between fields that require incompatible contents, the turn fails with 422. JSON cannot reconstruct arbitrary Python object identity, local variables, or closures. Use `session.userdata` as the source of truth.

With the default serializer, the signed chat state includes a keyed fingerprint of the userdata types, routine names and repeated references in the dataclass, Pydantic model, dictionary, list and tuple structure. LiveTxt checks it after restoring userdata and before starting the next session. For example, a newly added dataclass inside an untyped dictionary may restore as a plain dictionary. That resume fails with 422. Use a typed collection such as `list[Line]` in a dataclass or supply a codec. The fingerprint checks the shape rather than saved field values, which are checked separately. It does not inspect arbitrary class internals or captured variables. An older v1 envelope without this fingerprint gains it after a successful turn.

### Pydantic userdata

Use ordinary Pydantic v2 `BaseModel` fields that round-trip through JSON validation. LiveTxt validates a replacement record, then updates matching startup records and their lists or dictionaries in place. A callback holding a nested model and a specialist initialized from a userdata list can continue to share the original objects. The signed chat context also preserves `model_fields_set`. For example, assigning an explicit zero to a field whose default was already zero stays visible to `model_dump(exclude_unset=True)`.

The default path refuses populated model extras, excluded fields and masked `SecretStr` or `SecretBytes` values in the tracked structure. Keep secrets outside conversation data. Private attributes, cached properties, custom serializers and validator side effects are outside the restoration contract. Use a trusted codec when your model needs application-specific reconstruction. A state issued before model field tracking may fail its type fingerprint check with 422. Start a new conversation in that case.

## Read-only dependencies

An entrypoint may create an object such as a seeded catalog and put it in a userdata dataclass. LiveTxt compares its class and SHA-256 digest of its public serialized bytes before and after the turn, and again on resume. It retains the fresh instance and its callbacks. Only the fingerprint travels in caller state. Objects with exactly the keys `resource` and `sha256` and a 64-character hash are reserved for these fingerprints. A missing initializer fails on resume, including in loosely typed fields. The serializer must be deterministic, side-effect-free and cover every meaningful field. The digest cannot protect behavior omitted by the serializer. A different rebuild or a mutation detected at the turn boundary returns 422. The check provides no rollback for external writes.

## HTTP v1

The [frozen schema](v1-run.schema.json) describes requests, responses and errors. State version 1 is opaque to callers. Preserve the entire returned JSON object. Changing the file or signing key invalidates prior state. No migration or durable server-side conversation storage is provided. Earlier alpha snapshots without cumulative history or agent bindings in `memory.chat_ctx` cannot supply them. Continuing one returns 422 and requires a new conversation.

LiveTxt preserves Python dictionary insertion order in userdata and in data returned by an agent codec. The host sorts object keys when signing and sending state to a new process. The child saves the original positions of out-of-order keys in the signed chat context and restores them before handing data to the worker. Keep the entire state opaque. Older v1 responses without this information resume with their previous sorted-key behavior. They cannot recover an earlier insertion order.

A JavaScript caller can use ordinary `JSON.parse` and `JSON.stringify` on newly issued v1 state. Python distinguishes `0.0` from `0`, and JavaScript loses precision on large integers. Before signing, the SDK child marks affected values with paths inside the opaque chat context. It uses safe integer values or decimal strings on the wire. Only after the parent verifies the signature does the next child restore the exact Python values. Keep the entire state intact, including these paths. The encoding applies to returned state only. Send new IDs as strings and use strings for precise numeric identifiers in client-supplied metadata. A previously issued token already rounded by a client cannot be repaired.

Use compact UTF-8 JSON. The ASGI server accepts up to 2,000,000 bytes for an ordinary request. When returning signed state, the entire HTTP body may reach 3,500,000 bytes. Above the ordinary limit the server measures the request without `state` in compact UTF-8 JSON (at most 2,000,000 bytes) and the state separately in its canonical signing format (at most 1,500,000 bytes). The extra allowance requires a state object and signature verification still applies. This leaves room to send the same input with its returned state on a cold retry. A successful response, including messages and state, is limited to 1,500,000 bytes.

Use unique JSON field names, including inside nested objects. Duplicate fields make it ambiguous which input or signed state a caller supplied and return 400. Strings must encode as UTF-8. A request ID must be usable as an environment variable value, so it cannot contain a null character.

A worker child has 90 seconds. Invalid input returns 400, bad bearer authentication 401, state or retry conflict 409, size limit 413, unsupported behavior 422, worker failure 500 or timeout 504. Recoverable SDK errors allow the SDK to retry. An unrecoverable SDK error event fails the turn with 500 and no state, even if the model later emits text. SDK tool errors handled in conversation appear as tool outputs with `error: true`. An HTTP error never advances caller state. A tool may already have committed a write.

The generated Cloudflare Worker returns JSON errors and disables response caching. A missing or invalid binding, unavailable container or interrupted handoff to the container returns 503. The Worker only retries readiness probes. If the connection fails after a POST, the result may already exist. Keep the same request ID.

For an exact retry across process loss, save responses on the caller side keyed by authenticated user, conversation and request ID. Verify the input still matches. De-duplicate external writes separately in the backend. The local HTTP response cache is bounded and ephemeral.

## Delayed duplicates

An identical request with its returned state recovers the entire result. If the caller has since advanced the conversation, send the **latest** signed state. For an older ID, LiveTxt returns the original messages and events with the latest state unchanged. For example, retrying a counter increment after a specialist handoff returns the original count and leaves the specialist active. The returned `state.id` still identifies the newest turn.

Each new turn adds an index entry inside the signed chat context. It maps a keyed request ID digest to SDK item IDs and a checksum of the request and result. The server uses public `ChatContext.from_dict` to read those items from cumulative history. This does not execute the worker, model or tools. Changed requests or missing or modified results return 409. The normal response size cap applies even if the combination of an older result and newer state exceeds it. Index entries grow with the number of turns and items. Older v1 states remain readable, but only turns recorded with the index have delayed duplicate protection.

The server cannot discover requests absent from the supplied history after a restart. Sending stale state can create a branch. Serialize turns per conversation, reject stale updates in your backend and keep durable results for exact recovery.

## Caller-owned retries

The [standalone caller](../examples/durable_caller.py) scopes each conversation to an authenticated principal and serializes requests with a SQLite write transaction. Each conversation has its own file so unrelated users can proceed concurrently. The caller passes the latest committed state to `run_turn` and stores the complete successful response. A duplicate returns that response without advancing the conversation. Reusing its ID with changed text or metadata raises `TurnError(409)`. After a worker error the transaction rolls back.

The caller can recover a lost response after its transaction commits. If a tool commits a write before the caller commits, the worker can run again. Deduplicate those writes at the tool backend. The example holds a lock throughout inference, has a 120-second lock timeout and retains every full state, so storage can grow quadratically with conversation length. On POSIX, the example requires a private directory (0700) and creates files with mode 0600. The worker sees an opaque hash of principal and conversation as its conversation identifier. Use private local storage, a stable signing key and a separate directory for each deployment and trust boundary. The files contain plaintext conversation data. Authorize access before every call, including retries. For multiple hosts use a shared transactional backend with per-conversation locking and a retention policy.

One ASGI application runs at most two SDK children concurrently by default. Set `max_workers` on the ASGI factory to match available memory. Queueing adds to the 90-second child timeout. Concurrent duplicates that reach the same pending request share its outcome, including failures. A changed request with that ID returns 409. Only successful results remain cached after completion. Responses include `Cache-Control: no-store`.

The HTTP server's process-local cache holds at most 32 successes for 60 seconds. A retry with no `state` and one with `state: null` are equivalent. Cache entries are scoped by signing key, resolved worker path and conversation identity. If you supply a model factory, keep its path and implementation stable for the life of the deployment. A change of path on a cached request conflicts. The signed state covers the entrypoint source, not imported files or provider settings.

## Custom userdata

If a worker keeps a custom object in userdata, a trusted backend can provide a self-contained UTF-8 Python file with two synchronous functions. For example, for an existing counter object with an integer field, use

```python
def dump(data):
    return {"count": data.count}

def restore(data, saved):
    data.count = saved["count"]
```

Pass the file as `userdata_codec=path` to `run_turn` or `application`, or use `--userdata-codec path` with `dev`, `package` or `deploy`. The HTTP request cannot select a codec. The child executes the same source bytes that the parent bound to the signed state and cache. Even a comment change requires a new conversation. Package imports and dependency versions are outside the digest. The build copies only the named codec file alongside the normal worker bundle.

The codec takes responsibility for **all** userdata, including resources that the default serializer treats as immutable. Return a fresh JSON value from `dump`. Preserve existing objects and shared references in `restore`, mutate them in place and return None. Restoration must reproduce the signed JSON exactly. Invalid codecs and failed round trips return 422. A round trip cannot detect a field that `dump` omitted. Keep dictionary iteration order stable in both directions, including nested values. A codec that sorts an ordered cart during restore can change which item the next tool selects and will fail the round-trip check.

An optional pair of synchronous functions in the same codec file can preserve selected data on the active agent. Here the agent stores object references to entries in an existing `data.items` dictionary.

```python
def dump_agent(agent, data):
    return list(agent.offered)

def restore_agent(agent, data, saved):
    agent.offered.clear()
    agent.offered.update((key, data.items[key]) for key in saved)
```

Define both functions or omit both. The host first restores userdata, rebuilds the current agent and verifies its identity. It then calls `restore_agent` before SDK activation. Restore in place, return None and reproduce the signed JSON on the next dump. Mutations to the serialized userdata or public scalar settings during this step fail with 422. The existing constructor, tool and scalar checks still apply. Handle each possible active class explicitly. Suspended tasks, inactive agent instances and room handles remain outside this contract. See the [test-only front-desk codec](../tests/core/frontdesk_codec.py) for an example that rejects remote calendars.

The state is readable by its holder. Keep it in the authenticated backend. Never include credentials or sensitive records in a codec. Prefer opaque backend references for shared data. A codec runs as trusted worker code and cannot resume a coroutine, recreate a room or make a write idempotent.

### Rebuilding an added function tool

A trusted userdata codec can also provide a synchronous `build_tool(agent, tool_id)` function. Use an explicit list of supported IDs. Return a fresh SDK function tool built by the worker's own factory. The hook runs when saving a newly added tool and again on restore if that ID is absent. It must have no side effects. The runtime checks the tool ID, schema and duplicate policy before accepting the state and before the next input. Unknown IDs, schema drift and replacements of existing constructor tools are refused.

These checks cannot verify a closure's behavior or recover hidden values. Keep any required inputs in explicitly saved state. This hook does not resume a suspended task or intercept a tool call.

## Dormant transfer tools

The CLI and ASGI server reject recognized warm transfer calls upfront. A library test host can set `run_turn(..., defer_transfers=True)` to exercise text paths on a worker with a direct `WarmTransferTask` call inside a top-level asynchronous `@function_tool`. This narrow check requires unaliased imports from `livekit.agents.beta.workflows` and `livekit.agents.llm` and a plain decorator without arguments. Other recognized SIP operations remain blocked.

The SDK still sees and can select the tool. A completed call to a flagged tool or an attempted construction of the SDK transfer task fails the turn with 422 and no next state. **Tool code can already have run**, including external writes before the constructor. Use this option only for isolated tests with safe dependencies. It provides no pre-tool veto or rollback.

## Container dependencies

`livetxt package` and the `livetxt deploy` dry run generate a Python 3.12 build context. They pin LiveKit Agents 1.9.2 by default. Pass `--sdk 1.8.11` to select the second tested release. A self-contained `requirements.txt` beside the worker takes precedence over automatic dependency detection. Its contents go into the generated context, so keep credentials and references to unavailable local files out of it.

Without that file, the CLI reads the adjacent `pyproject.toml` and adds its standard `[project].dependencies` to the container requirements. It preserves extras and environment markers on individual requirements. It omits optional dependency groups, build-system packages, private settings and the project file itself. Dynamic dependency lists, direct URL requirements and declared dependencies with uv source overrides require an explicit `requirements.txt`. Supply one for workspace dependencies, custom indexes or lockfile-based installs too. No project build hook runs during packaging.

The local `dev` command uses your environment. Install the worker's dependencies there first. The dry run checks the deployment plan. Build the Docker image to verify package resolution, Python compatibility and imports.

## Offline task simulation

An editable checkout includes an experimental `livetxt legacy relay simulate` command. It can reconstruct a suspended task from scripted turns by re-executing previous tools. Keep this mode in isolated tests with disposable data. It cannot protect a real service against repeated effects. The CLI requires explicit `--replay-safe` confirmation. Neither the SDK library nor the HTTP endpoint accepts Relay state.

## Text policies and static checks

The child sets `LIVETXT_CHANNEL=text` before importing the worker. Keep voice as the default when the variable is absent. The checker understands explicit `if os.getenv("LIVETXT_CHANNEL") == "text":` and `!=` branches. It follows static imports below the worker directory and recognizes common task and opaque-field patterns. Dynamic imports, helper indirection, aliases and generated schemas need integration tests. A checker warning can describe a dormant path that a narrower scenario never uses.

Use `--text-policy policy.json` or the host's `text_policy=path` argument. The policy accepts an omit list of decorated function-tool IDs, optional guidance for plain or structured instructions and an optional escalation map. Configure it on the server. Changing it invalidates prior state. Omission filters top-level SDK tools, including later updates, before they reach the model. Do not rely on it to filter members of dynamic toolsets, authorize backend operations or constrain free-form model output. Avoid voice-only work in module initialization. Run check before enabling any policy. Unconfigured voice-only operations remain subject to the standard 422 refusal.

An optional `"escalate":{"phone":"support"}` requires `phone` in `omit`. It adds the session-wide, zero-argument `request_phone` text tool. A successful call adds an `escalation` event carrying `tool`, `destination` and `call_id`. A caller can queue follow-up after accepting the final result. Deduplicate by conversation, request ID and destination. No call or transfer is made. Reserve the generated tool name across the worker and avoid dynamic toolsets that could shadow it.

## Streaming POST /v1/run

Send the usual JSON request with `Accept: text/event-stream`. Each SSE frame has one JSON data line. A preview event represents a completed SDK message, handoff or tool event. It is tentative and may precede a failed turn. There is no token-level streaming. Persist only the single terminal result event, whose payload is the unchanged v1 JSON response. A retry may have no previews. Before streaming, failures use normal HTTP error statuses. After headers, an error event carries status and error with no state. Treat a disconnect before the terminal frame as an unknown outcome. Backend writes may already have happened.
