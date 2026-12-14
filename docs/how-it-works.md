# How LiveTxt works

This page explains what happens on every text turn, where state lives, how retries stay safe and why the design looks the way it does. For commands and flags, see the [CLI and HTTP reference](cli.md). For exact behavior at the edges, see [Limits](limits.md).

## The one idea

A LiveKit voice agent assumes one long-lived Python process per conversation. LiveTxt replaces that assumption with a pure function:

```
turn(worker.py, previous_state, message)  →  (replies, events, next_state)
```

Each turn runs **the real `livekit-agents` SDK** in a **brand-new Python process**, which exits when the turn ends. Everything needed for the next turn goes into `next_state`. Your backend keeps it next to the conversation, the same way it would keep chat history.

Three properties follow:

- **No idle cost.** Nothing runs between messages, whether the reply comes a second or a week later.
- **No shared memory between users.** Conversations are isolated at the OS process level, without global monkey patches.
- **Restarts are harmless.** Any server can handle any turn, so a container can restart between two messages and the conversation continues.

## Life of a turn

```
┌──────────────┐   POST /v1/run                         ┌────────────────────────────────────────┐
│ your backend │ ─────────────────────────────────────▶ │ LiveTxt server (ASGI, long-lived)      │
│              │  {conversation, id, input,            │  1. check bearer token                 │
│  stores      │   from, to, metadata, state}          │  2. verify HMAC on state               │
│  state per   │                                       │  3. dedupe: same id + same request?    │
│  conversation│                                       │     → return cached result             │
│              │                                       │  4. spawn a child process ─────────┐   │
│              │                                       └────────────────────────────────────┼───┘
│              │                                                                            ▼
│              │                                       ┌────────────────────────────────────────┐
│              │                                       │ child: fresh Python + real SDK         │
│              │                                       │  a. LIVETXT_CHANNEL=text               │
│              │                                       │  b. run worker.py as __main__          │
│              │                                       │     (capture cli.run_app → entrypoint) │
│              │                                       │  c. prewarm + entrypoint run again     │
│              │                                       │     with a virtual JobContext          │
│              │                                       │  d. AgentSession.start(room=None)      │
│              │                                       │     restore active agent, instructions,│
│              │                                       │     chat context, history, userdata    │
│              │                                       │  e. await session.run(user_input=...)  │
│              │                                       │     → real LLM, tools, handoffs        │
│              │                                       │  f. snapshot → stdout, exit            │
│              │                                       └────────────────────────────────────────┘
│              │  {messages, events, state}            ┌────────────────────────────────────────┐
│              │ ◀──────────────────────────────────── │ server signs next state, returns it    │
└──────────────┘                                       └────────────────────────────────────────┘
```

Only the parent server holds the signing key. The child never signs anything. It cannot forge state for another conversation.

## The virtual room

Real workers call LiveKit room APIs during setup. LiveTxt supplies lightweight text-only versions so that setup code runs unchanged:

| Worker code | What it gets on text |
| --- | --- |
| `await ctx.connect()` | Returns immediately. No RTC connection is made. |
| `await ctx.wait_for_participant()` | A virtual participant for the sender |
| `participant.identity` | The request's `from` value or the conversation ID |
| `participant.kind` | `PARTICIPANT_KIND_STANDARD` for the text sender |
| `ctx.room.local_participant.kind` | `PARTICIPANT_KIND_AGENT` |
| `ctx.room.metadata` | The request's `metadata`, as a JSON string |
| `ctx.proc.userdata` | Whatever `prewarm_fnc` stored |
| `ctx.job.id` | The request `id`. Also available as `livetxt.request_id()` and `LIVETXT_REQUEST_ID`. |
| `session.say("...")` | An outgoing text message |
| `session.generate_reply()` | Runs inference. The reply becomes an outgoing message. |

