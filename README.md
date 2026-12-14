# LiveTxt

**Run your existing LiveKit voice agent as a stateless text API, without changing its code.**

You already have a LiveKit Agents worker in Python, with its own `Agent` classes, `@function_tool`s, handoffs and `session.userdata`. LiveTxt lets that same file answer **SMS, WhatsApp, web chat or any webhook**, one HTTP request at a time:

```
POST /v1/run   { message + previous state }  →  { replies + tool events + next state }
```

No LiveKit room, no running voice worker, no long-lived process per user. Your backend stores the state between turns, the same way it already stores chat history.

```sh
livetxt check  worker.py   # static compatibility checks
livetxt doctor worker.py   # inspect dependencies and channel assumptions
livetxt dev    worker.py   # serve it locally at http://127.0.0.1:8080/v1/run
livetxt deploy worker.py   # build a Docker image for it
```

`worker.py` is the demo agent included in this repo, so these commands work as-is from a checkout. For your own agent, pass its entrypoint instead, which is the file that calls `agents.cli.run_app(...)`.

**Trying a real project?** Install LiveTxt alongside the worker in one environment so the resolver sees both sets of SDK constraints. Run `livetxt doctor path/to/worker.py` first. On a trusted development copy with test data, add `--probe` to run two cold turns. This executes application code.

