# CLI and HTTP reference

This page covers the shipped `livetxt` command, the `/v1/run` endpoint and the Python API. For the design behind them, see [How it works](how-it-works.md). For edge-case behavior, see [Limits](limits.md).

Install from a checkout with Python 3.11 or newer. The project is tested on 3.12.

```sh
pip install .              # CLI + server + the livekit-agents SDK (1.8.11 – 1.9.2)
pip install '.[voice]'     # adds Silero, to run the same worker in the voice console
pip install '.[sdk]'       # adds the OpenAI plugin, for the provider demos
```

Examples use `worker.py`, the demo agent included in this repo. For your own agent, substitute its entrypoint, which is the file that calls `agents.cli.run_app(...)`. The `fix` examples use `path/to/your_agent.py` because the demo has nothing to fix.

## Commands at a glance

| Command | What it does |
| --- | --- |
| `livetxt check worker.py` | Static compatibility check. It never runs your code. |
| `livetxt doctor worker.py` | Inspect project requirements and phone assumptions. Add `--probe` for a trusted two-turn test. |
| `livetxt scaffold text_worker.py` | Create a new text entrypoint for a shared Agent. |
| `livetxt dev worker.py` | Serves the agent locally at `http://127.0.0.1:8080/v1/run` |
| `livetxt deploy worker.py` | Builds a Docker image, tagged `livetxt:local` by default |
| `livetxt deploy worker.py --target cloudflare` | Generates a Cloudflare Worker, Durable Object and Container setup and runs a Wrangler **dry run** |
| `livetxt package worker.py --out DIR` | Writes the Docker build context only |
| `livetxt fix path/to/your_agent.py` | Helps migrate blockers. Optionally drives a coding agent and verifies the result. |
| `livetxt chat` | Terminal client for a running server |

## Shared flags

