# LiveTxt

**Write your LiveKit agent once. Use it for voice and text.**

Already have a LiveKit voice agent? LiveTxt gives compatible Python workers an HTTP endpoint for web chat, SMS or any inbox that delivers messages by webhook. Both channels run the same tools, validation and handoffs.

[![Two paths to the same Python agent. Phone calls use a LiveKit room. Web chat uses the LiveTxt HTTP API. Open the seven-slide PDF.](docs/livekit-preview.png)](docs/livekit-deck.pdf)

**[Read the seven slides on GitHub](docs/livekit-deck.pdf)** · [Download PowerPoint](https://github.com/Nisarg38/livetxt/raw/refs/heads/main/docs/livekit-deck.pptx) · [Presenter guide](docs/livekit-pitch.md)

## Text your own LiveKit agent

**Using Codex, Claude Code or another coding agent?** Open your LiveKit project and paste this prompt.

```text
Make my LiveKit voice agent work over text with https://github.com/Nisarg38/livetxt.
Find my worker and try it unchanged first. Keep the same tools and handoffs.
If a change is needed, explain it before editing and preserve voice behavior.
Test two messages across a restart using safe test data and no production writes.
Show me how to chat with my agent locally.
```

### Or run it yourself

From **your agent’s repository**, activate its Python environment. Replace `worker.py` with the file that starts your LiveKit agent.

```sh
python -m pip install git+https://github.com/Nisarg38/livetxt.git
livetxt check worker.py
livetxt dev worker.py
```

In a second terminal, activate the same environment and run `livetxt chat`. Ask your agent something you’d normally ask on a call. Your worker uses its configured text model and tools, so use development credentials and test data.

**Hit a blocker?** Run `livetxt doctor worker.py` for setup diagnostics or `livetxt fix worker.py` for a migration prompt. [See how to request a staged fix with Codex or Claude Code](docs/cli.md#livetxt-fix). If the worker requires a live phone call at startup, [start the shared Agent directly](docs/cli.md#run-the-agent-directly).

<details>
<summary>Don’t have a LiveKit worker handy? Try the sample shop with Docker.</summary>

Run these commands with Git and Docker installed. The first build downloads the dependencies. You don’t need a provider key, a LiveKit account or a local Python installation.

```sh
git clone https://github.com/Nisarg38/livetxt.git
cd livetxt
docker build -t livetxt-demo -f examples/docker/Dockerfile .
docker run --rm -it livetxt-demo
```

At the **You>** prompt, type one message at a time.

| Type | Watch for |
| --- | --- |
| `hello` | The shop greets Ada. |
| `add 3` | The SDK calls the `add` tool and returns `Result 3`. |
| `account` | The agent hands off to Specialist. |
| `balance` | Specialist answers `Account for Ada` in a fresh process. |
| `/quit` | The demo exits and Docker removes the container. |

Prefer to watch? Run `docker run --rm livetxt-demo --demo` for the scripted conversation and retry check.

The [demo worker](worker.py) uses a deterministic model node so you can see the real SDK tool loop without sending data to a provider. The terminal client calls the text API inside the container. [Expose the API locally](docs/livekit-pitch.md#prepare-before-the-meeting) for your own client.

</details>

## Why share the agent?

Suppose the shop introduces a two-item limit. Add one check inside the existing [`add` tool](worker.py).

```python
if context.userdata.count + amount > 2:
    raise llm.ToolError("Limit is 2")
```

| Same request, `add 3` | Before | After |
| --- | --- | --- |
| Voice · continuous SDK session | Cart has 3 items | Tool rejects the request. Cart stays empty. |
| Text · LiveTxt | Cart has 3 items | Tool rejects the request. Cart stays empty. |

The [reproducible comparison](tests/core/pitch_rule.py) makes this edit in a temporary copy, runs both channels before and after, then checks that the handoff still works. It uses synthesized audio and a deterministic model node. [Run it locally](docs/livekit-pitch.md#prepare-before-the-meeting).

## How it works

LiveKit supports text in rooms. LiveTxt is for messages that arrive outside a room, sometimes hours apart. Your app owns delivery and stores the signed conversation state. LiveTxt restores the active agent in a fresh roomless `AgentSession` for each message.

Ada types `account`. Your backend sends this JSON to `POST /v1/run`.

```json
{
  "conversation": "shop-42",
  "from": "Ada",
  "id": "m1",
  "input": "account"
}
```

**LiveTxt returns** the replies, SDK events and signed state. This excerpt shows the transfer and handoff. The full response also includes message events, the initial agent and the complete signed snapshot.

```json
{
  "messages": ["Welcome to the shop", "Specialist joined"],
  "events": [
    {"type": "tool_call", "name": "transfer", "arguments": "{}", "call_id": "local"},
    {"type": "tool_output", "name": "transfer", "output": "", "error": false, "call_id": "local"},
    {"type": "handoff", "agent": "specialist"}
  ],
  "state": {"version": 1, "id": "m1"}
}
```

**Next message.** Keep the same conversation and sender, use a new ID, and copy the **entire** returned `state` object into the request. The abbreviated object above cannot be used to resume. Here’s how to build the next JSON body in JavaScript.

```js
const next = {
  conversation: "shop-42",
  from: "Ada",
  id: "m2",
  input: "balance",
  state: firstResponse.state
}
```

The specialist replies `"Account for Ada"`. Your backend never has to choose which agent should answer.

<details>
<summary>Python example, state and retry guarantees</summary>

### The same two turns in Python

Install the library with `python -m pip install .` and set `LIVETXT_KEY` to a private random signing key of at least 32 characters.

```python
import os
from livetxt.core import run_turn

key = os.environ["LIVETXT_KEY"].encode()
thread = {"conversation": "shop-42", "from": "Ada"}

first = run_turn("worker.py", {**thread, "id": "m1", "input": "account"}, key=key)
second = run_turn("worker.py", {
    **thread, "id": "m2", "input": "balance", "state": first["state"]
}, key=key)

assert second["messages"] == ["Account for Ada"]
```

- **LiveTxt** verifies the signature, loads the worker in an isolated process and restores the active agent, instructions, agent chat context, session history and supported userdata. The agent context can differ from the full session history after a handoff.
- **LiveKit Agents** runs the new turn. LiveTxt skips the restored agent’s entry greeting. Previous tool calls remain in history and do not execute as part of restore.
- **Your backend** authenticates the sender, serializes turns per conversation and stores the response. Keep state server-side. The signature protects integrity and the contents remain readable.

HTTP accepts the same request object. Use `Authorization: Bearer <LIVETXT_TOKEN>` and `Content-Type: application/json`. With `Accept: text/event-stream`, the client sees completed items as previews. Save state only from the final result. [HTTP reference](docs/cli.md) · [JSON Schema](docs/v1-run.schema.json)

### What if the response gets lost?

With the latest returned state, an identical request can return the saved result even on a cold server. Reusing its ID with changed input returns `409`. If the caller only has **older state**, the model and tools can run again.

[Persist responses by request ID](examples/durable_caller.py). Pass `livetxt.request_id()` to the [backend that commits a write](examples/action_backend.py) and distinguish separate operations within a turn. For a booking, show the status the backend actually recorded. A received request can still be pending.

</details>

<details>
<summary>Check compatibility and handle voice-only features</summary>

Use `check` in CI. Static checks can miss dynamic behavior. On a trusted development copy, `doctor --probe` executes two cold turns and may run real tools. [Verify native tool calling](docs/cli.md#verify-native-tool-calling) separately with `--probe-tools` and a configured text provider.

| If your worker needs… | Start here |
| --- | --- |
| SIP dispatch before it creates the agent | [Start the shared Agent or a builder](docs/cli.md#run-the-agent-directly) with `--factory Assistant`. Supply trusted bindings for anything dispatch normally provides. |
| A voice-only transfer tool | [Configure a text policy](docs/cli.md#text-policy) to omit the tool or request escalation from the caller. A text participant has no SIP attributes. |
| An offer ID held in process memory | [Persist the reviewed choice and revalidate it](docs/cli.md#revalidate-choices-across-cold-turns) when the user replies. |
| A task waiting for a future message | [Review a migration](docs/cli.md#livetxt-fix) to explicit handoffs and typed userdata shared by voice and text. |

</details>

## For LiveKit engineers

**What would it take to resume an AgentSession from a snapshot using only public SDK APIs?** The [SDK integration notes](docs/upstream.md) show where the prototype needs help today. Feedback on session restore and pending tool calls would be particularly useful.

**Engineering proof of concept.** In the [upstream comparison](docs/sdk-gate.md), **10 of 18** unmodified text candidates matched a continuous SDK session on the tested scripts. Four required media features. Four depended on suspended tasks or application state that needed additional handling. The [test matrix](docs/sdk-matrix.json) separates those outcomes from configured examples.

A handoff can finish a turn by returning an agent. A tool waiting inside `await GetNameTask()` can leave a Python coroutine suspended. Chat history alone cannot resume that stack. LiveTxt refuses this boundary with `422`. Realtime models, SIP, recording and audio operations also require a different execution path. See [limits](docs/limits.md).

For SDK reviewers, start with the [turn runner](src/livetxt/core/runner.py), [snapshot code](src/livetxt/core/state.py) and [compatibility module](src/livetxt/core/compat.py).

<details>
<summary>Reproduce the comparison with an upstream worker</summary>

### Three turns with an upstream agent

The demo checks the pinned source hash, exercises a rapport tool and a same-class handoff, then checks the restored state.

```sh
base=https://raw.githubusercontent.com/livekit-examples/python-agents-examples/2d0b212b2dfefd46f32eabfd49b03938f4872048/docs/examples
curl -fL "$base/state_tracking/state_tracking.py" -o state_tracking.py
python demo.py state_tracking.py
```

### Compare voice and text offline

Install FFmpeg with the Flite filter and the voice dependencies. The harness uses local audio fixtures. The [presenter guide](docs/livekit-pitch.md) covers the live text provider path separately.

```sh
python -m pip install '.[voice]'
python tests/core/voice_loop.py state_tracking.py
```

</details>

[Architecture](docs/how-it-works.md) · [Results](docs/results.md) · [All documentation](docs/README.md)

## License

[PolyForm Noncommercial 1.0.0](LICENSE). Commercial use requires [prior permission](COMMERCIAL-LICENSE.md). LiveTxt is independent of LiveKit. Bundled examples retain [their own licenses](NOTICE).