**Does your entrypoint require a phone call?** [Start the shared Agent directly](docs/cli.md#run-the-agent-directly) with `livetxt dev agent.py --factory Assistant`. For application-specific dependencies, select a builder or [generate an editable entrypoint](docs/cli.md#start-from-a-voice-worker).

**Will your model call tools?** Configure the text endpoint and run [`livetxt doctor --probe-tools`](docs/cli.md#verify-native-tool-calling) to verify a real call and its answer. This sends synthetic data to the configured model.

**Do tools depend on temporary IDs?** [Revalidate a selected offer after restart](docs/cli.md#revalidate-choices-across-cold-turns) using signed userdata. [Check the published schema](docs/cli.md#check-the-schema-the-model-actually-sees) with `livetxt check tools.py --tool-schema published.json` before testing [live text inference](docs/cli.md#start-from-a-voice-worker).

> **Status: working proof of concept.** Tested against the real `livekit-agents` SDK 1.8.11 and 1.9.2. It runs 10 of 18 unmodified official LiveKit examples, and it has passed real OpenAI and local-model tests. It is not production-hardened yet. See [what works today](#what-works-today).

---

## Why this exists

A LiveKit agent is built for a **live call**. A room stays open, one Python process holds the whole conversation in memory, and audio flows both ways. Text channels work differently:

- A customer sends an SMS, then replies **an hour later**.
- Your server may restart or scale out in between.
- You don't want to keep a voice process running for every open text thread.

Most teams end up writing the agent **twice**: once for voice, once for text. Prompts, tools and business logic then drift apart.

LiveTxt gives you one agent for both. Voice keeps running through LiveKit exactly as before. Text runs the **same file** through LiveTxt.

## How it works

Every text message is one short-lived turn:

```
 your backend                        LiveTxt server                    fresh Python process
 ────────────                        ──────────────                    ────────────────────
 POST /v1/run ───────────────────▶   check bearer token
 {conversation, id,                  verify state signature  ───────▶  import worker.py (unchanged)
  input, state}                                                        run entrypoint + prewarm
                                                                       restore agent, history, userdata
                                                                       AgentSession.start()   (no room)
                                                                       session.run(user_input=...)
                                                                         ↳ real LLM, real tools, real handoffs
                                     sign next state  ◀───────────────  capture replies, events, snapshot
 ◀─────────────────────────────────  {messages, events, state}        process exits
 store state with the conversation
```

1. **Your backend owns the state.** It sends the previous state with each message. LiveTxt signs that state with HMAC, so nobody can tamper with it.
2. **Every turn starts a clean process** running the real, unmodified LiveKit SDK. Conversations never share memory, and a crash affects one turn only.
3. **LiveTxt supplies a virtual room.** It provides a text-only `JobContext`, room and participant. Calls such as `ctx.connect()`, `wait_for_participant()` and `room.metadata` work. The text participant has standard kind and empty attributes. If dispatch requires a SIP caller, start the shared Agent with `--factory` and supply trusted application bindings.
4. **Voice-only operations fail clearly.** A call transfer, background audio or realtime model returns `422 Unsupported`. LiveTxt never pretends a voice action happened.

For the full design, see [How it works](docs/how-it-works.md).

## Quick start (5 minutes, no API keys)

You need Python 3.12 and Docker. The included [`worker.py`](worker.py) is a small shop agent with a counter tool and a handoff to a specialist. It uses a built-in deterministic model, so no provider key is needed.

```sh
git clone https://github.com/Nisarg38/livetxt.git && cd livetxt
python3.12 -m venv .venv && . .venv/bin/activate
pip install .

livetxt check worker.py                                   # static compatibility check
livetxt deploy worker.py --out .livetxt/demo              # builds image livetxt:local

export LIVETXT_KEY="$(openssl rand -hex 32)"              # signs state
export LIVETXT_TOKEN="$(openssl rand -hex 32)"            # bearer token for callers
docker run -d --name livetxt-demo --read-only --tmpfs /tmp \
  -p 127.0.0.1:8080:8080 -e LIVETXT_KEY -e LIVETXT_TOKEN livetxt:local

livetxt chat --demo --restart livetxt-demo                # scripted run incl. a container restart
livetxt chat                                              # talk to it yourself: "add 3", "account"
docker rm -f livetxt-demo
```

The scripted run shows a tool call, a handoff to a second agent, a **container restart mid-conversation** and an exact retry after the restart.

**No Docker?** Run `livetxt dev worker.py` to start the same server locally on port 8080.

## Calling the API

```sh
curl -s http://127.0.0.1:8080/v1/run \
  -H "Authorization: Bearer $LIVETXT_TOKEN" -H "Content-Type: application/json" \
  -d '{"conversation":"ann","id":"msg-1","input":"add 4","from":"+15551234567"}'
```

```jsonc
{
  "messages": ["Welcome to the shop", "Result 4"],
  "events": [
    {"type": "handoff",     "agent": "assistant"},
    {"type": "message",     "role": "assistant", "text": "Welcome to the shop"},
    {"type": "message",     "role": "user",      "text": "add 4"},
    {"type": "tool_call",   "name": "add", "arguments": "{\"amount\": 4}", "call_id": "local"},
    {"type": "tool_output", "name": "add", "output": "4", "error": false, "call_id": "local"},
    {"type": "message",     "role": "assistant", "text": "Result 4"}
  ],
  "state": { "version": 1, "id": "msg-1", "signature": "…", "memory": { … } }
}
```

Send `"input": "account"` with that `state`, and the agent hands off to `Specialist` (`"Specialist joined"`). On the next turn, `"balance"` gets the reply `"Account for +15551234567"`. A new process restored the specialist and the sender's number from state. This output comes from a real run of the included worker.

| Field | Meaning |
| --- | --- |
| `conversation` | Stable ID for this thread, such as a phone number pair or chat ID |
| `id` | Unique ID for this message. Reuse it for retries. A lost response can mean tools run again. |
| `input` | The user's text |
| `from`, `to` | Optional sender and recipient bound to signed state. The sender becomes the participant identity. Neither field creates SIP attributes. |
| `metadata` | Optional JSON object, exposed as `ctx.room.metadata` |
| `state` | The `state` from the previous response. Omit it on the first message. |

Add `Accept: text/event-stream` to receive each completed message, tool call and handoff as it happens, followed by the final result. Streaming happens per item, not per token.

You can also call it from Python without HTTP:

```python
import os
from livetxt.core import run_turn

result = run_turn("worker.py", {"conversation": "ann", "id": "1", "input": "add 4"},
                  key=os.environ["LIVETXT_KEY"].encode())
next_state = result["state"]
```

**Retries and confirmations.** With the returned state, an identical retry can reuse recorded results. After a crash with only the previous state, a fresh server may call the model and tools again. [Save completed responses in your caller](examples/durable_caller.py) and [deduplicate writes in your backend](examples/action_backend.py). Display the backend’s actual status for a transaction. A successful tool call alone cannot establish fulfillment.

See the full [CLI and HTTP reference](docs/cli.md).

## What works today

**Works with the real SDK.** It is tested on `livekit-agents` 1.8.11 and 1.9.2:

- `cli.run_app(WorkerOptions(entrypoint_fnc=..., prewarm_fnc=...))`, `JobContext`, `ctx.connect()`, `wait_for_participant()` and room metadata
- `Agent`, `AgentSession`, `RunContext`, instructions, a custom `llm_node`, and a model and tool loop with any text LLM plugin
- `@function_tool`, tool errors, typed `session.userdata` and session event listeners
- Handoffs between agent classes, across process restarts
- `session.say()` as an outgoing message, and `on_enter` greetings sent once only
- Chat history and agent context restored exactly in every turn
- Retries: the same message ID returns the same result, and a changed request with a reused ID returns 409

**Refused with a clear error (422):**

- Realtime or speech-to-speech models. Use a text LLM.
- Phone transfers, SIP dialing, background audio and recording
- `AgentTask` workflows that wait across messages, such as "ask for email → wait → confirm". A suspended Python coroutine cannot be saved. [`livetxt fix`](docs/cli.md#livetxt-fix) can migrate these to handoffs that work on both voice and text.

**Measured results** (see [Results](docs/results.md) for details):

| | |
| --- | --- |
| Unmodified official LiveKit examples | **10 of 18** match a continuous SDK session on both SDK versions. The other 8 are refused clearly, with no silent failures. |
| Core test suite | **125/125** on each SDK version |
| Real OpenAI run (Docker, 13 live turns) | Tools and handoffs worked across 4 container replacements, and **13/13** retries matched exactly |
| Latency | About 2.4 s per turn for a cold process, or **about 90 ms** with optional pre-warmed workers. LLM time comes on top. |

## Using your own agent

1. **Check it:** `livetxt check path/to/your_agent.py` lists any blockers with file and line numbers.
2. **Give it a text LLM.** Your agent's existing `llm=` works if it is a text model. Pass provider keys such as `OPENAI_API_KEY` as container environment variables.
3. **Hide voice-only tools from text.** A `--text-policy policy.json` file can remove a tool such as `transfer_to_human` and give the model guidance instead. It can also emit an `escalation` event for your backend.
4. **Branch only where you must.** The worker sees `LIVETXT_CHANNEL=text`. Use it for small edges, such as skipping a UI RPC. Never use it to fork the whole agent.
5. **Make tools idempotent.** A tool can run again if a turn is retried after a failure. Deduplicate external writes with `livetxt.request_id()`.

## Deploying

| Target | Command | Status |
| --- | --- | --- |
| **Docker** (default) | `livetxt deploy worker.py` | Builds locally. Run it anywhere that runs containers. |
| **Cloudflare** | `livetxt deploy worker.py --target cloudflare` | Generates a Cloudflare Worker, Durable Object and Container setup and checks it with a Wrangler dry run. It never publishes. |

Run every deployment with two separate secrets: `LIVETXT_KEY` signs state and `LIVETXT_TOKEN` authenticates callers.

## Documentation

| Doc | Read it for |
| --- | --- |
| [How it works](docs/how-it-works.md) | Architecture, state, retries, safety, and why the design looks like this |
| [CLI and HTTP reference](docs/cli.md) | Every command, flag, endpoint, status code and environment variable |
| [Results](docs/results.md) | What we tested, the numbers and how to reproduce them |
| [Limits](docs/limits.md) | Exact behavior at every edge |
| [SDK proposal](docs/upstream.md) | The LiveKit SDK changes that would remove LiveTxt's workarounds |
| [All docs](docs/README.md) | Full index, including demo scripts and older experiments |

## License

[PolyForm Noncommercial 1.0.0](LICENSE). Commercial use requires [prior permission](COMMERCIAL-LICENSE.md). LiveTxt is an independent project and is not affiliated with LiveKit. Bundled LiveKit examples keep [their own licenses](NOTICE).
