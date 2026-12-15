# LiveTxt

**Write your LiveKit agent once. Use it for voice and text.**

You already have a Python voice agent that knows how to update a cart and hand off to an account specialist. Now your team wants the same behavior in web chat.

LiveTxt gives that worker an HTTP endpoint. Your chat backend sends a message and gets replies, tool events and the next conversation state. **The same Python functions enforce your business rules on both channels.**

```mermaid
flowchart LR
    A["Phone call"] --> B["LiveKit room"]
    C["Web chat or SMS"] --> D["Your backend"] --> E["LiveTxt · POST /v1/run"]
    B --> F["Same worker.py<br/>Agent · tools · handoffs"]
    E --> F
```

LiveKit already supports text in rooms. LiveTxt fits when messages arrive through your own API or webhook and you want to reuse your agent **without keeping a room or session open**. Your app handles delivery and stores signed state between messages. LiveTxt runs a fresh roomless `AgentSession` for each turn.

[Seven-slide walkthrough](docs/livekit-deck.html) · [Three-minute demo](docs/livekit-pitch.md) · [Try your worker](#try-your-worker) · [Compatibility](#where-the-boundary-is)

## Change one rule. Test both channels.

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

## Run the text channel in Docker

The [shop worker](worker.py) uses a deterministic `llm_node` and the real SDK tool loop. No provider credentials or LiveKit room are needed. From a checkout, use Python 3.12, Docker and OpenSSL.

```sh
git clone https://github.com/Nisarg38/livetxt.git
cd livetxt
python3.12 -m venv .venv
. .venv/bin/activate
python -m pip install .

livetxt check worker.py
livetxt deploy worker.py --out .livetxt/demo
export LIVETXT_KEY="$(openssl rand -hex 32)"
export LIVETXT_TOKEN="$(openssl rand -hex 32)"
docker run -d --name livetxt-demo --read-only --tmpfs /tmp \
  -p 127.0.0.1:8080:8080 -e LIVETXT_KEY -e LIVETXT_TOKEN livetxt:local
curl -fsS --retry 10 --retry-connrefused --retry-delay 1 http://127.0.0.1:8080/health
livetxt chat --demo --restart livetxt-demo
```

| Ada sends | What happens in the SDK | What to watch for |
| --- | --- | --- |
| `hello` | Assistant enters | “Welcome to the shop” |
| `add 3` | `add(3)` updates typed userdata | “Result 3” |
| **Container restarts** | The client retries the second request with the returned state | The full response matches. Count stays at 3. |
| `account` | `transfer()` returns a Specialist | “Specialist joined” |
| `balance` | A new process restores Specialist and Ada’s identity | “Account for Ada” without a second greeting |

Run `livetxt chat` for a new conversation. Try `add -1` to see a tool error. Clean up with `docker rm -f livetxt-demo`.

For a quick local run without Docker, start `livetxt dev worker.py` in a clean shell and run `livetxt chat --demo` in another activated terminal. [Other packaging options](docs/cli.md) include a Cloudflare Containers dry run.

## What goes over HTTP?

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

### The same two turns in Python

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

## Try your worker

Install LiveTxt alongside your worker’s dependencies. Start with the file that calls `agents.cli.run_app(...)`.

```sh
livetxt check path/to/worker.py --json
livetxt doctor path/to/worker.py
livetxt dev path/to/worker.py
```

Use `check` in CI. Static checks can miss dynamic behavior. On a trusted development copy, `doctor --probe` executes two cold turns and may run real tools. [Verify native tool calling](docs/cli.md#verify-native-tool-calling) separately with `--probe-tools` and a configured text provider.

| If your worker needs… | Start here |
| --- | --- |
| SIP dispatch before it creates the agent | [Start the shared Agent or a builder](docs/cli.md#run-the-agent-directly) with `--factory Assistant`. Supply trusted bindings for anything dispatch normally provides. |
| A voice-only transfer tool | [Configure a text policy](docs/cli.md#text-policy) to omit the tool or request escalation from the caller. A text participant has no SIP attributes. |
| An offer ID held in process memory | [Persist the reviewed choice and revalidate it](docs/cli.md#revalidate-choices-across-cold-turns) when the user replies. |
| A task waiting for a future message | [Review a migration](docs/cli.md#livetxt-fix) to explicit handoffs and typed userdata shared by voice and text. |

## Where the boundary is

**Engineering proof of concept.** In the [upstream comparison](docs/sdk-gate.md), **10 of 18** unmodified text candidates matched a continuous SDK session on the tested scripts. Four required media features. Four depended on suspended tasks or application state that needed additional handling. The [test matrix](docs/sdk-matrix.json) separates those outcomes from configured examples.

A handoff can finish a turn by returning an agent. A tool waiting inside `await GetNameTask()` can leave a Python coroutine suspended. Chat history alone cannot resume that stack. LiveTxt refuses this boundary with `422`. Realtime models, SIP, recording and audio operations also require a different execution path. See [limits](docs/limits.md).

For SDK reviewers, start with the [turn runner](src/livetxt/core/runner.py), [snapshot code](src/livetxt/core/state.py) and [compatibility module](src/livetxt/core/compat.py). The [SDK integration notes](docs/upstream.md) map each workaround to a possible public API.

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
