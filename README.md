# LiveTxt 2.0.0rc1

Run an existing Python LiveKit worker as a text HTTP endpoint. Each turn starts a fresh process running the installed **livekit-agents** SDK. The tested SDK versions are 1.8.11 and 1.9.2. Docker defaults to 1.9.2 and accepts `--sdk 1.8.11`. Your application stores the signed state between turns. No LiveKit room or running voice worker is required.

**Local engineering POC.** Ten of 18 pinned upstream examples match a continuous SDK session on both 1.8.11 and 1.9.2. Seven use the offline model factory without retrieval stubs and three also use retrieval test doubles. See the [upstream SDK comparison](docs/sdk-gate.md) for measured coverage. A worker that depends on a live room, a suspended coroutine, or private in-memory objects can require changes.

See the [three-minute pitch and live Docker demo](docs/livekit-pitch.md) for both channels, the local text model experiment and reproducible benchmark commands.

[Download the seven-slide HTML deck](https://raw.githubusercontent.com/Nisarg38/livetxt/main/docs/livekit-deck.html) and open it locally. It covers the [OpenAI Responses measurements](docs/openai-e2e.json) with two unmodified upstream workers. Use the arrow keys to present or the PDF button to print.

## Start with Docker

From the checkout, use Python 3.12 and a running Docker daemon.

```sh
python3.12 -m venv .pitch
. .pitch/bin/activate
python -m pip install .
livetxt check worker.py
livetxt deploy worker.py --out .livetxt/pitch
export LIVETXT_KEY="$(openssl rand -hex 32)" LIVETXT_TOKEN="$(openssl rand -hex 32)"
docker run -d --name livetxt-pitch --read-only --tmpfs /tmp \
  -p 127.0.0.1:8080:8080 -e LIVETXT_KEY -e LIVETXT_TOKEN livetxt:local
curl --retry 10 --retry-all-errors --retry-delay 1 -fsS http://127.0.0.1:8080/health
livetxt chat --demo --restart livetxt-pitch
livetxt chat
docker rm -f livetxt-pitch
```

The CLI streams completed SDK items over SSE, without token deltas. The scripted run checks a tool, a signed retry after container restart and a handoff. Type `add 3`, `account` or `/quit` in interactive mode. Docker builds locally. For a Python-only server run `livetxt dev worker.py` instead. See the [three-minute voice and text walkthrough](docs/livekit-pitch.md) for the CI check, optional text policy and verified `livetxt fix` migrations.

## Check an existing worker

Run `livetxt check agent.py --json` on onboarding and in CI. A clean worker needs no migration. For blockers, `livetxt fix agent.py` prints a diagnostic prompt. To opt into a coding service, run `livetxt fix agent.py --agent claude` or use `--agent codex` in a trusted environment. These commands can share staged code with the provider and execute its edits. Review `.livetxt/review/migration.diff` before applying changes. By default the command reruns static checks and two cold text turns. Use [both verification flags](docs/livekit-pitch.md#diagnose-and-migrate) to require voice and text parity.

## Three turns with an upstream agent

Use Python 3.12. The following commands install the library and obtain the pinned [LiveKit NPC example](https://github.com/livekit-examples/python-agents-examples/blob/2d0b212b2dfefd46f32eabfd49b03938f4872048/docs/examples/state_tracking/state_tracking.py). For local changes, clone your local checkout instead of the public URL. If you already have this file, skip the download. The demo verifies its SHA-256 and requires no network once installed.

```sh
git clone https://github.com/Nisarg38/livetxt.git
cd livetxt
python3.12 -m venv .venv
. .venv/bin/activate
python -m pip install .
curl -fL https://raw.githubusercontent.com/livekit-examples/python-agents-examples/2d0b212b2dfefd46f32eabfd49b03938f4872048/docs/examples/state_tracking/state_tracking.py -o state_tracking.py
python demo.py state_tracking.py
```

The demo calls the public `run_turn` API. Its trusted `model_factory` argument points to a local Python file exporting `create_model(*args, **kwargs)`. This replaces SDK inference LLM construction inside the child. Only your Python host can set the factory. HTTP clients cannot supply executable paths.

The offline model calls `adjust_rapport`, hands off to a fresh instance of the same NPC class via `return_to_main`, then replies with rapport still at 12. Every turn runs in a new process. The script fails if a tool, handoff or state assertion is missing.

To try the same example with the OpenAI Responses API, set `OPENAI_API_KEY` through your secret manager and install `python -m pip install '.[sdk]'`. Run `python demo.py state_tracking.py --provider --model gpt-6-luna`. This sends the example prompt and demo conversation to the provider and can incur charges. Model decisions may vary. The demo checks the same outcomes in both modes. See the [three-turn hosted result](docs/sdk-gate.md#separate-hosted-demo).

### Same file in the LiveKit voice console

From the same checkout and virtual environment, install Silero and run the offline voice check.

```sh
python -m pip install '.[voice]'
python demo.py state_tracking.py --voice-check
```

The check runs the worker's original prewarm function and loads its LiveKit console help. It needs no microphone or credentials. The three-turn text demo still works with the voice plugin installed.

For a live session, configure `LIVEKIT_URL`, `LIVEKIT_API_KEY` and `LIVEKIT_API_SECRET` for LiveKit Inference. Use a machine with a microphone, audio output and PortAudio. The original worker uses Deepgram, OpenAI and Cartesia through LiveKit. Audio and prompts go to those services and usage can incur charges.

```sh
python demo.py state_tracking.py --voice
```

After verifying the file hash, this launches `python state_tracking.py console` directly. LiveKit owns the microphone and session. Both tested SDKs still expose this command and mark it deprecated in favor of `lk agent console`. The text model factory, state adapter and `--provider` option are absent from the voice path. Try the three prompts printed by the offline demo. A live model may choose different tools or responses.

### Switch between two agent classes

For a handoff that changes the active class and its instructions, use LiveKit’s [agent transfer example](https://github.com/livekit-examples/python-agents-examples/blob/2d0b212b2dfefd46f32eabfd49b03938f4872048/docs/examples/agent_transfer/agent_transfer.py). The same demo launcher accepts this file after checking its hash.

```sh
curl -fL https://raw.githubusercontent.com/livekit-examples/python-agents-examples/2d0b212b2dfefd46f32eabfd49b03938f4872048/docs/examples/agent_transfer/agent_transfer.py -o agent_transfer.py
python demo.py agent_transfer.py
```

The first turn calls `change_agent`. The next process resumes `LongAgent` and answers a question about the ocean. The third turn calls the same tool to return to `ShortAgent`. The final process answers “Blue.” The demo verifies the active class on every turn. Add `--voice-check`, `--voice` or `--provider` with the corresponding setup above. The hosted provider may choose different wording or decline a transfer.

### Verify the worker’s own inference client

With `.[voice]` installed and the pinned transfer file above, run the following offline check.

```sh
python tests/core/cli_inference.py agent_transfer.py
```

This starts a fresh `livetxt dev` process per turn. LiveKit’s own Inference client sends requests to a local streaming fixture with temporary credentials. The test checks the complete request bodies and conversation history against one continuous SDK session. See [the SDK gate](docs/sdk-gate.md#cli-and-container-inference) to repeat this against a packaged image.

### Compare voice and text offline

With `.[voice]` installed and an FFmpeg build that includes the Flite filter, run either pinned example without a microphone or provider credentials.

```sh
python tests/core/voice_loop.py state_tracking.py
python tests/core/voice_loop.py agent_transfer.py
```

The [audio comparison](docs/sdk-gate.md#offline-audio-comparison) sends synthesized speech through a continuous LiveKit session with real Silero detection. It compares replies, tools and handoffs against the same file running in a fresh text process per turn. Recognition matches known audio clips and the model follows a deterministic script. LiveTxt’s HTTP endpoint remains text-only.

## Library

```python
import os
from livetxt.core import run_turn

result = run_turn("worker.py", {"conversation":"Ann", "id":"1", "input":"add 4"},
                  key=os.environ["LIVETXT_KEY"].encode())
print(result["messages"])
```

Pass the previous result's `state` in the next request. The synchronous library raises `TurnError` with an HTTP-compatible status. The ASGI factory is `livetxt.core.http.application(worker, key, token, max_workers=2)`. Each server process runs up to two SDK children by default. Additional requests queue. See the [v1 schema](docs/v1-run.schema.json), [limits](docs/limits.md), and [SDK integration points](docs/upstream.md).

## Try the offline HTTP worker

From the checkout, use Python 3.12 in a virtual environment.

```sh
python -m pip install .
livetxt dev worker.py
```

The included worker implements its own model node. It needs no API keys. In another terminal, run the following client.

```python
import json
from urllib.request import Request, urlopen

state = None
for i, text in enumerate(["add 4", "add 2", "account", "next"]):
    payload = dict(conversation="Ann", id=str(i), input=text, state=state)
    req = Request("http://127.0.0.1:8080/v1/run", json.dumps(payload).encode(),
                  {"Content-Type": "application/json"})
    with urlopen(req) as response:
        turn = json.load(response)
    print(turn["messages"], turn["events"])
    state = turn["state"]
```

Expect a greeting and a count of 4, then 6, a handoff, and a reply from the specialist. For your worker, install its dependencies, configure its model credentials, and substitute its entrypoint path. LiveKit inference strings still need LiveKit inference credentials. The CLI flags realtime constructors before starting. A [mixed worker](docs/limits.md#mixed-text-and-realtime-workers) can keep its text route while the CLI warns about an unavailable realtime specialist.

## Turn contract

POST JSON to `/v1/run`. Send nonempty strings for `conversation`, `id`, and `input`. Optional fields are `from`, `to`, a JSON object called `metadata`, and the previous `state`. Keep the participant identifiers stable. Events include messages, tool calls and outputs with call IDs, errors on tool outputs, and handoffs. On HTTP failure, keep the previous state.

LiveTxt runs the entrypoint and prewarm anew on each turn. It captures one SDK session, restores the current agent, instructions and typed userdata, calls roomless `AgentSession.start`, restores both the active chat and cumulative session history, then awaits `session.run(user_input=...)`. On resume it suppresses the initial greeting and skips the restored agent's `on_enter`. Setup code still runs. Keep setup idempotent. After start, signed values take precedence when setup repeats its original top-level scalar defaults. Conflicting changes fail before the next turn. See [startup limits](docs/limits.md#entrypoint-code-after-start). Use typed userdata for mutable fields. Pending tasks and background services cannot resume. Handoffs need reconstructible top-level classes. LiveTxt restores the selected subset of constructor tools and checks the agent ID. See [handoff requirements](docs/limits.md#what-survives-a-handoff) before using constructor arguments or changing tools. The process boundary isolates conversations. Run trusted workers only.

Set `LIVETXT_KEY` to a random secret of at least 32 characters for continuity across restarts. Development otherwise generates a temporary key. Set a separate `LIVETXT_TOKEN` to require bearer authentication. The container requires both. State is HMAC-signed, readable, and bound to the entrypoint file digest and conversation identifiers. Keep it private, use a distinct signing key per application, and authenticate the user in your backend.

If your worker keeps a custom object in userdata, a trusted backend can supply an [in-place userdata codec](docs/limits.md#custom-userdata) without editing the agent. The codec controls which fields enter the caller-readable state. It can also preserve selected data on the active agent, such as the [slot IDs previously offered to a customer](docs/sdk-gate.md#configured-front-desk).

## Retries and writes

Serialize updates per conversation. Persist the accepted request ID, result and next state atomically. Resending the latest ID and identical request with its returned state recovers the result across clean restarts. For an earlier ID, send the latest state. LiveTxt returns the original messages and events with that latest state, so the conversation stays at its current position. A changed request with a known ID returns 409. One server also collapses simultaneous retries and remembers up to 32 successful requests for 60 seconds. A cold instance with only stale state cannot know that a response was lost. Keep a durable response cache in your backend for lost responses or if you need the exact historical state.

Tools run directly. The incoming ID is available as `ctx.job.id`, `os.environ["LIVETXT_REQUEST_ID"]` or `livetxt.request_id()`. No HTTP or MCP traffic is intercepted. Your backend must deduplicate writes, including writes committed before a failed turn. Use the authorized tenant, conversation, request ID and a stable operation identifier as a unique key. Commit it and the result alongside the mutation and reject changed arguments for the same key.

### Durable retries in your backend

The optional [SQLite caller](examples/durable_caller.py) runs the public library. It stores the full successful response before returning it to the client. From the repository root with `LIVETXT_KEY` set, run this twice, including in separate interpreters.

```sh
python - <<'PYTHON'
import os
from pathlib import Path
from examples.durable_caller import submit

turn = submit(
    Path.home() / ".livetxt-example", "tenant-a/user-7", "thread-1", "message-1",
    "add 4", worker="worker.py", key=os.environ["LIVETXT_KEY"].encode(),
)
print(turn["messages"], turn["state"]["signature"])
PYTHON
```

Both calls print the same messages and signature. Derive the principal from your authenticated session. Use a private directory per deployment. A repeated ID reads the stored result even after later turns. Always let the caller select the latest state for new messages. [Storage, concurrency and crash limits](docs/limits.md#caller-owned-retries) apply.

## Plain Docker

```sh
livetxt package worker.py --out .livetxt/sdk
docker build -t livetxt-sdk:local .livetxt/sdk
export LIVETXT_KEY="$(openssl rand -hex 32)"
export LIVETXT_TOKEN="$(openssl rand -hex 32)"
docker run --rm --read-only --tmpfs /tmp -p 127.0.0.1:8080:8080 -e LIVETXT_KEY -e LIVETXT_TOKEN livetxt-sdk:local
```

Use a new output directory for each build. Send `Authorization: Bearer <LIVETXT_TOKEN>` with every POST. Supply any additional model credentials to the container through its environment. Keep the same signing key when restarting the container.

## Cloudflare dry run

```sh
npm ci
livetxt deploy worker.py --target cloudflare --dry-run
```

This generates a Worker front door and SDK container context and runs Wrangler with `--dry-run`. It does not upload or build an image. The container installs the pinned SDK and uses `requirements.txt` next to the worker. When that file is absent, packaging reads static `[project].dependencies` from an adjacent `pyproject.toml`. It also adds the matching OpenAI plugin for direct imports if the project does not declare it. See [container dependencies](docs/limits.md#container-dependencies) for precedence and restrictions. Packaging follows local Python imports and sibling Markdown files referenced by literal filenames or a literal `*.md` glob. Check dynamic imports, additional assets and dependencies separately. The edge forwards the two LiveTxt secrets and the OpenAI and LiveKit variables listed in [the template](src/livetxt/core/cli.py). No remote deployment is enabled.

After the Docker build and `npm ci`, run the [local front door check](docs/sdk-gate.md#local-worker-and-sdk-container) with `node tests/core/edge.cjs .livetxt/sdk livetxt-sdk:local`. It runs the generated Worker in workerd and the SDK in Docker. The default test injects connection failures. Add `--native` to exercise Miniflare’s Docker connection with the pinned proxy image.

## Optional engines and license

The standard wheel, source archive and SDK container exclude the portable Workers engine, replay, receipts, I/O adapters and Relay. To use the [previous CLI](docs/legacy.md), install an editable repository checkout in a separate virtual environment with `python -m pip install -e .` and run `livetxt legacy --help`.

[PolyForm Noncommercial 1.0.0](LICENSE). Commercial use outside the permitted purposes requires [prior permission](COMMERCIAL-LICENSE.md). LiveTxt is independent of LiveKit.

For trusted offline tests of nested tasks, the [Relay simulator](docs/relay.md) can reconstruct a suspended workflow from scripted inputs. It reruns earlier tools and must stay isolated from real services.
