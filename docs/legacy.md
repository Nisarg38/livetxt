# Optional legacy engines
> These engines require an editable repository checkout. The SDK wheel and source archive omit them. Prefix all legacy CLI commands with `livetxt legacy` in place of `livetxt`. See the [main README](../README.md) for the current default and the [docs index](README.md) for context.

**Run a LiveKit Python agent over text, one HTTP request at a time.**

LiveTxt packages your existing agent entrypoint for text conversations. Keep running the same source with LiveKit for voice. For text, your server sends a message and the previous state. LiveTxt returns replies, tool events and the next signed state. No active room or per-user process needs to survive between requests.

**Legacy** · [Compatibility](verification.md) · [Optional Relay checks](relay.md) · [HTTP API](reference.md#http-contract) · [PolyForm Noncommercial 1.0.0](../LICENSE)

> Free for noncommercial use. Commercial use outside the license’s permitted purposes requires [prior written permission from Nisarg Patel](../COMMERCIAL-LICENSE.md). LiveTxt is source-available and independent of LiveKit.

Agents that keep private conversation memory in SQLite can use the [SDK database binding](reference.md#conversation-private-sqlite). Shared business records still need a caller-owned store.

## Run it locally

Use Python 3.12, [uv](https://docs.astral.sh/uv/), Node.js 22 and npm. Install from this checkout for the legacy CLI. The included [offline agent](worker.py) needs no provider key, Cloudflare account or LiveKit server. Initial dependency and runtime downloads require internet access.

```sh
git clone https://github.com/Nisarg38/livetxt.git
cd livetxt
uv venv --python 3.12
. .venv/bin/activate
uv pip install -e .
npm ci
livetxt dev worker.py
```

In another terminal, send a turn to the local Cloudflare Workers runtime.

```sh
curl -fsS http://127.0.0.1:8787/v1/run \
  -H 'Content-Type: application/json' \
  -d '{"conversation":"demo","id":"1","input":"add 7","metadata":{"store":"Corner Shop"}}'
```

The `messages` field should contain `["Welcome to Corner Shop", "Result 7"]`. Save the complete `state` object on your server. Include it with the next message, keep the conversation ID and choose a new request ID. The [SQLite caller](../examples/caller.py) demonstrates retries, an outbox and [durable records from write-only module lists](reference.md#persist-an-append-only-list).

## Try your own agent

Replace the example path with the file that starts your LiveKit agent. The CLI follows reachable local imports and leaves the original files untouched.

```sh
livetxt check examples/shop/worker.py
livetxt test examples/shop/worker.py --cases examples/shop/turns.json
```

`check` flags known import and runtime gaps without running your code. `test` starts a local runtime and plays a [conversation transcript](../examples/shop/turns.json). The transcript supplies model decisions. Your Python tools actually run, so use test services and data.

### If your agent uses a realtime model

Run `livetxt deploy worker.py --plan` first. The CLI reports the file and line for recognized realtime models. If the agent only needs text generation, try a text model in the generated bundle. Your voice source stays unchanged.

```sh
livetxt check worker.py --text-model openai/gpt-4o-mini
livetxt dev worker.py --text-model openai/gpt-4o-mini
livetxt deploy worker.py --text-model openai/gpt-4o-mini --dry-run
```

Choose a model your provider supports and configure its credentials separately. The option covers [simple inline model settings](reference.md#realtime-models). A live transcript, duplex decision callback or audio stream needs a different implementation. An SDK container cannot supply these inputs.

### Local playground

For a browser conversation with real inference, follow the [local model setup](live.md). With a tool-capable model named `qwen3` listening on port 18921, run the following after stopping the offline demo.

```sh
livetxt play examples/shop/worker.py --model qwen3
```

Open [the playground](http://127.0.0.1:8787/). Ask to start an order, add three units, then return to the previous agent. The [six-module shop](../examples/shop/) passes a shared cart between two agents. The playground shows tool calls, the active agent and how state was saved.

## Choose a runtime

Run `livetxt deploy worker.py --plan` to see the automatic choice and its reason. Deployment prefers a direct Worker. If the portable checks fail, it tries the SDK on Cloudflare Containers, which can incur additional charges. Pin `--target workers` to forbid a container fallback. Use `--dry-run` to build without publishing. Local development defaults to a direct Worker.

| Target | What runs | Local check |
| --- | --- | --- |
| `workers` (default) | Python inside a Cloudflare Worker with a lightweight LiveKit compatibility layer | `livetxt deploy worker.py --dry-run` |
| `python` | CPython HTTP service | `livetxt dev worker.py --target python` |
| `docker` | Local Docker container | `livetxt build worker.py --target docker` |
| `aws` | Lambda ZIP with host-supplied dependencies | `livetxt deploy worker.py --target aws --dry-run` |
| `aws-image` | Lambda image with the AWS runtime client | `livetxt deploy worker.py --target aws-image --engine sdk --dry-run` |
| `cloudflare` | Worker routing to Cloudflare Containers | `livetxt deploy worker.py --target cloudflare --engine sdk --dry-run` |

[MCP tools](reference.md#mcp-connections-and-handoffs) can belong to a session, an individual agent or a nested task. For legacy SSE, stdio and session-based MCP, install `uv pip install -e '.[sdk,mcp]'` and run `livetxt dev worker.py --target python --engine sdk`.

If your worker directly launches a Python MCP module and you already host equivalent tools over stateless Streamable HTTP, preview the [explicit service mapping](actions.md#map-a-python-mcp-client-to-an-http-service) with `livetxt deploy worker.py --mcp-http shop.server --plan`. This selects the SDK container and keeps the agent source unchanged.

For agents that read a prepared index or export CSV, see [bundled files and caller-owned output events](reference.md#sdk-data-files-and-output-events).

For the real roomless LiveKit SDK on CPython, install `uv pip install -e '.[sdk]'` and add `--engine sdk`. The SDK runner starts a fresh interpreter per turn. A direct Worker uses the portable engine. See [state and deployment details](stateless.md) for requirements and tradeoffs.

**Publishing a Worker** with `livetxt deploy worker.py` uses Wrangler's configured Cloudflare account and can replace a Worker with the same name. Review the dry run first. Configure separate `LIVETXT_KEY` and `LIVETXT_TOKEN` secrets before sending traffic. See the [deployment reference](reference.md#build-and-deployment) for provider settings, authentication and supported targets.

## Compatibility and safety

- The HTTP API accepts chat, webhook, SMS and WhatsApp inputs. Your application verifies channel signatures and delivers the replies. Direct Workers also support event streaming. [Signed text sessions](actions.md#bind-text-turns-to-an-authenticated-customer) let your caller bind each turn and its writes to a customer without creating a voice room.
- The portable runtime switches between snapshots and bounded replay. The SDK engine replays. Tools and setup code can run more than once. Use downstream idempotency keys, serialize updates per conversation and atomically commit state with outbound messages. A cooperating service can [recover an HTTP write](actions.md) or [an MCP mutation](actions.md#signed-mcp-mutations) after a lost response.
- State is signed and readable. Keep it on a trusted server. Both modes cap conversations at 256 accepted requests or 500,000 encoded state characters, whichever comes first. Source changes can invalidate saved state.
- For agents that use LiveKit’s `EndCallTool`, opt into [text-only closure](reference.md#closing-a-text-conversation) with `--end-call close`. The default refuses the voice operation.
- RTC media, live call transfers, arbitrary native packages and long-lived background tasks require separate integration. Existing agents are not guaranteed to work unchanged.

**17 of 18 text-capable upstream agents** ran unmodified in [scripted local conversations](verification.md#text-compatibility-score). Nine matched across local Workers and the roomless SDK. Five more ran on the SDK with dependencies or output policies. Three required offline simulation and remain blocked for deployment. GPT-Live Decisions requires live transcript events. Eleven other entrypoints require live media and are rejected at build time. See the [per-agent results](corpus.json) and the [separate OpenAI tool and restart test](verification.md#hosted-inference-on-a-local-worker).

## Verify and contribute

```sh
uv pip install -e '.[sdk,test]'
python tests/verify_stateless.py
```

Add `--containers` to include Docker, the local Lambda runtime test and a Cloudflare Containers dry run. [Real-model tests](live.md#what-was-exercised) run separately. Remote deployment and real messaging delivery have not been verified.

Found an incompatibility? [Open an issue](https://github.com/Nisarg38/livetxt/issues/new) with a minimal reproducible agent, the command, runtime versions, expected behavior and sanitized output. Remove credentials, signed state, phone numbers and customer data.

## Moving from 0.x

2.0 replaces `execute_job()` and the earlier HTTP worker with a CLI and the versioned [turn API](reference.md#http-contract). Existing integrations should stay on their current version until their transcripts pass. The [previous source and license](https://github.com/Nisarg38/livetxt/tree/d4f654b34128a550a90c3763e4f6ca5b765a691a) remain available. The [PolyForm Noncommercial License 1.0.0](../LICENSE) covers original LiveTxt materials in this revision. Third-party examples retain [their own licenses](NOTICE).
