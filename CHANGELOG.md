# Changelog

## Unreleased

- Add `--guard-realtime` for SDK workers that already select between text and realtime model helpers. Keep the default preflight refusal. Forward the selected MCP service mapping to local Cloudflare container development.

- Support SDK Requests lookups and signed JSON actions, including calls through `asyncio.to_thread`. Preserve optional local imports and refuse aliased SIP calls on activation.
- Abort mapped MCP turns when the application fails to receive or validate a tool result. Limit compact MCP receipts to 96,000 bytes before commit.

- Add `--mcp-http MODULE` for SDK agents whose raw Python MCP client can use an equivalent caller-managed stateless HTTP service. Keep the generated container entrypoint readable by the runtime user under restrictive build permissions.

- Add optional business keys for caller-owned HTTP and MCP receipts across message IDs. Exercise original raw MCP tool validation with a local SDK service adapter.

- Replay local GET fixtures, UUIDs and clock readings for raw MCP children during SDK simulation with `--stdio-read`.

- Add an opt-in SDK SQLite database for private conversation memory, signed transfer from closed sessions, and replay checks at each turn.
- Preserve dates and UUIDs in structured userdata and replay random choices from JSON-compatible sequences. Report unused scripted model responses and fail mismatched CLI test scenarios.
- Match LiveKit's strict OpenAI tool schemas for required scalar inputs and preserve field order when sending model requests.

- Apply per-reply tool lists, preserve delegated model tool choice and expose mixed text and tool responses to streaming clients.
- Match LiveKit 1.8.11 tool output formatting and mark unsupported raw object returns as tool errors. This changes the text sent to the model and the tool event payload.
- Await SDK handoffs after moderation stops a reply. Route direct SDK model calls through the configured simulation or compatible provider and support scripted batches.
- Add chat history operations, HTTP HEAD and exception types, Worker environment membership tests and keyword arguments to `os.getenv`.
- Extend optional Relay SDK comparisons to packaged applications, registered job functions, moderation speech, Pydantic userdata and the official basic agent. Bound generated scenarios without truncating the original cases.

- Keep SDK voice denials, response size limits and HTTP timeouts fatal when they occur inside a tool. Flag direct `http.client` calls as replay risks.
- Separate greeting tool effects from entrypoint setup, isolate private task calls during retrieval, and preserve speech order across handoffs.
- Support session-wide tools, bound and renamed functions, `NOT_GIVEN` agent defaults, raw object arguments, chat objects in snapshots and JSON views of Pydantic userdata.
- Read named Worker bindings per request and add repeatable `--env NAME` forwarding for Docker and Cloudflare Containers.
- Add optional Relay checks for cold turns, replay and retries. Keep SDK comparisons and generated scenarios opt-in.

- Restore committed userdata after entrypoint setup. Delay tool-requested agent changes until the current reply finishes and keep task follow-up replies.
- Honor explicit generation context and tool choice, handle multiple tool calls in order and recover from malformed arguments or tool HTTP status errors.
- Support streamed text in speech handles, package entrypoint re-exports, form requests, additional chat context operations and SDK import paths.
- Reject blank channel addresses and identifiers, omit unrelated webhook fields from replay and block end-call attempts through both SDK import paths.

- Deliver unawaited SDK greetings and moderation speech within the originating turn. Keep retrieval edits scoped to one generation and return nested task dialogue to its parent.
- Resolve forward-referenced dataclasses in the application module, including imported schemas.
- Recover from tool exceptions, report SDK provider failures as upstream errors and stop generating after immediate shutdown.
- Preserve tuple mapping keys, support response bytes and headers, replay post-start setup HTTP and normalize inherited metadata for retries.

- Restore tools by their Python binding and choose replay for dynamic bindings. Preserve dataclass extras, enum keys and participant attributes.
- Copy task and handoff histories, preserve tool call pairs and isolate discarded turn edits.
- Recover from invalid model tool requests and request text after the tool budget or a handoff.
- Adapt SDK task model and voice options, order transient speech and include tool arguments and call IDs in events.
- Check aliased imports, reject missing channel senders and improve HTTP, Lambda and form handling.

- Respect SDK turn hooks, recoverable tool errors, ephemeral speech and tool-initiated shutdown.
- Isolate active model contexts, keep handoff replies and preserve retrieval edits.
- Restore additional application state, journal supported random draws and verify SDK tool names during replay.
- Commit cancellation IDs, preserve setup metadata and validate signed state before opening a Worker stream.
- Separate Python engine artifacts and remove the SDK dependency from portable container images.
- Existing alpha states require a new conversation after upgrading.

## 2.0.0a1

This alpha replaces the 0.x library with a CLI and a versioned text HTTP API. The previous `execute_job()` and gateway integration are no longer part of the package. Existing voice entrypoints can stay in place. Start with `livetxt check worker.py` and follow the [migration notes](README.md#moving-from-0x).

- Build a direct Python Worker or run CPython locally, in Docker, on Lambda or in Cloudflare Containers.
- Pass signed state between requests with snapshot restoration, bounded replay and duplicate detection.
- Exercise agents through an offline transcript, the playground or an OpenAI-compatible model.
- Adopt the [PolyForm Noncommercial License 1.0.0](LICENSE) for original LiveTxt code going forward. Earlier revisions retain their original terms.

## Previous releases

## [0.0.2] - 2025-10-29

### Added
- `uv.lock` file for reproducible dependency management
- Improved README with better development setup instructions
- Better error handling in HTTP server

### Changed
- Updated documentation to remove references to non-existent files
- Improved code quality with ruff linting fixes
- Better import ordering across codebase

### Fixed
- Fixed linting issues (E402, W293, B904, SIM102)
- Fixed exception handling to include proper error chaining
- Consolidated nested if statements for cleaner code

## [0.0.1] - 2025-10-26

### Added
- Initial release
- Core `execute_job()` functionality
- HTTP worker with auto-loading
- Multi-turn conversation support
- Text-only agent execution
- Comprehensive test suite
- Example agents (weather, smart-home, customer-support, drive-thru)