| Flag | Default | Used by | Meaning |
| --- | --- | --- | --- |
| `--sdk {1.8.11,1.9.2}` | `1.9.2` | deploy, package | LiveKit Agents version installed in the image |
| `--tag NAME` | `livetxt:local` | deploy | Docker image tag |
| `--out DIR` | `.livetxt/sdk` | deploy, package, fix | Output directory. It must not already exist, so use a new one for each build. |
| `--port N` | `8080` | dev, chat | Local port |
| `--text-policy FILE` | none | check, dev, deploy, package | [Text policy](#text-policy) JSON |
| `--userdata-codec FILE` | none | check, dev, deploy, package | Trusted Python file with `dump(data)` and `restore(data, saved)` for custom userdata objects. See [Limits](limits.md#custom-userdata). |
| `--dry-run` | off | deploy | Docker: generate the context but don't build. Cloudflare: always a dry run. |
| `--json` | off | check, fix | Machine-readable output |

## Trying an existing project

From a new virtual environment, install the application package and LiveTxt together. Point the CLI at the Python file registering the worker, including for a package under `src/`.

```sh
python -m pip install -e /path/to/agent-project /path/to/livetxt
livetxt doctor src/service/worker.py --json
livetxt doctor src/service/worker.py --probe
```

Without `--probe`, doctor reads source and compares the nearest project's declared dependencies to the installed distributions. It does not resolve lockfiles or verify extras. SIP references prompt a review. Static blockers, incompatible dependencies or a failed probe give exit code 1. Invalid configuration gives 2.

**Only probe trusted development workers with test data.** The probe executes startup and two new processes with signed state, using “Hello” and “Continue”. It substitutes a local response for LiveKit inference LLMs and blocks common Python socket operations. Custom providers, native code, subprocesses and tools may still run. Use isolated infrastructure for untrusted I/O. A successful probe establishes that these two turns produced replies. Check real tool behavior separately. Local diagnostics include worker file, line and exception type when available. The local `dev` server also logs this location on worker exceptions. The public HTTP error stays generic for unexpected failures.

### When voice setup needs a live room

Keep the production voice entrypoint. If the worker already selects a text path, run it directly. Otherwise scaffold a separate **entrypoint** for the same application Agent. Use a new filename and an importable sync or async function accepting a JobContext and returning your Agent.

```sh
livetxt scaffold text_worker.py --factory service.factory:build_agent
livetxt doctor text_worker.py --probe
```

Omit both `--factory` and `--from-worker` to generate an editable stub that explicitly fails until connected. No existing file is overwritten. Configure the text model, typed userdata and allowed tools. Resolve account identity through a trusted backend. Keep voice transfers and recording on the voice path. Rebuild clients per turn and keep durable mutations in your backend. For a thin entrypoint outside the application package, run the static scan on that package's worker too.

### Run the Agent directly

If your voice worker requires a room before constructing an Agent, select the shared Agent class or factory **in the module where it is defined**. No generated file is needed.

```sh
livetxt doctor agent.py --factory Assistant --probe
livetxt dev agent.py --factory Assistant
livetxt deploy agent.py --factory Assistant --dry-run
```

The server imports the module without running its main block. Top-level imports and side effects still run. LiveTxt skips voice dispatch and prewarm. The normal worker path stays unchanged when you omit the flag. Static checks still cover the file and its imports, so review any voice-only findings. In Python use `run_turn(path, request, key=key, agent_factory="Assistant")`. The factory name is server configuration bound to the signed state. A caller cannot select it in request JSON.

LiveTxt can supply a text JobContext to parameters named `ctx` or `job_context`. If the constructor also needs e.g. an account or tool client, point the command at an existing builder or a small application-owned module instead. It may return an Agent, `(agent, typed_userdata)` or `(agent, session)`. A returned async context manager stays open through the turn. For example, run `livetxt dev bindings.py --factory build` with a module like this.

```python
from contextlib import asynccontextmanager
from service import Assistant, authorized_client, Cart

@asynccontextmanager
async def build(ctx):
    async with authorized_client(ctx) as client:
        yield Assistant(client=client), Cart()
```

The application owns authentication and shared resources. Do not equate a text sender with a verified phone caller. A factory that constructs its own session also selects its own model.

### Verify native tool calling

After configuring the model as described below, run `livetxt doctor --probe-tools`. This makes real inference requests using a synthetic Agent and a harmless lookup. It never imports your worker. It requires exactly one structured call with the expected argument and a reply containing the random tool result. Use `--json` in CI. A passing probe establishes one round trip, not reliable choices across a complex workflow.

Use a tool-capable server with the model's own chat template and streamed function calls. For llama.cpp try `llama-server -m model.gguf --jinja --host 127.0.0.1 --port 8000`. LiveTxt requests automatic tool choice on the configured OpenAI-compatible endpoint. It never parses assistant prose into actions. Keep consent, authorization and idempotency in the application.

For actions that need confirmation, use the backend receipt as the source of truth. An assistant may say “done” even if it skipped a tool or the backend refused the action. A trusted client handling an approval should show success only after verifying a matching receipt and status. If a response is lost, look up the original request ID before retrying.

A LiveKit tool can give the customer the exact result without a second model response. For example, inside a function tool with a LiveKit run context and an application-defined receipt, use the public SDK directly.

```python
await context.session.say(receipt.customer_message)
return agents.ToolResult({"status": receipt.status}, reply_required=False)
```

This controls the reply when the tool runs. It cannot make a model call a tool. Test ordinary approvals, missing consent, stale selections and retries against the backend before enabling writes.

### Keep critical replies accurate

For a review screen with **Approve** and **Check status**, your backend already knows which action the user selected. Authenticate the account, retrieve the exact review and use your backend directly. Render its result as the whole transaction reply. Do not stream model text into that confirmation. A free-form chat question can still get an inaccurate answer when the model skips a tool.

See [action_backend.py](../examples/action_backend.py) for a local example. The order row is the write. One transaction checks for an existing request before inserting. Here `review` and `approved_review` are canonical strings stored by the application, and `original_id` is the submission ID, even for later status reads.

```python
status = submit(db_path, account, original_id, review, approved_review=approved_review)
display(customer_message(status))
# Later, even after a restart or lost response
display(check_status(db_path, account, original_id))
```

If a tool performs the write, use `livetxt.request_id()` as the submission ID. Scope it to the authenticated account and conversation if IDs are only unique within a conversation. For multiple writes per turn, include a stable operation identifier. An external service must implement deduplication where it commits the change. A local SQLite transaction cannot make a remote operation atomic.

[durable_caller.py](../examples/durable_caller.py) separately stores completed LiveTxt results before returning them to the client. Pass `agent_factory="build"` to use a factory. Keep one private storage directory per deployment. If a tool commits before the caller saves the result, retrying with older state can still invoke the tool again. Keep backend deduplication in place.

### Start from a voice worker

Start at the Python launcher, even if it only imports the worker. `livetxt doctor voice.py` follows local imports without executing them. For room-dependent startup, it reports the Agent class, required constructor arguments and direct construction sites in the defining module. JSON reports expose these as `agent_candidates`. These are static hints. Review the original wiring before reusing it.

For one unambiguous Agent, generate an entrypoint beside the launcher. For an installed Python package, you can also write it outside the package. Fill in any required application bindings before probing.

```sh
livetxt scaffold text_worker.py --from-worker voice.py
livetxt doctor text_worker.py --probe
```

If you prefer an editable file, the generator reads source without running it. It imports one top-level Agent subclass and supplies required `ctx` or `job_context` arguments. For other required arguments, implement the generated `resolve_dependencies(ctx)` to return a dictionary keyed by constructor argument. Resolve the authenticated account and approved capabilities there. Use `await livetxt.enter_context(manager)` for clients that must stay open during tool calls. The generator never invents a phone participant or a voice session ID. For multiple agents or custom construction, use `--factory` instead. The factory can return either the Agent or `(agent, typed_userdata)`.

After two successful cold turns, `doctor --probe` lists the active agent and its registered top-level tool IDs. Compare this list to the capabilities your text channel should expose. The list alone does not verify tool execution, expand toolsets or prove handoff parity. Use an isolated test backend to [exercise a tool](#exercise-the-real-tool-locally).

The default model uses LiveKit text inference. For a live OpenAI-compatible text provider install the SDK extra, then configure the generated worker in the server environment. Run the offline probe before enabling a provider. Its model override only covers LiveKit inference.

```sh
export LIVETXT_OPENAI_BASE_URL=http://127.0.0.1:8000/v1
export LIVETXT_MODEL=your-served-model
export LIVETXT_MODEL_KEY=local  # only for a local server without auth
livetxt dev text_worker.py
```

Use a model and server that implement streamed tool calls if the Agent requires them. Validate the actual tool events and backend records. Text describing a tool call does not execute it.

### Check the schema the model actually sees

When a gateway or application policy transforms tool schemas, export the **final** tools list from that environment. Pass an MCP tools/list response or an OpenAI tools array and point the checker at the Python file declaring those tools.

```sh
livetxt check tools/server.py --tool-schema published.json --json
```

The static check reports LT301 for missing or ambiguous declarations, parameter names, required flags and primitive type differences. It checks each exported tool against decorated source functions. A Python default may still be mandatory on the wire. For intentional differences, supply the stricter argument when calling the tool and review that finding in CI. The checker cannot infer runtime policies, nested constraints, aliases or dynamically generated tools. It never contacts a server.

### Revalidate choices across cold turns

Keep the facts a user reviewed in signed typed userdata. A temporary quote ID from yesterday's client may be invalid in a new process. Rebuild the client, fetch fresh rows and use the new handle only after finding one exact match.

```python
from dataclasses import dataclass
from livetxt.selection import Selection

@dataclass
class Order:
    pending: Selection | None = None

def facts(row):
    return {k: row[k] for k in ("sku", "quantity", "price_cents", "currency")}

def review(order, account, row):
    order.pending = Selection.capture(scope=account, facts=facts(row))

async def confirm(order, account, catalog, approved_review):
    from livetxt import request_id

    pending, order.pending = order.pending, None
    if pending is None or pending.review != approved_review:
        return "No matching approval."
    key = request_id()
    prior = await catalog.lookup(account, key)
    if prior is not None:
        if prior.review != pending.review:
            raise ValueError("Request ID reused for a different order")
        return prior
    row = pending.resolve(await catalog.refresh(), scope=account, facts=facts)
    if row is None:
        return "The offer changed. Please review it again."
    return await catalog.submit(
        row["handle"], account=account, review=pending.review, idempotency_key=key
    )
```

Here `catalog` is an application backend and `approved_review` comes from a verified approval action. Choose a trusted account scope and include every material fact in the review. The helper stores readable JSON. Keep credentials out. Explicit customer consent, authorization, atomic availability checks, deduplication and fulfillment remain backend responsibilities. After a lost response, reconcile an existing request by ID before rechecking availability. A successful submission alone does not establish fulfillment.

### Keep an async client open through tool calls

LiveTxt runs `session.run()` after the entrypoint returns. An ordinary `async with` inside that entrypoint closes too early for tools. In the text entrypoint, register the context manager with the turn instead.

```python
from livetxt import enter_context

async def entrypoint(ctx):
    client = await enter_context(open_client())
    agent = MyAgent(client=client)
    session = agents.AgentSession(llm="openai/gpt-4.1-mini")
    await session.start(agent=agent)
```

Supply your application's async context manager and shared Agent. Call `enter_context` in the entrypoint task. It enters the context immediately and runs cleanup in reverse order after the snapshot or on ordinary Python errors. A hard timeout or process exit can interrupt cleanup. Keep the handle out of userdata. Each request opens a new client. Persist any cross-turn business state in typed userdata or your backend. LiveTxt does not replay, inspect or retry client operations.

For an in-process FastMCP adapter, a handler can return text blocks alone or a pair of blocks and structured data. Prefer the MCP client's public `call_tool` result. If invoking the server directly in tests, preserve a returned `CallToolResult`, or normalize the two other shapes without assuming text is JSON.

```python
from mcp.types import CallToolResult

def as_result(raw):
    if isinstance(raw, CallToolResult):
        return raw
    blocks, data = raw if isinstance(raw, tuple) else (raw, None)
    return CallToolResult(content=list(blocks), structuredContent=data)
```

A successful transport can carry a business rejection. Check the application's result before reporting success.

### Exercise the real tool locally

In a test entrypoint use the following decision function with your own agent. Replace `lookup`, the arguments and the result field with your tool's contract. This fixture requests an actual SDK call and reads its output. It doesn't provide an answer for a failed lookup.

```python
from livetxt.core.testing import scripted_model, tool_call, tool_result

def decide(chat_ctx):
    last = chat_ctx.items[-1]
    if last.type == "function_call_output":
        if last.is_error:
            return "Lookup failed."
        return str(tool_result(last)["title"])
    if last.type == "message" and last.text_content == "repeat":
        return next(m.text_content for m in reversed(chat_ctx.items)
                    if m.type == "message" and m.role == "assistant")
    return tool_call("lookup", query="example")

# In entrypoint, replace the generated session constructor with
# session = agents.AgentSession(llm=scripted_model(decide))
```

Use `livetxt dev text_worker.py` and send a request, then send `repeat` with a new ID and the returned state. Assert that the first turn has matching tool call and output IDs, and the second has no new call. Use only trusted, small fixtures. `tool_result` recognizes JSON and Python literal mappings/lists in SDK text output. `scripted_model` replaces model decisions only. It does not secure network access or replace tools. An explicit agent-level LLM can override a session-level model.

## `livetxt check`

```sh
livetxt check worker.py
livetxt check worker.py --json        # for CI
```

This command follows local imports from the worker file and reports each finding with its file, line, code and suggested fix. It never imports or runs your agent.

For a packaged entrypoint such as `src/service/worker.py`, pass that file directly. The checker follows `from service.agent import server` into `agent.py` when `service/__init__.py` exists. Paths in the report are relative to the worker directory. The scan stays inside that directory, so check sibling packages separately. A clean scan does not verify that dependencies, credentials or room setup work on a text turn.

| Exit code | Meaning |
| ---: | --- |
| 0 | No recognized blockers |
| 1 | Review the diagnostics |
| 2 | Invalid configuration, such as a missing file or bad policy |

| Code | Finding |
| --- | --- |
| `LT001` | Python syntax error |
| `LT101` | Possible `AgentTask` that suspends across messages |
| `LT102` | Opaque, non-serializable state in userdata. Classes with `serialize()` and `from_bytes()` are accepted. |
| `LT103` | Private mutable container on an `Agent` subclass, such as `self._items = []`. It won't survive a turn, so move it to typed userdata. |
| `LT201` | Live-room operation, such as SIP transfer, RPC or background audio |
| `LT202` | Realtime or voice-only model |
| `LT203` | The text policy names a tool that doesn't exist |

The scan is conservative. It can't resolve dynamic imports or arbitrary Python, so pair it with real test turns.

## `livetxt dev`

```sh
livetxt dev worker.py [--port 8080] [--text-policy policy.json]
```

This command starts the HTTP server on `127.0.0.1`. If `LIVETXT_KEY` is unset, it generates a temporary signing key, so state won't survive a restart. If `LIVETXT_TOKEN` is unset, it doesn't check bearer tokens. Both are required outside `dev`.

## `livetxt deploy`

```sh
livetxt deploy worker.py --out .livetxt/build             # docker build -t livetxt:local
livetxt deploy worker.py --sdk 1.8.11 --tag my-agent:v1 --out .livetxt/b2
livetxt deploy worker.py --target cloudflare               # needs `npm ci` for Wrangler
```

**What goes into the image:** your worker file, the local Python modules it imports, Markdown files it references by literal name or `*.md` glob, and dependencies:

1. An adjacent `requirements.txt`, if present
2. Otherwise, static `[project].dependencies` from an adjacent `pyproject.toml`. For `src/service/worker.py` with `service/__init__.py`, packaging also looks for the project file above `src/` and retains the package directory. Keep required Python sources under the worker directory.
3. `livekit-plugins-openai` at the matching version, if the worker imports it and nothing declares it

The base is `python:3.12-slim`. The image runs as UID 65534 and listens on port 8080. Run it read-only with `--tmpfs /tmp`. Dotfiles, virtual environments, `node_modules` and anything not imported stay out of the build context.

```sh
docker run -d --read-only --tmpfs /tmp --cap-drop ALL -p 127.0.0.1:8080:8080 \
  -e LIVETXT_KEY -e LIVETXT_TOKEN -e OPENAI_API_KEY livetxt:local
```

**Cloudflare target:** generates `wrangler.jsonc`, an edge Worker that checks the bearer token in constant time, a Durable Object that starts the container and probes its health, and the same container image. It runs `wrangler deploy --dry-run` and never publishes. The edge forwards only `LIVETXT_KEY`, `LIVETXT_TOKEN`, `OPENAI_API_KEY`, `LIVEKIT_URL`, `LIVEKIT_API_KEY` and `LIVEKIT_API_SECRET` to the container.

## `livetxt fix`

```sh
livetxt fix path/to/your_worker.py                  # print a migration prompt for the diagnostics
livetxt fix path/to/your_worker.py --agent claude   # let the Claude Code CLI propose the edit
livetxt fix path/to/your_worker.py --agent codex    # or the Codex CLI
```

`fix` does something only when `check` finds a problem. It copies the affected files to a staging directory, asks the chosen coding agent to migrate them and then verifies the candidate:

- **Default verification:** `livetxt check` passes on the candidate. The worker then starts in two fresh text processes with an offline model and carries state from one to the next.
- **Strict parity (optional):** `--voice-test T.py --text-test T.py` runs your own scripts against the original voice agent, the migrated voice agent and the migrated agent over cold text turns. Messages, outcomes, tool sequences and active agents must match.

Your original file is never modified. Review `.livetxt/review/migration.diff` and apply it yourself. `--candidate DIR` verifies a migration you prepared by hand.

> `--agent claude` and `--agent codex` send the staged source to that provider. Use them only where that's allowed. The default `prompt-only` contacts no service.

The migration rule is **one shared set of `Agent` classes and typed `userdata` for voice and text**. A blocking `await SomeTask()` becomes a handoff to a task agent, which stores its progress in `userdata` and hands back. Use `LIVETXT_CHANNEL == "text"` only for narrow edges, never to fork the agent.

## `livetxt chat`

```sh
export LIVETXT_TOKEN=...                     # same token the server uses
livetxt chat [--port 8080]                   # interactive; /quit to exit
livetxt chat --demo                          # scripted: hello, add 3, account, balance
livetxt chat --demo --restart CONTAINER      # also restarts a Docker container mid-run and checks the retry
```

The client streams each completed message, tool call and handoff as it arrives.

## Text policy

A JSON file passed with `--text-policy`. Use the same policy for `check`, `dev` and `deploy`.

```json
{
  "omit": ["transfer_to_human"],
  "guidance": "Offer a callback. Never promise a live transfer.",
  "escalate": {"transfer_to_human": "support"}
}
```

| Key | Effect |
| --- | --- |
| `omit` | Removes these decorated function tools from what the model sees, including after handoffs and `update_tools` |
| `guidance` | Appends text to the agent's instructions. Plain-string and structured `Instructions` both work. |
| `escalate` | For each omitted tool, adds a zero-argument `request_<tool>` tool. Calling it emits `{"type":"escalation","tool":...,"destination":...,"call_id":...}` for your backend to act on. No call or transfer happens. |

Guidance influences the model but can't guarantee what it says. Changing the policy invalidates existing state.

## HTTP API

### `GET /health`

Returns `200` when the server is ready.

### `POST /v1/run`

Headers: `Authorization: Bearer $LIVETXT_TOKEN` and `Content-Type: application/json`.

**Request**

| Field | Required | Type | Notes |
| --- | :---: | --- | --- |
| `conversation` | ✓ | string | Stable thread ID |
| `id` | ✓ | string | Unique per message. Reuse it only to retry. |
| `input` | ✓ | string | User text |
| `from` | | string | Standard text participant identity, defaults to the conversation ID |
| `to` | | string | Recipient bound to signed state. No SIP attributes are added |
| `metadata` | | object | Becomes `ctx.room.metadata` as JSON |
| `state` | | object or null | The previous response's `state`, unchanged |

**Response `200`**

```jsonc
{
  "messages": ["..."],                 // outgoing texts, in order
  "events":   [ /* see below */ ],
  "state":    { /* opaque, signed */ }
}
```

| Event `type` | Fields |
| --- | --- |
| `message` | `role` (`user` or `assistant`), `text` |
| `tool_call` | `name`, `arguments` (JSON string), `call_id` |
| `tool_output` | `name`, `output`, `error` (bool), `call_id` |
| `handoff` | `agent` |
| `escalation` | `tool`, `destination`, `call_id` |

The complete JSON Schema is in [`v1-run.schema.json`](v1-run.schema.json).

**Errors.** Each error has the body `{"error": "..."}`. An error never returns new state, so keep the previous one.

| Status | Meaning |
| ---: | --- |
| 400 | Invalid request: missing fields, duplicate JSON keys or a bad value |
| 401 | Missing or wrong bearer token |
| 409 | State signature, identity or retry conflict, such as the same `id` with a different input |
| 413 | Request or state too large. The request limit is 2 MB, and the state limit is 1.5 MB. |
| 422 | The agent did something text can't do: a realtime model, transfer, background audio or suspended task |
| 500 | Worker error |
| 503 | Cloudflare edge: container unavailable or outcome unknown. Retry with the same `id`. |
| 504 | The turn exceeded 90 seconds |

A tool may already have written to an external system before a 4xx or 5xx response. See [Retries](how-it-works.md#retries-and-duplicates).

### Streaming

Send `Accept: text/event-stream` with the same POST.

```
event: preview
data: {"type":"tool_call","name":"add",...}

event: preview
data: {"type":"message","role":"assistant","text":"Result 4"}

event: result
data: {"messages":[...],"events":[...],"state":{...}}
```

`preview` events are completed SDK items, such as messages, tool calls, tool outputs and handoffs. They are **tentative**, because a later failure can still discard the turn. Store only the final `result`. If an error happens after streaming starts, it arrives as `event: error` with `{"status":..., "error":...}`. LiveTxt streams per item, not per token.

## Python API

```python
from livetxt.core import run_turn

result = run_turn(
    "worker.py",
    {"conversation": "c1", "id": "m1", "input": "hello", "state": previous_state},
    key=signing_key_bytes,
    text_policy=None,          # optional path
    userdata_codec=None,       # optional path
    model_factory=None,        # optional trusted file exporting create_model(*a, **kw)
)
```

`run_turn` raises `livetxt.core.api.TurnError` with an HTTP-style `status`. The ASGI app is `livetxt.core.http.application(worker, key, token, max_workers=2)`. By default, each server runs at most two turns at once, and further requests wait in a queue.

## Environment variables

| Variable | Where | Meaning |
| --- | --- | --- |
| `LIVETXT_KEY` | server | HMAC key for state, at least 32 characters. Keep it stable across restarts. |
| `LIVETXT_TOKEN` | server, `chat` | Bearer token. It must differ from the key. |
| `LIVETXT_WARM_WORKERS` | server | `0` (default), `1` or `2` pre-imported one-shot workers |
| `LIVETXT_MODEL_FACTORY` | server | Path to a trusted Python file that supplies the LLM. See [`examples/text_model.py`](../examples/text_model.py). |
| `LIVETXT_CHANNEL` | your worker | Set to `text` inside LiveTxt and absent on voice |
| `LIVETXT_REQUEST_ID` | your worker | The current request `id`, for idempotent writes. Also available as `livetxt.request_id()` and `ctx.job.id`. |
| `OPENAI_API_KEY`, `LIVEKIT_*` | server | Passed through to your worker's model plugins as usual |