A phone-only entrypoint that requires a SIP caller needs a text path. Branch on `LIVETXT_CHANNEL == "text"` before SIP validation, resolve the tenant through your authenticated backend and reuse the same agent and tools. The virtual sender has no SIP attributes. Never treat a supplied phone number as proof of identity. The room SID stays empty, no call SID is made up and participant RPC raises a live-room error.

For clients needed during inference, [open an async context for the turn](cli.md#keep-an-async-client-open-through-tool-calls). The entrypoint can return while the SDK still has tools to execute.

## What goes into state

The state object is **signed JSON**. Treat it as opaque, but it contains:

- **The active agent**: its class, constructor binding, instructions and selected tools
- **The agent's chat context and the cumulative session history**, both restored exactly, without regenerating instructions
- **Typed `session.userdata`**, including dataclasses and Pydantic models, with key order and exact number types preserved
- **A request index** that maps each past request ID to its result checksum, so a delayed duplicate can be recognized
- **Bindings**: a digest of the entrypoint file and the conversation identity. State from another worker version or another conversation is rejected.

State grows with the conversation. For the demo worker, it grows by about 1 KB per turn, reaching about 25 KB after 20 turns.

**The state is signed but not encrypted.** Keep it on your server. Never send it to the end user's device.

## Retries and duplicates

Messaging providers retry webhooks, and networks drop responses. LiveTxt handles these cases as follows:

| Situation | Result |
| --- | --- |
| Same `id`, same request and same `state` | Same response. Cached results come back in milliseconds, and after a restart the turn is rebuilt from the state. |
| Same `id` with a **different** input | `409 Conflict` |
| An old `id` sent with the **latest** state | The original reply, with the state left at its current position |
| Two identical requests at the same moment | Collapsed into one execution |

LiveTxt **does not** undo side effects. If a tool writes to your database and the turn then fails, the write has happened. Make write tools idempotent by keying them on `livetxt.request_id()`. Serialize turns per conversation in your backend. [`examples/durable_caller.py`](../examples/durable_caller.py) is a complete reference caller backed by SQLite.

## Voice and text in one codebase

The same file keeps working with `python worker.py console` or `lk agent console` for voice. On text:

- **STT, TTS, VAD and turn detection are not started.** Plugins can be constructed, but they never receive audio.
- **Turn boundaries replace voice activity detection.** One HTTP request is one user turn.
- **Realtime and speech-to-speech models are refused.** Use a text LLM, such as the OpenAI Chat or Responses plugin or LiveKit Inference text models. LiveTxt never swaps models silently.
- **Voice-only side effects are refused.** These include call transfers, SIP dialing, background audio and recording. The turn returns `422` even if the worker catches the exception. LiveTxt never claims that a call was transferred.

When an agent needs different behavior on text, it can read `LIVETXT_CHANNEL == "text"` for small branches only. A [text policy](cli.md#text-policy) can also hide voice-only tools from the model and optionally turn them into an `escalation` event for your backend.

### The one thing that can't be stateless

LiveKit's `AgentTask` lets a tool `await` a sub-conversation, such as "collect the email, confirm it, then return". On voice, that Python coroutine stays suspended in memory between user utterances. On text, the process exits after each turn. **No framework can save a suspended Python coroutine to JSON.**

LiveTxt detects this case and returns `422` before saving partial state. To support these flows, `livetxt fix` migrates them into **shared handoffs plus typed `userdata`**. The migrated version works on both voice and text from one set of `Agent` classes and is verified against the original voice behavior. The [SDK proposal](upstream.md) describes the SDK changes that would make this unnecessary.

## Optional pre-warmed workers

A cold Python process that imports the LiveKit SDK takes about 2.4 seconds before the LLM call starts. Setting `LIVETXT_WARM_WORKERS=1` or `2` keeps that many processes ready, with the SDK already imported but no user code loaded. Each process serves **exactly one turn** and then exits, so isolation is unchanged. With a few seconds between messages, overhead drops to about 90 ms. Under sustained back-to-back load, the reserve runs empty and requests fall back to cold processes. The option is off by default because it roughly doubles memory use. See [Results](results.md#latency-and-memory).

## Deployment shapes

```
Docker (default)                         Cloudflare (dry run only)
────────────────                         ─────────────────────────
 any HTTP caller                          any HTTP caller
       │                                        │
       ▼                                        ▼
 ┌─────────────────────┐                  ┌──────────────────────┐
 │ container            │                  │ Worker (edge, JS)    │  bearer check
 │  LiveTxt server      │                  │                      │
 │  + per-turn children │                  └─────────┬────────────┘
 └─────────────────────┘                            ▼
                                          ┌──────────────────────┐
                                          │ Durable Object       │  starts/probes container
                                          └─────────┬────────────┘
                                                    ▼
                                          ┌──────────────────────┐
                                          │ Cloudflare Container │  same image as Docker
                                          └──────────────────────┘
```

The container is read-only with `/tmp` as tmpfs, runs as non-root and contains only your worker's Python files and declared dependencies. LiveTxt never retries a POST after forwarding it. A lost connection returns `503` with the message "Turn outcome unknown. Retry with the same request ID."

## Why this design

The project started with a different goal. That history explains the current design.

**Attempt 1: reimplement LiveKit inside a Cloudflare Worker.** The original aim was `livetxt deploy worker.py` straight onto Cloudflare's Python Workers (Pyodide). The real SDK can't run there. It depends on native RTC and audio libraries, needs about 350 MB on disk and measured a first-turn peak RSS of about 280 MB. A Worker isolate has 128 MB shared across concurrent requests and a one-second startup limit. So we built a **portable engine**, a lightweight reimplementation of the LiveKit Agents API, with snapshot and replay to resume suspended tasks.

That engine worked for many agents. But every SDK feature had to be reimplemented and re-verified, and behavior drifted from the real SDK in subtle ways. Replay meant that tools could run more than once, which needed a receipts layer to stay safe. The complexity kept growing, and real application scenarios stalled.

**Decision (13 December 2026): run the real SDK, stateless.** We changed the core to the actual `livekit-agents` package, run roomless with state in and state out. A tool's behavior is now the same on text and voice because the same code runs it. The price is that the SDK needs a real CPython. Docker is therefore the default target, and Cloudflare is reached through **Cloudflare Containers** behind a small edge Worker.

The portable engine, replay, receipts and the offline Relay simulator still exist in a source checkout as [optional legacy engines](legacy.md). They are not part of the shipped package.

**What we deliberately did not build:**

- A required gateway, Redis or session store. Your backend already has a database.
- A process per user, or any persistent session
- Global monkey patches shared between users. Every adaptation is process-local and lives in [`compat.py`](../src/livetxt/core/compat.py).
- Sleeps, fake success or hand-written fixture replies posing as compatibility

## Where the workarounds live

The core package is about 3,500 lines in [`src/livetxt/core`](../src/livetxt/core):

| File | Role |
| --- | --- |
| `cli.py` | `dev`, `deploy`, `package`, `check` and `fix`. Generates the Dockerfile and Cloudflare edge. |
| `http.py` | ASGI server: auth, size limits, SSE and the `/v1/run` and `/health` routes |
| `api.py` | `run_turn`: validates and signs state, caches retries and runs the child |
| `runner.py` | Child process entry. Loads the worker as `__main__`. |
| `compat.py` | Process-local SDK adapters: virtual room, roomless start, restore and media refusal |
| `state.py` | Snapshot and restore of agents, chat context and userdata |
| `policy.py` | Preflight checks and text policies (omit, guidance, escalate) |
| `check.py` | Static analysis behind `livetxt check` (LT001–LT203) |
| `fix.py` | `livetxt fix` migration driver and verifier |
| `pool.py` | Optional pre-warmed one-shot worker reserve |
| `chat.py` | `livetxt chat` terminal client |

Every place that touches a private SDK attribute is listed, with its reason, in the [SDK proposal](upstream.md#current-integration-points). Each entry also names the public SDK change that would remove it.
