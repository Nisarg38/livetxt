# SDK release evidence

**Gate open.** On 13 December 2026, both SDKs matched on 9 of 18 upstream examples (50%). Each passing example completed two turns. The separate three-turn upstream handoff demo matched on both versions. No hosted provider or live room is required for this comparison.

The fixture is the same [LiveKit Agents examples archive](https://codeload.github.com/livekit/agents/tar.gz/296f28b0198dea71211f9a5e5cb8187292ab896a) for both SDKs. The list is frozen in [gate.py](../tests/core/gate.py) and includes all 18 text candidates from the 29 entrypoints. Eleven media-only entrypoints were excluded before testing. A later discovery of a realtime or telephony dependency stays in the denominator. The current SDK was resolved from [PyPI](https://pypi.org/project/livekit-agents/1.9.2/).

| Unmodified example | 1.8.11 | 1.9.2 |
| --- | --- | --- |
| data_capture_sim | Suspended GetNameTask | Suspended GetNameTask |
| drive_thru | Background audio refused | Background audio refused |
| expressive_agent | Pass | Pass |
| frontdesk | FakeCalendar userdata | FakeCalendar userdata |
| healthcare | Warm transfer refused | Warm transfer refused |
| homepage | Pass | Pass |
| hotel_receptionist | Pass, policy lookup | Pass, policy lookup |
| inference | Pass | Pass |
| survey | Suspended IntroTask | Suspended IntroTask |
| voice_agents/basic_agent | Pass | Pass |
| voice_agents/gpt_live_decisions | Realtime refused | Realtime refused |
| voice_agents/llamaindex-rag/chat_engine | Pass | Pass |
| voice_agents/llamaindex-rag/query_engine | Pass | Pass |
| voice_agents/llamaindex-rag/retrieval | Pass | Pass |
| voice_agents/mcp/mcp-agent | Pass | Pass |
| voice_agents/otel_trace | Realtime refused | Realtime refused |
| warm-transfer/twilio_connector_warm_transfer | Phone transfer unavailable | Phone transfer unavailable |
| warm-transfer/warm_transfer | Phone transfer unavailable | Phone transfer unavailable |
| **Matched** | **9/18** | **9/18** |
| Additional state_tracking example | Pass | Pass |

The harness verifies archive SHA-256 before extraction and rechecks all 83 Python files afterward. A fresh interpreter handles each candidate turn. An independent host runs one continuous SDK session per comparison. We compare ordered messages, tool calls and parsed arguments, outputs and error flags, handoffs, active class, projected userdata, and text history. Generated IDs, timestamps, SDK config updates and metrics are excluded. We also check same-ID responses with returned state, changed retries and cross-user state rejection. Two concurrent basic-agent conversations have separate continuous references. HTTP tests separately exercise simultaneous same-ID submissions, a restarted ASGI server, a cross-class handoff and tool errors.

The full runs began with the suspended-task guard in the runner. During those runs the guard moved into the SDK adapter and gained a check inside `start()`. Both affected workflows were tested again separately on both versions after that change. The complete focused suite, wheel, Docker image, authenticated container smoke test and Wrangler dry run used the final runtime at `d4f8bce`.

For each call to the scripted SDK model, the harness also compares the normalized input chat history, sorted tool names and tool choice. It records these before the call so later mutations cannot change the comparison. Paths with custom model nodes may bypass that model. This comparison does not inspect provider-specific serialization or full tool schemas.

The continuous SDK starts a `GetNameTask` inside a tool in data capture and an `IntroTask` during survey startup. Both still need another user message at the boundary. The gate checks the active task on the reference and runs the original files through public `run_turn`. Both calls return 422. Neither counts as a match. Focused tests check that a nested task completed within the turn returns its result and that the suspended case makes no follow-up call on process exit.

The front-desk worker builds a randomized calendar and an object tied to its job context. The calendar has no serialization contract. Recreating it for each turn could change offered appointments, so the first attempted snapshot fails explicitly.

For the hotel workflow the gate checks the full cancellation policy text against the supplied Markdown. The continuous reference and each cold worker independently hash the database's public serialized bytes. The hashes must match across engines and both turns. This proves a read-only policy lookup with a stable seeded database. It does not cover durable database mutations.

A pass is scoped to this scripted path. It does not cover every branch, the exact prompt on the inference wire, live speech or provider quality. Blocked candidates can fail before the reference is invoked. The RAG cases use local test embeddings and test inference. MCP runs the example's local SSE server with MCP 1.x alongside the SDK's MCP 2.x client. After installing the missing 1.9.2 test dependencies, both full runs produced identical classifications and exited 1 as designed. Both warm-transfer scripts originally returned failed tool outputs. Direct transfer constructors now fail preflight, including the optional transfer in healthcare. Before that preflight check, healthcare also failed to serialize its FakeDatabase.

## Reproduce

Use a separate Python 3.12 virtual environment for each VERSION. Supply the pinned archive and the example file from the README. Keep external network access disabled during testing. The unmodified MCP server binds a local test port.

```sh
VERSION=1.8.11  # repeat with 1.9.2
python -m pip install -e '.[corpus]' "livekit-agents[mcp]==$VERSION" "livekit-plugins-openai==$VERSION" 'mcp==2.3.0' uvicorn packaging httpx pytest jsonschema
python -m pip install --target .livetxt/mcp-server 'mcp==1.30.0' uvicorn
export MCP_SERVER_LIB="$PWD/.livetxt/mcp-server"
export LIVETXT_STATE_EXAMPLE="$PWD/state_tracking.py"
python -m pytest -q tests/core
python tests/core/gate.py agents-1.8.11.tar.gz
```

The gate exits nonzero if any selected example fails. Append path substrings to select a subset. The source hash for the supplemental example is checked separately.

## Fresh-install and request checks

A local clone of `5e559d1` installed with `python -m pip install .` into a new Python 3.12 virtual environment with a clean environment and home directory. It selected SDK 1.9.2. The unchanged, pre-downloaded file with the README pin was supplied locally. The demo ran through the public `run_turn` function with an explicit local model factory. All three deterministic turns completed, including the tool call, same-class handoff and rapport check. This does not verify a public clone or download. The public repository has not been updated by this local work.

The 18 focused checks passed on both SDKs, including the separate private-access check. The optional provider-path test starts a loopback Responses API server, sends six SDK model requests over HTTP, and validates model selection, available tools, function outputs, follow-up speech and handoff. This is a protocol test with synthetic answers. Neither live inference nor microphone input is included.

## Container measurement

Measured at local revision `d4f8bce` on Linux ARM64 with two CPUs, Python 3.12, SDK 1.8.11, network disabled, read-only filesystem and the generated Dockerfile. The offline worker called its counter tool once per request. The benchmark checks every response and the cumulative counter. It uses a warm ASGI server and a fresh Python SDK process per turn. No provider latency or Cloudflare scheduling is included.

| Metric | Result |
| --- | ---: |
| Docker launch to healthy, local image | 1,096 ms |
| Server process launch to healthy | 629 ms |
| First turn after health | 2,439 ms |
| Warm p50, turns 2–20 | 2,337 ms |
| Warm p95, turns 2–20 | 2,431 ms |
| Peak sampled aggregate RSS | 563,308 KiB |

RSS sums the server and its children every 10 ms, excluding the benchmark driver. Shared pages may count twice. Percentiles use nearest rank, so p95 of 19 samples is the maximum. Signed state sizes in compact JSON bytes, in turn order, were

```text
2227 2953 3809 4660 5517 6370 7225 8083 8939 9802
10659 11518 12377 13236 14090 14945 15803 16658 17517 18375
```

Run `python tests/core/bench.py livetxt-sdk:local` after the README Docker build. Measurements are a single local run.

## Size

Physical lines including comments and blank lines, measured with `wc -l src/livetxt/core/*.py src/livetxt/{cli,__init__}.py`. The library and state logic occupy 461 lines, SDK compatibility 309, ASGI 84, CLI and Cloudflare packaging 252. Total 1,106 lines, including embedded edge JavaScript. Tests, examples and legacy implementations are excluded.
