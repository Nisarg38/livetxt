# Text runtime limits

The supported unit is a completed text turn. The runtime snapshots the active agent's text ChatContext and instructions, cumulative session history and userdata. It never replays previous tool calls.

| Worker behavior | Outcome |
| --- | --- |
| Realtime or duplex model | Direct constructors and recognized literal voice IDs in `llm=` fail CLI preflight. The SDK adapter checks dynamic model strings, including with a host model factory. Choose a text LLM. No automatic provider substitution. |
| Microphone, media tracks, background audio, audio passed to speech, or images/audio in chat state | Detected live operations fail. Speech declarations alone are ignored with a text-mode warning. A live audio stream cannot be supplied to the API. |
| SIP dial, transfer, Twilio connector transfer, room control | Recognized calls are rejected. No phone numbers or call SIDs are invented. Application-specific phone operations made over HTTP are ordinary tool side effects. |
| Recording and egress | Explicit recording requests and recognized egress calls fail. Session startup disables recording. |
| Suspended AgentTask, running timer, open stream | An AgentTask can finish within a turn. An active AgentTask at the end of startup or a run returns 422 without state. Other waits for future input may time out. Background activity cannot survive the process. |
| SDK handles, database or service instances in userdata | Unsupported types return 422. A dataclass field with synchronous `serialize() -> bytes` and a `from_bytes` constructor can be rebound read-only. See below. |
| Local participant attributes | Changes are readable by the running agent for this turn. They do not propagate to RTC or the next request. |
| Private agent attributes, closures, changed tool lists, non-field dataclass attributes, or untyped nested Python objects | Outside the state contract. Values can reset or lose type information. Dynamic state belongs in typed userdata. A newly constructed callback is not a saved closure. |
| Room events, subscription and shutdown callbacks | Registration is possible for startup compatibility. Live room notifications and shutdown delivery are unavailable. |
| Constructor dependencies or setup mutations | The original entrypoint, prewarm and constructors run each turn. Repeated external writes must be deduplicated. A handoff to a class that cannot be re-created fails on restore. |

Preflight checks direct calls in the entrypoint. Dynamic imports, aliased factories, installed plugins and arbitrary Python are not statically verifiable. Treat an untested worker as unverified even if it starts. LiveTxt is not an execution sandbox. Run trusted code with least-privilege credentials. Normal model, tool, file and network operations run as written.

## What survives a handoff

The active agent's chat context and the cumulative `session.history` survive a restart independently. A specialist can read earlier messages and tool outputs through the session even if its own context starts empty. The signed state can therefore disclose messages and tool outputs from **all** agents to its holder. Keep it on a trusted backend. Only serialized SDK fields survive, including configuration records but excluding their in-memory tool objects. LiveTxt suppresses the active agent's `on_enter` during restore to avoid repeating a greeting. Hooks installed only there are lost. Code after `session.start()` runs again and can overwrite restored state.

A same-class handoff uses the entrypoint's fresh instance on resume. For a different class, LiveTxt reconstructs the agent with restored `userdata` and required keyword-compatible parameters taken from matching userdata fields. Other optional arguments revert to defaults. A matching field name does not establish that it was the original constructor argument. Use this path only if the constructor is reproducible from those values. Instance-specific tools, IDs or configuration can otherwise change without an error.

## Userdata references

On a cold turn, handlers may have captured a reference to a dictionary or list created by the entrypoint. LiveTxt updates plain dictionaries and lists in place, matching by key and index, including inside typed dataclass fields. It removes stale entries and preserves an explicit null in place of fresh defaults. If the new initializer shares one container between fields that require incompatible contents, the turn fails with 422. JSON cannot reconstruct arbitrary Python object identity, local variables, or closures. Use `session.userdata` as the source of truth.

## Read-only dependencies

An entrypoint may create an object such as a seeded catalog and put it in a userdata dataclass. LiveTxt compares its class and SHA-256 digest of its public serialized bytes before and after the turn, and again on resume. It retains the fresh instance and its callbacks. Only the fingerprint travels in caller state. Objects with exactly the keys `resource` and `sha256` and a 64-character hash are reserved for these fingerprints. A missing initializer fails on resume, including in loosely typed fields. The serializer must be deterministic, side-effect-free and cover every meaningful field. The digest cannot protect behavior omitted by the serializer. A different rebuild or a mutation detected at the turn boundary returns 422. The check provides no rollback for external writes.

## HTTP v1

The [frozen schema](v1-run.schema.json) describes requests, responses and errors. State version 1 is opaque to callers. Preserve the entire returned JSON object. Changing the file or signing key invalidates prior state. No migration or durable server-side conversation storage is provided. Earlier alpha snapshots without the cumulative history in `memory.chat_ctx` cannot supply it. Continuing one returns 422 and requires a new conversation.

The ASGI server accepts 2,000,000 body bytes and emits at most 1,500,000 bytes per successful result. A worker child has 90 seconds. Invalid input returns 400, bad bearer authentication 401, state or retry conflict 409, size limit 413, unsupported behavior 422, worker failure 500 or timeout 504. SDK tool errors handled in conversation appear as tool outputs with `error: true`. An HTTP error never advances caller state. A tool may already have committed a write.

For an exact retry across process loss, save responses on the caller side keyed by authenticated user, conversation and request ID. Verify the input still matches. De-duplicate external writes separately in the backend. The local HTTP response cache is bounded and ephemeral.
