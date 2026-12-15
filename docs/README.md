# LiveTxt documentation

New to the project? Read the [main README](../README.md) first, then [How it works](how-it-works.md).

## Start here

| Doc | What's in it |
| --- | --- |
| [How it works](how-it-works.md) | The turn lifecycle, the virtual room, state, retries, voice and text in one codebase, and why we built it this way |
| [CLI and HTTP reference](cli.md) | Every command, flag, endpoint, event type, status code and environment variable |
| [Results](results.md) | What we tested, the numbers, what isn't proven yet and how to reproduce it |

## Going deeper

| Doc | What's in it |
| --- | --- |
| [Limits](limits.md) | Exact behavior for each unsupported or partly supported feature: realtime models, media, tasks, userdata, handoffs, size limits, retries and streaming |
| [SDK proposal (RFC)](upstream.md) | Every LiveTxt workaround that touches the LiveKit SDK, and the public SDK change that would remove it |
| [SDK release evidence](sdk-gate.md) | Full upstream comparison method, per-example results and the history of fresh-install checks |
| [LiveKit demo guide](livekit-pitch.md) | A three-minute walkthrough script: Docker demo, voice loop, live LLM and migration |
| [Presentation deck](livekit-deck.pdf) | Read the seven slides on GitHub, download the [PowerPoint](livekit-deck.pptx) with presenter notes or open the [interactive HTML](livekit-deck.html) locally. |
| [Managed hosting idea](hosting.md) | A possible hosted offering, with direct deployment always staying available |
| [`v1-run.schema.json`](v1-run.schema.json) | JSON Schema for `/v1/run` requests, responses and errors |

## Raw data

| File | Contents |
| --- | --- |
| [`sdk-matrix.json`](sdk-matrix.json) | Per-example upstream comparison results for both SDK versions |
| [`openai-e2e.json`](openai-e2e.json) | Per-turn timings, tools and state from the OpenAI Docker test |
| [`worker-pool.json`](worker-pool.json) | Per-turn latency, memory and state size for the benchmark runs |

## Legacy and experimental

These pages describe the **earlier approach**, which reimplemented the LiveKit API so it could run inside a Cloudflare Python Worker. They also cover the replay, receipts and Relay tooling built around it. The code still exists in a source checkout under `livetxt legacy`, but **it is not part of the shipped package**. [How it works § Why this design](how-it-works.md#why-this-design) explains why the project moved to the real SDK.

| Doc | Topic |
| --- | --- |
| [legacy.md](legacy.md) | Overview of the legacy engines and targets: Workers, Python, AWS and others |
| [reference.md](reference.md) | Legacy CLI and HTTP reference |
| [stateless.md](stateless.md) | Snapshot and replay execution model |
| [actions.md](actions.md) | Recovering writes and MCP mutations after a lost response |
| [relay.md](relay.md) | Offline reconstruction of suspended workflows |
| [live.md](live.md) | Local-model playground for the legacy engines |
| [verification.md](verification.md) | Compatibility evidence for the legacy engines |
| [milestones.md](milestones.md) | Scoring method for application-level milestones |
| [corpus.json](corpus.json) | Legacy per-agent results |
