# Results

This page records what we tested, what passed and what didn't. Every number links to its raw data and reproduction steps. All runs used the real `livekit-agents` SDK, never a reimplementation, and were measured in December 2026.

## Summary

| Check | SDK 1.8.11 | SDK 1.9.2 |
| --- | :---: | :---: |
| Core test suite | 125 / 125 | 125 / 125 |
| Unmodified official LiveKit examples matching a continuous SDK session | **10 / 18** | **10 / 18** |
| Unexpected failures among those 18 | 0 | 0 |
| Extra unmodified handoff examples (`state_tracking`, `agent_transfer`) | 2 / 2 | 2 / 2 |
| Migrated `AgentTask` workflows, with voice and text parity | 2 / 2 | 2 / 2 |
| Docker build, restart mid-conversation and exact retry | Pass | Pass |
| Cloudflare Wrangler dry run | Pass | Pass |
| Fresh wheel install and request check | Pass | Pass |

## 1. Unmodified official examples

**Question:** if you take LiveKit's own example agents **without changing a line**, does LiveTxt give the same result as a normal, continuous LiveKit session?

**Method:** We took all 29 entrypoints from the pinned [LiveKit Agents examples](https://github.com/livekit/agents/tree/296f28b0198dea71211f9a5e5cb8187292ab896a/examples). We excluded 11 that only make sense with live media: avatars, browser playback, multi-user audio, echo, RTC statistics and telephony. For the remaining 18 text candidates, we ran each conversation twice. The reference run used one continuous SDK session. The LiveTxt run used a fresh process for each turn, with only the signed state carried over. Both runs used the same scripted model, and we compared every message, tool call, tool result and handoff. The comparison ran in network-disabled, read-only containers, and source files were hash-checked before and after.

| Outcome | Count | Examples |
| --- | ---: | --- |
| **Identical to the continuous session** | 10 | basic_agent, expressive_agent, homepage, hotel_receptionist, inference, three llamaindex-rag variants, mcp-agent, otel_trace |
| Clearly refused, which is correct | 4 | drive_thru (background audio), gpt_live_decisions (realtime model), warm_transfer and twilio_connector (phone transfer) |
| Compatibility gap, refused | 4 | data_capture_sim and survey (suspended `AgentTask`), frontdesk (calendar object in userdata), healthcare (transfer tool) |

A clear refusal still counts against the score. No example returned a silently different answer.

Details: [sdk-gate.md](sdk-gate.md) · raw data: [sdk-matrix.json](sdk-matrix.json)

## 2. Migrating the "impossible" ones

`data_capture_sim` and `frontdesk` fail because a tool `await`s a sub-task across messages. `livetxt fix` rewrites them into **one shared set of Agent classes and typed userdata** for both voice and text. The tests then check three things:

1. The **original** agent in a continuous voice loop, using synthesized speech, real Silero VAD and real SDK audio plumbing
2. The **migrated** agent in the same voice loop
3. The **migrated** agent over cold text turns, each in a new process

| Workflow | Cold text turns | What the test checks |
| --- | ---: | --- |
| data_capture_sim, name capture and confirmation | 4 | The confirmed name matches the original voice outcome, and the tool order and active agents match across channels |
| frontdesk, booking with email confirmation | 5 | The fake calendar contains the actual booking, so the test checks state rather than reply wording |

A further text check covers email, phone, address, date of birth and a **synthetic** card reference, with three cold turns each. It does not handle real payment data.

Details: [livekit-pitch.md § Diagnose and migrate](livekit-pitch.md#diagnose-and-migrate)

## 3. Real model: OpenAI

**Setup:** Docker, SDK 1.9.2 and OpenAI Responses (`gpt-6-luna`, `store=False`). We used two unmodified upstream workers, `agent_transfer.py` and `state_tracking.py`. The OpenAI API calls were the only network traffic. No room, microphone or SIP was involved.

| Metric | Result |
| --- | ---: |
| Live turns | 13 |
| Successful tool outputs | 18 |
| App container destroyed and recreated mid-conversation | 4 times |
| Retries with returned state that matched byte for byte | **13 / 13** |
| Median turn time, including the LLM | 4.95 s |
| Median retry time | 9 ms |

**What we learned:**

- **`agent_transfer` worked as intended.** It switched `ShortAgent → LongAgent → ShortAgent` and survived a container replacement between switches.
- **`state_tracking` restored state correctly, but the model sometimes made unwanted moves.** In one run, rapport was restored at 12 after a restart. The model then called `adjust_rapport` again without being asked, which took rapport to 7. With extra guidance, rapport stayed at 12, but the model called `return_to_main` three times in one turn.

State restoration was correct in every run, and the variation came from the model's choices. Retries protect against network failures. Backend validation is still needed to keep model choices in bounds.

Raw per-turn data: [openai-e2e.json](openai-e2e.json)

## 4. Real model: local Qwen3 (no cloud)

We ran Qwen3-1.7B (Q4_K_M) through llama.cpp on loopback, inside a network-disabled Docker namespace shared with the LiveTxt container, with the unmodified `state_tracking.py`. It called `adjust_rapport(delta=12)` and `return_to_main()` and handed off to a fresh NPC instance. Rapport was still 12 after a container restart, and all three signed retries matched. The first cold model request exceeded the SDK timeout, so the provider timeout was raised.

Details: [livekit-pitch.md § Live text LLM in Docker](livekit-pitch.md#live-text-llm-in-docker)

## Latency and memory

This benchmark used the deterministic shop worker in Docker with Python 3.12 on a shared two-core ARM host. Each row is one 20-turn run. It measures LiveTxt overhead only, with **no LLM time**.

| SDK | Pre-warmed workers | Pause between turns | p50 | p95 | Peak memory |
| --- | ---: | ---: | ---: | ---: | ---: |
| 1.9.2 | 0 (default) | 0 s | 2,401 ms | 2,767 ms | 154 MiB |
| 1.9.2 | 0 (default) | 3 s | 2,355 ms | 2,707 ms | 154 MiB |
| 1.9.2 | 2 | 0 s | 2,426 ms | 2,676 ms | 272 MiB |
| 1.9.2 | 2 | 3 s | **86 ms** | **99 ms** | 272 MiB |
| 1.8.11 | 0 (default) | 3 s | 2,546 ms | 2,838 ms | 152 MiB |
| 1.8.11 | 2 | 3 s | **93 ms** | **112 ms** | 269 MiB |

- **Most of the cold-turn cost is importing the SDK** in a fresh Python process.
- **Pre-warming helps conversational traffic.** With a few seconds between messages, it removes about 95% of the overhead.
- **Pre-warming doesn't help sustained load.** Back-to-back requests use up the reserve, and later turns run cold.
- **Pre-warming stays off by default** because it costs about 75% more memory and slower startup, and the main cost of a real turn is the LLM.

Raw per-turn data: [worker-pool.json](worker-pool.json) · method: [livekit-pitch.md § Optional startup experiment](livekit-pitch.md#optional-startup-experiment)

## What is not proven yet

- **No remote deployment.** Cloudflare is verified by a dry run and a local workerd-plus-Docker check only. Edge cold start, container scheduling and secrets in production are untested.
- **No real SMS or WhatsApp traffic.** Channel inputs are shaped like SMS (`from` and `to`), but no messages were sent.
- **8 of 18 upstream examples still don't run unchanged.** 4 are correct refusals of voice-only features, and 4 are gaps.
- **Lost responses with stale state.** If your backend loses a response *and* only has the older state, a retry re-runs the turn. Keep a durable response cache, as in [`examples/durable_caller.py`](../examples/durable_caller.py).
- **Single host, small concurrency.** Isolation was tested with a few simultaneous conversations, not under production load.

## Reproduce

Use one Python 3.12 virtual environment per SDK version.

```sh
VERSION=1.9.2   # or 1.8.11
pip install -e '.[corpus]' "livekit-agents[mcp]==$VERSION" "livekit-plugins-openai==$VERSION" \
  'mcp==2.3.0' uvicorn packaging httpx pytest jsonschema
python -m pytest -q tests/core                                       # core suite
python tests/core/gate.py agents-1.8.11.tar.gz > "gate-$VERSION.log"   # upstream comparison
python tests/core/matrix.py gate-1.8.11.log gate-1.9.2.log            # rebuild sdk-matrix.json
python tests/core/bench.py livetxt:local                             # latency (after livetxt deploy)
```

See [sdk-gate.md § Reproduce](sdk-gate.md#reproduce) for the archive download, MCP server setup and the environment variables the supplemental examples need.
