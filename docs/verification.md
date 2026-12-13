# Evidence and compatibility

See [stateless execution](stateless.md) for the nested task transcripts, cold-restart ledger, Docker, Cloudflare Containers and Lambda tests. The matrix below covers the portable engine unless specified.

See [real inference and the full corpus audit](live.md) for the separate real-model tests.

## Text compatibility score

The [pinned results](corpus.json) cover **17 of 18 text-capable entrypoints** across local runtimes. Nine matched on both the local Worker and SDK. Five additional agents ran on the SDK alone. Three more required the offline SDK policy and remain blocked for deployment. One requires duplex decision events. Eleven of the original 29 depend on live media and fail both builds with a reason. The classification applies to each example's main behavior. An escalation request can make sense in text, while measuring a live audio track cannot.

Each example comes from the same SHA-256-checked archive of [LiveKit Agents 1.8.11](https://github.com/livekit/agents/tree/296f28b0198dea71211f9a5e5cb8187292ab896a/examples). The harness checks the extracted source hashes, sends HTTP turns through Wrangler's local Python Worker and the roomless SDK adapter, checks expected replies and compares active agents, public userdata, messages and tool arguments, outputs and error flags. The SDK-only runs are described below. Each accepted turn is retried with the returned state. A retry must preserve it and emit nothing. Model frames are scripted. A match covers the exercised path only. Both engines use LiveTxt's virtual room and channel semantics.

| Unmodified entrypoints | Exercised behavior |
| --- | --- |
| Basic, expressive, inference and homepage | Two turns each, including startup, packaged prompts, RPC registration and greeting suppression |
| Data capture | Separate name and email workflows across three turns each |
| Healthcare | Billing route, nested TaskGroup, name and birth date collection, return to the parent for an existing synthetic patient |
| SIP and Twilio warm transfers | Two turns each with one follow-up event, no connected call and a retry. A separate check verifies default denial for SIP. |
| MCP travel agent | Two turns with a real loopback MCP server and one airport lookup per engine. The SDK's own MCP client independently checks the result. A binding points the example at a stateless endpoint. A separate SDK check exercises the upstream demo booking server below. |

The additional OpenTelemetry example selected the SDK container in the automatic plan. It ran two HTTP turns on CPython with the real roomless SDK, including its own weather tool and duplicate suppression. A second run with `--text-model openai/gpt-4o-mini` transferred from Kelly to Alloy, used Alloy's weather tool and transferred back. The original Alloy uses a realtime model. This checks the generated text path using scripted inference. Trace export was pointed at loopback. Telemetry delivery, provider failover and realtime voice were outside this check. Wrangler dry runs built the basic agent as a direct Worker and the OpenTelemetry agent as a container-backed Worker. No cloud runtime was started.

Three LlamaIndex applications ran with `llama-index-core==0.12.52.post1` and their upstream text. The harness prepares a real vector index with test embeddings and bundles its JSON components. It moves the originals out of reach before either user turn. In retrieval mode a loopback provider inspects the final model context. In query mode the tool output includes the retrieved document. In chat mode the offline model streams the contextualized prompt. Each case checks a document marker and the current question on both turns, plus duplicate suppression. These are retrieval plumbing checks with test inference. They do not measure ranking quality or hosted model accuracy.

The survey ran all five tasks over eight user turns, then closed. The harness checks the SDK tool outputs, the evaluated CSV row from `aiocsv==1.4.0`, delivery once through `--append-event results.csv`, and no file on disk. The static `sdk_compiled` count uses default policy, which still rejects the survey's append. Its extra execution credit requires the explicit caller-owned output policy.

The three [offline SDK](reference.md#offline-sdk-exercise) applications use unchanged source, scripted model decisions and fresh processes with duplicate checks. These tests exercise the upstream tools and local state. They do not demonstrate deployment or external service access.

| Application | Verified behavior |
| --- | --- |
| Drive-through | Add medium fries, list the same generated order ID, remove that item |
| Front desk | Read the time, choose a slot from the example's fake calendar, suspend for email, resume the booking and check the appointment tag |
| Hotel reception | Load the policy markdown files, look up cancellation terms, record a follow-up in APSW memory, replay and retrieve spa hours |

GPT-Live Decisions stays in the denominator. The CLI refuses its duplex model because a turn-based replacement would lose the transcript decision callback.

From the project root, install the optional corpus dependencies in the development environment and the locked npm dependencies. The gate compares observed results with the checked-in scoreboard. Use `--output candidate.json` to produce a report for review.

```sh
uv pip install -e '.[test,corpus]'
npm ci
archive=$(mktemp)
curl -fsSL https://codeload.github.com/livekit/agents/tar.gz/296f28b0198dea71211f9a5e5cb8187292ab896a -o "$archive"
python tests/text_gate.py "$archive"
python tests/worker_soak.py
python tests/transfer_denial.py "$archive"
python tests/text_desk.py
```

The gate fails on a regression in a covered scenario. Unverified examples stay in the denominator. Use `--only healthcare/agent.py` on `tests/text_score.py` for a focused run. The static scan alone cannot award credit.

### Upstream flight progress

The unchanged travel agent runs with the SDK and the example's own FastMCP server on loopback port 8000. The server simulates a booking with a 70-second delay. The harness checks two progress messages, a generated confirmation, a weather lookup on a new request and duplicate suppression. No airline is contacted. The server uses MCP 1.x while LiveTxt uses MCP 2.x, so keep them in separate environments.

```sh
uv venv /tmp/livetxt-mcp1 --python 3.12
uv pip install --python /tmp/livetxt-mcp1/bin/python mcp==1.30.0
python tests/travel_progress.py "$archive" /tmp/livetxt-mcp1/bin/python
```

### MCP handoff checks

Run `python -m pytest -q tests/test_mcp_handoff.py` with the test dependencies. The protocol tests use real loopback MCP servers and scripted tool selections. An independent roomless LiveKit 1.8.11 session verifies the active tool names and actual results before and after a handoff. The converted worker exercises authenticated stateless Streamable HTTP on local workerd and both session-based Streamable HTTP and legacy SSE on the SDK engine. The tests check that a shared tool survives, a previous agent's private tool is denied and duplicate inputs produce no additional tool calls.

Further cases cover a nested task disabling inherited servers and returning to its parent, runtime tool replacement, an empty allowlist, duplicate names, a real local stdio subprocess and a custom result resolver. A separate JSON-RPC double serves multiple catalog pages, changes a tool schema and repeats a pagination cursor. These checks do not prove live provider authorization, hosted stdio availability or exactly-once execution after an ambiguous write. They add behavioral coverage without counting synthetic agents in the upstream score.

### Hosted inference on a local Worker

The [synthetic service desk](../examples/text_desk/worker.py) ran with OpenAI gpt-4o-mini on a release build of the local Worker (revision `82d09ce796a88992`). The first SMS-shaped request resolved the store and invoked `issue_reference`. After restarting Wrangler, a second request invoked `request_transfer` and repeated the original reference. The caller observed one follow-up request and no extra outputs on retries. Neither turn sent an SMS or placed a call. This is a separate provider check on that revision, outside the scripted score.

To opt in, make `OPENAI_API_KEY` available to the process and run `python tests/text_desk.py --openai`. This sends synthetic prompts to OpenAI and incurs API charges. The default test uses scripted inference. Neither command deploys.

## Reproduce

From the project root with Node 22 and uv available, run the following. Network access is needed to install dependencies and fetch Wrangler's Python runtime on a cold machine.

```sh
uv venv --python 3.12
. .venv/bin/activate
uv pip install -e '.[test]'
npm ci
python tests/verify.py
livetxt deploy examples/basic_agent.py --dry-run
sha256sum examples/basic_agent.py
```

Run `python tests/verify_stateless.py --containers` for the complete local suite, including the above verifier, the official basic agent on both engines, nested tasks, cold restarts, Docker, the local Wrangler-to-Docker route and the Cloudflare container dry run. Omit `--containers` to skip Docker-dependent checks.

To run the focused compatibility checks, use `python -m pytest -q tests/test_boundaries.py tests/test_parity.py tests/test_worker_binding.py tests/test_safety_and_tools.py tests/test_model_controls.py tests/test_relay.py`. These exercise the SDK adapter, portable CPython and a local Worker. The Worker test hands off between agents whose tools have the same display name, then checks which module actually runs after restoration. The boundary tests compare the first and second prompts sent to a local HTTP model, verify that per-turn retrieval content expires, and check that unawaited greetings and moderation replies arrive in the correct turn. A roomless SDK reference executes a typed ticket tool with a forward-referenced dataclass. Both generated engines execute the same operation with inline and imported schemas. The Python checks also cover nested task history, tool error recovery, ordered speech, provider selection, setup replay, typed data, preflight diagnostics and inbound transport validation.

An offline wheel install without the LiveKit SDK passed `livetxt relay analyze <entry> --agent rules`, `livetxt relay compile <entry>` and `livetxt relay verify <entry>` on temporary copies of `examples/shop` and `examples/approval`. Together they ran seven baseline and 24 proposed turns with cold execution, replay and retries. A separate verification with `--sdk` passed the same scenarios. The shop release matched the normal Python builder byte for byte. The models were scripted. No coding agent participated. See [Relay](relay.md) for the commands.

The verifier starts real local Workers on temporary loopback ports. It waits for Wrangler readiness and checks health. It generates fresh local test secrets, validates a release dry run, runs a loopback HTTP model double, starts the CPython and workerd scenarios and executes pytest. It removes temporary builds and terminates only its own process groups. No provider, LiveKit server, Redis, phone or Cloudflare account is needed. Run `python tests/oracle.py` with `PYTHONPATH=.` to inspect the raw SDK history. The test extra installs the SDK on the development machine. Direct Python Worker bundles exclude the SDK.

Verified on Linux arm64, CPython 3.12.3, LiveKit Agents 1.8.11, Node 22.23.5, Wrangler 4.173.1 and workerd 2026-12-08. Worker compatibility date 2026-06-01 with `python_workers` and `disable_python_external_sdk`. The latter selects workerd's bundled Python SDK for dependency-free builds. Pydantic builds use pywrangler 1.17.10, its external SDK, and a separate module root so the build virtual environment stays out of uploads. The initial attempt without it failed loading `workers`. Revalidate that choice when upgrading. See [Cloudflare Python internals](https://developers.cloudflare.com/workers/languages/python/how-python-workers-work/), [package support](https://developers.cloudflare.com/workers/languages/python/packages/) and [platform limits](https://developers.cloudflare.com/workers/platform/limits/).

The December 12 run passed 135 pytest cases in addition to the standalone SDK, transport, upstream and release checks. The measured 50-turn local sequence had a median of 30.9 ms and a maximum of 56.0 ms, including HTTP and serialization with deterministic inference. These numbers exclude cold startup and provider latency. The Lambda tests execute generated ZIPs locally against Function URL v2 events with both engines, including a denied request and two authorized tool calls.

### Multi-module customer support

Run `python -m pytest -q tests/test_workflows.py`. The six-turn support test builds an AgentServer application with an external prompt, a customer dataclass and a lazily imported refund specialist. The same SMS-shaped requests go through portable Python, local workerd and the SDK engine. The test checks order lookup, moderation without inference, handoff reply order, explicit approval, refund submission, duplicate delivery and return to triage. It asserts one setup read, one refund write with an idempotency key, eight model requests and a closed conversation on each runtime. Both the model and the order service are loopback doubles.

### Longer Worker conversations

Run `python tests/worker_soak.py` to reproduce 650 HTTP requests on a local Worker. Ten threads drive 40 independent conversations with 10 tool turns and one duplicate each. A separate conversation runs 200 tool turns and 10 duplicate retries. Each request checks the running total or verifies that retrying the last committed ID returns identical state and no outgoing events. The longer conversation ended with 243,330 JSON characters of state in the local run. The prior run used 182,294 characters before history items gained IDs. Store the latest committed state and enforce request size limits. Payload size depends on the agent and transcript. These checks use simulated inference and a single caller per conversation. They do not measure remote isolate memory or protect against concurrent writes to a shared state store.

## Additional compatibility checks

Run the following commands from the project root. The last two commands use an unmodified local checkout of the public examples. The test verifies each source digest before and after execution. All model decisions in these examples use deterministic frames.

```sh
python -m pytest -q tests/test_conformance.py
python tests/workerd_conformance.py
python tests/upstream_close.py
git clone https://github.com/livekit-examples/python-agents-examples.git ../python-agents-examples
git -C ../python-agents-examples checkout --detach 2d0b212b2dfefd46f32eabfd49b03938f4872048
python tests/upstream_conformance.py ../python-agents-examples
python tests/upstream_state.py ../python-agents-examples --workers
```

The standalone `upstream_close.py` check hash-verifies the upstream basic agent and compares greeting, weather lookup and farewell against a continuous LiveKit Agents 1.8.11 session. It runs release bundles on local workerd and both CPython engines with a scripted loopback OpenAI endpoint. It compares conversation history, tool arguments, outputs and closure, checks retries and refuses late input. The reference records the shutdown request and skips room deletion. This test uses no live model or phone service.

The six fast examples exercise a tool with random output across a cold restart and shutdown from inside a tool. Four portable examples exercise content moderation, model output rewriting and participant-based instructions. These checks execute seven turns in total. The separate local workerd tests cover UTF-8 asset inclusion, invalid state before streaming, a default model delta and the reply before an agent handoff.

The separate state-tracking run uses a single roomless LiveKit 1.8.11 session as the reference. It runs nine turns through portable Python, the cold SDK adapter and local workerd. It exercises all seven exposed tools, including nested reply generation and a handoff to another instance of the same class. It compares activation events, arguments, outputs, user and assistant history, messages and userdata on each turn. Workers also receives duplicate and changed retries. The source defines a summary class without a reachable transfer to it. This check gives no coverage for that class. Audio construction and model inference are simulated.

The [conformance tests](../tests/test_conformance.py) inspect the actual messages received by a loopback model server. They check that a new agent sees its explicit summary and that a task with no supplied context cannot see the parent prompt. The complete session transcript remains in caller-owned state. The signed state must stay private even when a model sees only part of the conversation.

## Multi-agent and repository verification

The suite runs [the same shop modules](../examples/shop/) in a long-lived roomless LiveKit session, a generated CPython HTTP service and a generated Worker. The SDK uses an offline LLM stream. Each HTTP turn uses a fresh entrypoint namespace, a signed prior snapshot and the equivalent model decision. The comparison checks all six tool outputs, seven assistant messages, the active class and accumulated quantity after each turn.

| Decision | Active agent | Quantity |
| --- | --- | ---: |
| Route to ordering | Ordering | 0 |
| Add two | Ordering | 2 |
| Add three | Ordering | 5 |
| Return to original router | Router | 5 |
| Open ordering again | Ordering | 5 |
| Add one | Ordering | 6 |

The ordering tool imports the sales package only when invoked. Its agent requires constructor arguments, retains its parent, and compares object identity between the cart in its own fields and the cart in typed session userdata. A regression test reproduced a 422 when imported classes were absent on resume. Restoring the names of previously executed local modules fixed it. The trace does not assert all internal SDK events or policies.

The following additional fixtures are unmodified files from LiveKit. [Recorded SHA-256 values](../tests/upstream.sha256) detect edits. The older examples are from [the 1.2.18 source tree](https://github.com/livekit/agents/tree/3190f4af55a52f143261b2f469d925b09a6898a1/examples/voice_agents). The newer examples are from [the 1.8.11 tree](https://github.com/livekit/agents/tree/296f28b0198dea71211f9a5e5cb8187292ab896a/examples). All use the included upstream license. The SDK oracle version remains 1.8.11.

| Example | Local workerd coverage |
| --- | --- |
| Basic voice agent | Tool execution, SDK comparison and loopback provider protocol |
| multi_agent | Intro to parameterized story agent, next turn, retained personalized instructions, voice deletion blocked with 409. The realtime provider is simulated. |
| annotated_tool_args | Enum conversion, Literal constraints, Annotated optional integer and rejection of invalid inputs |
| dynamic_tool_creation | Runtime Pydantic model, dynamically generated enum, temporary tool added by llm_node and rejection of malformed course data. Also exercised on CPython. |
| expressive | Separate protocol module, prompt.md inclusion, metadata validation, virtual participant attributes and greeting once |
| primitives/echo-agent | Expected rejection by static inspection because the core function requires RTC audio tracks. No text success claimed. |

For new repositories, run `livetxt check worker.py`, then `livetxt test worker.py --cases path/to/turns.json`. A static report cannot establish runtime coverage. The included transcripts use simulated models. No private application repository was inspected.

## What ran

The official [basic agent at 296f28b](https://github.com/livekit/agents/blob/296f28b0198dea71211f9a5e5cb8187292ab896a/examples/voice_agents/basic_agent.py) came from tag `livekit-agents@1.8.11`. Its SHA-256 is `f0dd3e16159e02f8441b7aea20194a9a8434f848982f2107ecde7bb2d5f59b82`. The example and its [Apache license](../examples/LICENSE) are preserved. The hash is asserted before and after the comparison.

The Worker executes that file under its own imports. The SDK reference imports the same agent class and subclasses it for offline inference. On resume the reference suppresses a second on-enter greeting and restores the prior agent chat context through the SDK's dictionary API. A dummy LLM raises if any real provider call is attempted. The comparison covers user and assistant text, tool name, parsed arguments, output and error flag. It excludes generated identifiers, timestamps, metrics, system and configuration records. The real SDK also parses the returned Worker history. This does not imply byte-identical SDK state or event ordering.

A separate local HTTP model double checks that the Worker sends the agent's actual instructions, greeting request, inferred tool schema and tool output back over HTTP. It chooses Oslo instead of the London arguments in the direct-frame test. The agent's Python implementation supplies the weather output in both cases. The second agent performs arithmetic and changes agent class on both runtimes. An early run incorrectly issued a second generation after an agent-only handoff. The SDK trace showed that the handoff itself ended that generation. The regression test checks the message sequence, count and active class.

Wrangler reported 96.50 KiB of source and 23.61 KiB gzip for the portable worker.py release (9b3651afff28fd00). The Cloudflare Containers approval dry run reported 2.59 KiB and 1.16 KiB gzip for its separate edge Worker. That figure excludes the container image. An earlier Pydantic dynamic-tool build measured 6267.26 KiB and 1771.36 KiB gzip.

The release bundle was byte-compared with the generated Python entrypoint and exercised with local bindings. Unauthorized POST returned 401, authenticated arithmetic succeeded and simulated frames returned 403. These figures measure uploaded source. They exclude the platform Python runtime and snapshot. The local SDK environment occupied about 349 MiB on disk, including native RTC FFI, blingfire and inference libraries. The dependency-free Worker ships no pip packages. The dynamic tool bundle includes the WebAssembly build of Pydantic Core. Disk size, upload size and isolate memory are different measurements.

Cloudflare documents a 128 MB isolate budget shared across concurrent requests and a one-second startup limit. Python Workers use Pyodide and deployment snapshots. Local success and a Wrangler dry run cannot establish edge startup, CPU or memory compliance. Verify snapshot creation, resource headroom, real model latency, cancellation and load on an authorized staging deployment before production use.

## Feature matrix

| Area | Verified behavior | Remaining gaps |
| --- | --- | --- |
| Loading | Package traversal, relative and lazy imports, embedded text assets, unchanged source digest, both AgentServer and legacy WorkerOptions registration | Computed import paths, custom loaders and arbitrary PyPI/native dependencies. Known native dependencies fail at build, other unsupported imports can fail at turn time. |
| Isolation | Each request gets a new entrypoint and sibling namespace, import function and session. Twenty parallel identities each ran two turns. | This assumes trusted code. Standard library modules and compatibility classes are shared. Mutating shared libraries or logging configuration can leak across requests. |
| Lifecycle | Virtual connect, participant, metadata, prewarm, greeting once, callbacks, explicit end, exit and restored specialist | No long-lived processes. Resume restores supported fields and references using module-qualified classes. Arbitrary closures, background work, clients and dynamically defined classes may fail. Startup speech is suppressed on resume. |
| Models | Async generator llm_node, text chunks, function calls, simulation, loopback Chat Completions HTTP, real local Qwen inference | Live provider credentials, original LiveKit Inference routing, other providers, advanced model settings, multimodal input and provider token streaming remain unverified or unsupported. |
| Tools | Decorated sync/async call path, RunContext injection, basic schemas, sequential steps, ToolError, mutation callback, agent-only and tuple handoffs, sequential nested AgentTask approval and rejection | Some Pydantic, enum and nested model cases work. Mixed text and tool calls are supported. The portable engine runs a batch sequentially. Parallel execution and TaskGroup are unsupported. Some SDK options are accepted without effect. |
| State | Signed history, nested dataclass userdata, agent graph and shared references, bounded replay, divergence rejection, SDK history parsing, tamper and cross-channel denial, same-ID replay, concurrent SQLite inbox | No automatic stale-state detection without caller storage, no migration across source revisions, no external exactly-once guarantee. |
| Channels | JSON, generic webhook, SMS and WhatsApp form input, virtual phone attributes, SSE deltas and terminal result | No live transport, provider verification, delivery confirmation, media, RTC, SIP or real call control. Voice termination and explicit transfer requests fail closed. |
| Cancellation | Discard an incoming turn against prior state, interrupt queued speech | No cross-request interruption, in-flight provider cancellation or rollback. |
| Reliability | Malformed tool requests, runtime failure, 50 serial state round trips, 20 concurrent callers, eight simultaneous duplicate submissions | Add hostile payload limits at ingress, streaming backpressure, longer soak tests, crash recovery and provider retry policy before handling production traffic. |

## Design references

The [0.x worker](https://github.com/Nisarg38/livetxt/blob/d4f654b34128a550a90c3763e4f6ca5b765a691a/livetxt/worker.py) captured sessions using timing delays. The 2.0 request-local loader executes the developer's Python in the isolate and substitutes a limited compatibility surface. It never installs a global AgentSession patch. Deterministic queue draining replaces timing delays. The [upstream-managed state discussion](https://community.livekit.io/t/using-livekit-agents-for-a-stateless-text-only-endpoint-with-upstream-session-management/2262), [SDK agent implementation](https://github.com/livekit/agents/blob/296f28b0198dea71211f9a5e5cb8187292ab896a/livekit-agents/livekit/agents/voice/agent.py) and [tool documentation](https://docs.livekit.io/agents/logic/tools/) informed the contract. The installed SDK is the behavioral reference for tested paths.
