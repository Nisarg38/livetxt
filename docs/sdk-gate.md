# SDK release evidence

**Gate open.** On 13 December 2026, both SDKs matched on 9 of 18 upstream examples (50%). Each passing example completed two turns. The separate three-turn upstream handoff demo matched on both versions. No hosted provider or live room is required for this comparison.

The fixture is the same [LiveKit Agents examples archive](https://codeload.github.com/livekit/agents/tar.gz/296f28b0198dea71211f9a5e5cb8187292ab896a) for both SDKs. The list is frozen in [gate.py](../tests/core/gate.py) and includes all 18 text candidates from the 29 entrypoints. Eleven media-only entrypoints were excluded before testing. A later discovery of a realtime or telephony dependency stays in the denominator. The current SDK was resolved from [PyPI](https://pypi.org/project/livekit-agents/1.9.2/).

| Unmodified example | 1.8.11 | 1.9.2 |
| --- | --- | --- |
| data_capture_sim | Timeout | Timeout |
| drive_thru | Background audio refused | Background audio refused |
| expressive_agent | Pass | Pass |
| frontdesk | FakeCalendar userdata | FakeCalendar userdata |
| healthcare | Warm transfer refused | Warm transfer refused |
| homepage | Pass | Pass |
| hotel_receptionist | Pass, policy lookup | Pass, policy lookup |
| inference | Pass | Pass |
| survey | Suspended AgentTask | Suspended AgentTask |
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

The full matrix ran at `5e559d1`. After tightening the checks for callable resources and missing initializers, we repeated the hotel case and supplemental handoff demo on both versions. Both matched again.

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

The 15 focused checks passed on both SDKs, including the separate private-access check. The optional provider-path test starts a loopback Responses API server, sends six SDK model requests over HTTP, and validates model selection, available tools, function outputs, follow-up speech and handoff. This is a protocol test with synthetic answers. Neither live inference nor microphone input is included.

## Container measurement

Measured at local revision `5e559d1` on Linux ARM64 with two CPUs, Python 3.12, SDK 1.8.11, network disabled, read-only filesystem and the generated Dockerfile. The offline worker called its counter tool once per request. The benchmark checks every response and the cumulative counter. It uses a warm ASGI server and a fresh Python SDK process per turn. No provider latency or Cloudflare scheduling is included.

| Metric | Result |
| --- | ---: |
| Docker launch to healthy, local image | 1,025 ms |
| Server process launch to healthy | 575 ms |
| First turn after health | 2,386 ms |
| Warm p50, turns 2–20 | 2,297 ms |
| Warm p95, turns 2–20 | 2,398 ms |
| Peak sampled aggregate RSS | 563,620 KiB |

RSS sums the server and its children every 10 ms, excluding the benchmark driver. Shared pages may count twice. Percentiles use nearest rank, so p95 of 19 samples is the maximum. Signed state sizes in compact JSON bytes, in turn order, were

```text
2229 2957 3815 4671 5528 6383 7239 8097 8952 9813
10673 11529 12383 13240 14098 14955 15813 16670 17526 18383
```

Run `python tests/core/bench.py livetxt-sdk:local` after the README Docker build. Measurements are a single local run.

## Size

Physical lines including comments and blank lines, measured with `wc -l src/livetxt/core/*.py src/livetxt/{cli,__init__}.py`. The library and state logic occupy 463 lines, SDK compatibility 293, ASGI 84, CLI and Cloudflare packaging 252. Total 1,092 lines, including embedded edge JavaScript. Tests, examples and legacy implementations are excluded.
