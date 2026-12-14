# SDK release evidence

**Zero-edit baseline.** On 14 December 2026, both SDKs matched on 10 of 18 upstream examples (55.6%). Each passing example completed two turns. Both supplemental handoff examples also matched on each version. No hosted provider or live room is required for this comparison.

The full comparisons used the gate revision recorded in each matrix row and ran in network-disabled, read-only containers. Each run verified the 29-entrypoint inventory and rechecked all 83 Python files after the comparisons. Both runs returned status 1 for eight expected refusals and reported zero unexpected failures. The separately configured healthcare and front-desk lookups matched on both SDKs.

The [machine-readable results](sdk-matrix.json) agree across versions. Each archive run recorded 20 matched turns, 34 scripted model calls, six tool calls and one expected tool error. The two supplemental examples exercise handoffs separately.

| First request outcome | Examples per SDK | Interpretation |
| --- | ---: | --- |
| Matched through the final turn | 10 | Seven used the offline model factory alone. Three also used retrieval doubles. |
| Required media refusal | 4 | One background audio player, one realtime model and two phone transfers. Returning success would fail the comparison. |
| Compatibility gap | 4 | Two workers suspend tasks across messages. Front desk needs a calendar codec. Healthcare needs application state and an explicit policy for its transfer tool. |

The configured lookup results stay outside the ten matches. Booking still suspends a task and a transfer still needs live media. All six tests of refusal classification and event counting passed on each SDK.

An earlier run without tool schema comparison returned status 2 on 1.9.2. The continuous basic-agent reference exceeded 35 seconds while other suites ran on the same two CPUs. The full schema comparison and a separate isolated run of the concurrent basic-agent example both passed with that timeout unchanged.

The fixture is the same [LiveKit Agents examples archive](https://codeload.github.com/livekit/agents/tar.gz/296f28b0198dea71211f9a5e5cb8187292ab896a) for both SDKs. The list is frozen in [gate.py](../tests/core/gate.py) and includes all 18 text candidates from the 29 entrypoints. Eleven media-only entrypoints were excluded before testing. A later discovery of a realtime or telephony dependency stays in the denominator. The current SDK was resolved from [PyPI](https://pypi.org/project/livekit-agents/1.9.2/).

| Unmodified example | 1.8.11 | 1.9.2 |
| --- | --- | --- |
| data_capture_sim | Suspended GetNameTask | Suspended GetNameTask |
| drive_thru | Background audio refused | Background audio refused |
| expressive_agent | Pass | Pass |
| frontdesk | FakeCalendar userdata | FakeCalendar userdata |
| healthcare | Warm transfer refused | Warm transfer refused |
| homepage | Pass | Pass |
| hotel_receptionist | Pass, policy lookup | Pass, policy lookup |
| inference | Pass | Pass |
| survey | Suspended IntroTask | Suspended IntroTask |
| voice_agents/basic_agent | Pass | Pass |
| voice_agents/gpt_live_decisions | Realtime refused | Realtime refused |
| voice_agents/llamaindex-rag/chat_engine | Pass | Pass |
| voice_agents/llamaindex-rag/query_engine | Pass | Pass |
| voice_agents/llamaindex-rag/retrieval | Pass | Pass |
| voice_agents/mcp/mcp-agent | Pass | Pass |
| voice_agents/otel_trace | Pass, Kelly text route | Pass, Kelly text route |
| warm-transfer/twilio_connector_warm_transfer | Phone transfer unavailable | Phone transfer unavailable |
| warm-transfer/warm_transfer | Phone transfer unavailable | Phone transfer unavailable |
| **Matched** | **10/18** | **10/18** |
| Additional state_tracking example | Pass | Pass |
| Additional agent_transfer example | Pass | Pass |

### Optional Relay workflows

On 14 December 2026, all four scripted workflows matched a continuous SDK session on 1.8.11 and 1.9.2. Each SDK completed 23 cold turns. These are separate offline simulations. They do not raise the default 10/18 score or demonstrate safe production retries for side effects.

| Workflow | Turns per SDK | End condition |
| --- | ---: | --- |
| Front desk | 4 | Selected a real offer from the example's generated calendar, collected email, booked once and removed that slot. |
| Healthcare | 7 | Found the synthetic patient, selected a doctor and time, recorded a reason and checked the appointment and remaining availability. |
| Data capture | 4 | Confirmed a name and returned to the waiting parent agent. |
| Survey | 8 | Completed the task group, evaluated the summary and checked one disposable CSV row. Required a test workaround. |

The checkout-only harness uses the pinned archive above and scripted model responses. The booking runs now checkpoint completed work, replaying only the unfinished part in isolation. Other simulations rerun the scripted prefix. The booking fixtures restore the original generated inputs in place before processing user messages. Front desk cannot push UI updates without a room and healthcare transfer was never selected. On both SDKs the original survey fails at evaluation because the last context item is an AgentConfigUpdate. The test reproduces that exception first and then adjusts the example's summary view in both processes. See the checkout's `docs/relay.md` for the comparison procedure.

On both SDKs the checkpointed booking runs stored exactly one appointment each in a caller-owned SQLite table. The harness reopened the database and resubmitted each original request without state, requiring the exact saved response with no worker or commit call. Changed retries returned 409. The final follow-up restored both the appointment and updated availability from a completed checkpoint with an empty replay list. Separate tests injected a transaction failure and simultaneous duplicate submissions. These checks cover local SQLite effects only.

### CLI and container inference

At `a86f3aa`, [cli_inference.py](../tests/core/cli_inference.py) exercised the unmodified transfer worker through authenticated `POST /v1/run`. Before the adapter fix, SDK 1.8.11 exhausted four attempts without sending a completion because the roomless context lacked `room.isconnected()`. This was invisible to the scripted model tests.

| Target | Cold HTTP turns | Identical Chat Completions request bodies | Duplicate submissions with no extra completion |
| --- | ---: | ---: | ---: |
| CLI, SDK 1.8.11 | 4 | 4 | 4 |
| CLI, SDK 1.9.2 | 4 | 4 | 4 |
| Generated Docker image, SDK 1.8.11 | 4 | 4 | 4 |

Each CLI process or container served one turn and its retry. Every run used synthetic credentials, disabled external networking and LiveKit's real `inference.LLM` with `LIVEKIT_INFERENCE_URL` pointing at a loopback HTTP fixture. The fixture supplied streaming responses. No model factory or plugin substitution supplied the text model. The independent continuous session used the same SDK version, the upstream `ShortAgent` class and the same inference model. Both hosts settled the initial greeting before the first input. The comparison checks every request body including prompts, tools and settings, projected history including tool outputs and both transfers, and the active class. It separately checks the opaque inference job header and original Unicode state ID. Hosted gateway authentication, model quality and network latency remain untested by this fixture.

Run with the README’s pinned file and voice dependencies. Use SDK 1.8.11 for the image comparison to match the packaged version.

```sh
python tests/core/cli_inference.py agent_transfer.py
livetxt package agent_transfer.py --out .livetxt/transfer
docker build -t livetxt-transfer:local .livetxt/transfer
python tests/core/cli_inference.py agent_transfer.py livetxt-transfer:local
```

Wrangler dry run also passed on this worker. This additional check uses the supplemental transfer example and leaves the archive count unchanged.

### Switching classes in both directions

At `e439eca` we ran LiveKit’s [agent_transfer.py](https://github.com/livekit-examples/python-agents-examples/blob/2d0b212b2dfefd46f32eabfd49b03938f4872048/docs/examples/agent_transfer/agent_transfer.py) unchanged. Its tool calls `session.update_agent()` directly. The file belongs to the Python examples repository, outside the 18-file SDK archive selection. SHA-256 was `8466d8264a7b671f70795945998d89fd9bd197f0ef499963e8a3319322c60324`.

| Turn | Observed behavior | Active class at completion |
| --- | --- | --- |
| 1 | Initial greeting, successful tool call, handoff and new greeting | LongAgent |
| 2 | Ocean answer without another greeting | LongAgent |
| 3 | Successful tool call, reverse handoff and new greeting | ShortAgent |
| 4 | Sky answer without another greeting | ShortAgent |

On both SDKs, the continuous session and the four separate worker processes agreed on the ordered events, active instructions, model inputs and histories. Additional assertions check the two successful tool outputs and the greeting sequence. Both SDKs passed the offline demo, local Responses API stream, Silero prewarm and original console import. Only the NPC demo has been run against a hosted provider. The generated SDK 1.8.11 image ran the transfer demo with a read-only filesystem and external networking disabled. Wrangler completed its dry run.

To repeat the image check from the repository root, obtain `agent_transfer.py` using the README. The last command supplies only the demo driver through stdin. The worker and runtime are in the image.

```sh
livetxt package agent_transfer.py --out .livetxt/transfer
docker build -t livetxt-sdk:transfer .livetxt/transfer
docker run --rm --network none --read-only --cap-drop ALL --tmpfs /tmp \
  -i livetxt-sdk:transfer sh -ec 'cat >/tmp/demo.py && python /tmp/demo.py app/agent_transfer.py' < demo.py
```

### Hotel container and project dependencies

At `3cc9b52`, the generated SDK 1.8.11 image installed the unmodified hotel worker's adjacent project dependencies, including APSW 3.54.1.0. Earlier contexts omitted APSW. The generated context included all 20 Markdown policies. Wrangler completed its dry run. To repeat from the pinned examples archive, run

```sh
livetxt package /path/to/examples/hotel_receptionist/agent.py --out .livetxt/hotel
docker build -t livetxt-sdk:hotel .livetxt/hotel
python tests/core/hotel_image.py livetxt-sdk:hotel
```

The [hotel test](../tests/core/hotel_image.py) ran the image's default ASGI command under Docker with a read-only filesystem and external networking disabled. The unchanged worker used the SDK inference client with a loopback streaming endpoint and synthetic keys. Two HTTP turns returned the greeting, cancellation policy and follow-up. The actual tool output exactly matched the body of `cancellation.md`. The database fingerprint stayed stable. Repeating the first ID after the second response recovered the first messages and events with the newer state.

The four main inference request bodies matched those of one continuous SDK session with the same agent, database seed and session tool. This includes the policy schema, messages and tool result. The harness supplies empty suggestions for the auxiliary UI model and excludes those calls from comparison. No hosted inference, live UI or booking was tested. This strengthens evidence for the existing hotel match without changing the example count.

On 1.8.11 and 1.9.2, 12 packaging, dependency and SDK boundary checks passed. The transfer check also passed on both versions with the voice extra installed after the streaming fixture was shared between the two tests.

### Configured front desk

Both SDKs matched three completed text turns using the unchanged front desk plus the [49-line test codec](../tests/core/frontdesk_codec.py). The default worker still refuses opaque calendar state. This configured check adds no baseline credit.

The first turn listed a month of available slots. The second listed two weeks. The third returned the original tool error for an unknown ID. For the continuous SDK comparison, the harness supplied the randomly generated availability from the first process as a common calendar input. The reference built its own offer map. The comparison includes slot IDs, tool outputs, offered ID order, model inputs and both histories.

On turn four the model selected a slot present only in the first listing. The continuous session entered `GetEmailTask`. The cold worker reached the same two model inputs and returned 422 without next state because email collection suspended. **No appointment was booked.** The optional Playground UI catches a participant RPC error in text mode. Calendar times follow the wall clock, so crossing a date or time boundary can affect relative labels during a run.

The codec accepts only an unbooked local `FakeCalendar`. The state includes the synthetic availability in plaintext. Do not set `CAL_API_KEY` or use real records. The [Docker check](../tests/core/frontdesk_image.py) used the generated 1.8.11 image and a deterministic model factory inside three independent network-disabled containers. It checked both searches and a selection from the earlier listing. Wrangler dry run also passed. To repeat with the extracted upstream archive, run from the project root.

```sh
livetxt package /path/to/examples/frontdesk/agent.py --userdata-codec tests/core/frontdesk_codec.py --out .livetxt/frontdesk
docker build -t livetxt-sdk:frontdesk .livetxt/frontdesk
python tests/core/frontdesk_image.py livetxt-sdk:frontdesk
```

### Separate configured lookup

The unmodified healthcare example still receives 422 at preflight by default. On both SDKs a separate library-only test supplied a [45-line codec](../tests/core/healthcare_codec.py) for the public synthetic database and enabled [deferred transfer refusal](limits.md#dormant-transfer-tools). The worker called `retrieve_available_doctors` twice, once per cold process. The test compared both calls with a continuous SDK session, including model input containing the doctor records. Random balances must remain constant within each conversation. Their initial values differ across independent runs and are excluded from the cross-run comparison. A third input selecting the transfer tool returned 422. No credentials or live SIP calls were used. A separate 1.8.11 run with dummy trunk and supervisor settings reached the constructor guard and returned 422 even though the tool caught the exception.

This covers only the unauthenticated directory lookup. It earns no additional baseline credit. Authenticated profiles, payments and appointments involve suspended tasks or dynamic tools. Never use this synthetic fixture codec with real patient data.

### Comparison method

The harness verifies archive SHA-256 before extraction and rechecks all 83 Python files afterward. A fresh interpreter handles each candidate turn. An independent host runs one continuous SDK session per comparison. We compare ordered messages, tool calls and parsed arguments, outputs and error flags, handoffs, active class, agent ID, ordered agent tool IDs and instructions, projected userdata, active chat and cumulative session history. Both histories include SDK configuration updates, tool changes and handoff agent IDs. Generated item IDs, timestamps and metrics are excluded. We also check same-ID responses with returned state, changed retries and cross-user state rejection. Two concurrent basic-agent conversations have separate continuous references. HTTP tests separately exercise simultaneous same-ID submissions, a restarted ASGI server, a cross-class handoff and tool errors.

Every candidate now calls public `run_turn` with the upstream entrypoint path. The test host supplies an offline model factory in a temporary directory, installs test inference providers and records model inputs outside the signed response. The production library performs preflight, launches its ordinary worker subprocess, restores the conversation, validates the outcome and signs state. The gate validates each new request and successful result against the v1 schema. It checks that a retry with the returned state gives the same result, even after replacing the factory with one that would raise immediately if loaded. Changing input or swapping conversations must give 409. At `a640bc8` the gate also resubmitted every earlier ID with the final signed state on each matching script. It compared the exact original events and messages, including tool call IDs, and required the latest state back unchanged. Each changed input with an earlier ID received 409. The check covers retries after receiving state. A lost response still requires caller-side deduplication.

The ten matching scripts produced 34 model observations per SDK, excluding separate concurrency and handoff checks. At each call the harness captures the normalized input history, tool choice, tool names and ordered JSON schemas before later mutations can affect them. It uses LiveKit’s public `build_legacy_openai_schema` for ordinary function descriptions and parameters, and the declared raw schema for raw tools. This is a model-boundary check. Provider-specific request transformations remain untested here. Custom nodes can bypass the scripted model entirely, as the LlamaIndex chat engine does.

For `voice_agents/otel_trace.py`, the initial Kelly agent uses the SDK's LLM fallback adapter. Both models share one deterministic script. The continuous host constructs the real SDK speech fallback adapters with dummy credentials and detaches speech before startup. LiveTxt warns when disabling speech configuration. Both sides execute the weather tool for Paris and a second question about the temperature. The comparison checks the exact successful tool output and that Kelly stays active. A separate third request attempts a transfer to Alloy and must fail with 422 before initializing a realtime provider. This covers the text conversation only. It does not test provider failover, delivery of telemetry, or a successful voice transfer.

The continuous SDK reference for data capture now runs four turns. It starts a `GetNameTask`, records a name, confirms it, checks the pending parent tool returned that name, and accepts another message in the original agent. The confirmation tool is absent at the first prompt and available when the user confirms. The parent tool call and output first appear in cumulative history on turn three. The two-turn survey reference completes `IntroTask` and advances the task group to `GetEmailTask`. The gate checks tool outputs for errors and compares LiveTxt's model inputs up to the first suspension. Data capture stops during the first tool call and survey stops during startup before user input. Both return 422 and neither counts as a match. See [what a resumable task needs](upstream.md#what-a-resumable-task-needs).

The front-desk worker builds a randomized calendar and an object tied to its job context. The calendar has no serialization contract. Recreating it for each turn could change offered appointments, so the first attempted snapshot fails explicitly.

For the hotel workflow the gate checks the full cancellation policy text against the supplied Markdown. The continuous reference and each cold worker independently hash the database's public serialized bytes. The hashes must match across engines and both turns. This proves a read-only policy lookup with a stable seeded database. It does not cover durable database mutations.

A pass is scoped to this scripted path. It does not cover every branch, the exact prompt on the inference wire, live speech or provider quality. Blocked candidates can fail before the reference is invoked. Seven matches use the offline model factory without retrieval stubs. Three additional matches use LlamaIndex MockEmbedding, MockLLM and a test tokenizer. The chat engine bypasses the scripted model entirely. The query engine makes three scripted calls and retrieval makes two. Retrieval also substitutes a scripted OpenAI plugin model and supplies a dummy key for an unused TTS constructor. MCP runs the example's local SSE server with MCP 1.x alongside the SDK's MCP 2.x client. Both full runs returned eight expected 422 refusals and zero unexpected failures. Each exited 1 because refusals leave the release gate open. Both warm-transfer scripts originally returned failed tool outputs. Direct transfer constructors now fail preflight, including the optional transfer in healthcare. Before that preflight check, healthcare also failed to serialize its FakeDatabase.

## Reproduce

Use a separate Python 3.12 virtual environment for each VERSION. Supply the pinned archive and both example files from the README. Keep external network access disabled during testing. The unmodified MCP server binds a local test port.

```sh
VERSION=1.8.11  # repeat with 1.9.2
python -m pip install -e '.[corpus]' "livekit-agents[mcp]==$VERSION" "livekit-plugins-openai==$VERSION" 'mcp==2.3.0' uvicorn packaging httpx pytest jsonschema
python -m pip install --target .livetxt/mcp-server 'mcp==1.30.0' uvicorn
export MCP_SERVER_LIB="$PWD/.livetxt/mcp-server"
export LIVETXT_STATE_EXAMPLE="$PWD/state_tracking.py"
export LIVETXT_TRANSFER_EXAMPLE="$PWD/agent_transfer.py"
python -m pytest -q tests/core
python tests/core/gate.py agents-1.8.11.tar.gz --inventory
python tests/core/gate.py agents-1.8.11.tar.gz > "gate-$VERSION.log"
```

Keep the stdout log from each environment, including the final `GATE_REPORT` record. Check the exit status before combining results. To reproduce the [JSON matrix](sdk-matrix.json), run the following in the same checkout with both logs present.

```sh
python tests/core/matrix.py gate-1.8.11.log gate-1.9.2.log > matrix.json
diff -u docs/sdk-matrix.json matrix.json
```

The matrix includes only the main scripted turns for each example. Additional concurrent users, retries and negative probes do not increase those counts. Handoffs exclude the initial agent selection. The generator rejects partial runs, unexpected failures, mismatched archives, a different harness revision and duplicate versions.

The inventory command verifies the archive SHA-256 and parses all 83 example files before running any worker. It lists every `run_app` entrypoint and checks that each appears exactly once in the two lists. The 11 exclusions cover two live avatars, browser playback, two multi-user audio services, audio echo, RTC statistics and four telephony workflows. Inventory mode does not run a conversation.

A comparison exits 0 when all selected examples match, 1 when only known refusals remain, and 2 for unexpected failures or divergences. Each known refusal requires HTTP-equivalent status 422 and a specific reason. Only the first unconfigured request can qualify. An error during a retry or a later turn, a 500 or a timeout fails the comparison. A successful text response from any of the four required media refusals also fails the comparison. Append path substrings to select a subset. Each supplemental example is hash-checked and counted separately from the SDK archive. Select only the two supplemental workers by appending `state_tracking agent_transfer`.

## Distribution and fresh install

The `e1172eb` wheel contained ten Python files totaling 79,206 uncompressed bytes. Installing it without dependencies over the clean environment below passed `pip check` and both deterministic demos.

At `d79fd6c`, a fresh local clone with an empty home and the pip cache disabled installed SDK 1.9.2 on Python 3.12. `pip check` and both offline demos passed using the hash-checked upstream files from a local checkout. This checks the unpublished revision without relying on the public repository containing it. The wheel included ten Python files totaling 77,848 uncompressed bytes.

At `c4f6e6d`, the wheel contained 10 Python files totaling 73,321 uncompressed bytes. The previous build from `d0405da` included 45 application files totaling 652,110 bytes. The wheel and source archive now ship only the SDK modules under `livetxt`. The source archive includes the demo launcher, local worker, caller example, schema and SDK documentation. The release workflow runs the distribution check before uploading. The check rejected the old wheel and accepted the new one.

To reproduce locally from a clean checkout with Python 3.12, run

```sh
python -m pip install build
python -m build
python tests/core/distribution.py
```

A local clone of `c4f6e6d` used a fresh virtual environment and empty home with the pip cache disabled. The standard install selected SDK 1.9.2. Neither the legacy CLI module nor the replay runtime was importable. Both pinned demos passed, as did the voice extra installation, Silero prewarm, console import, four cold HTTP turns against the continuous inference client, and `pip check` before and after installing the voice extra. The two worker files came from a local upstream checkout and retained their original hashes. This check did not fetch the public repository or exercise a microphone.

A separate editable repository checkout ran `livetxt legacy --help` and `livetxt legacy build worker.py --target python`. The CLI, packaging and private SDK access checks passed on both SDK versions. The optional legacy modules remain in the repository.

## Fresh-install and request checks

At `e1172eb`, all 110 tests passed on each SDK with both pinned supplemental files. Both upstream comparisons reproduced the JSON matrix exactly. The generated image passed the cold restart checks and Wrangler completed a dry run.

Two tests change an environment setting after the first request while preserving the tool ID. One changes a function description and the other changes a raw argument schema. Both changes passed unnoticed before `e1172eb`. Both now produce 422 before a file-writing tool runs. Restoring the original configuration lets the request succeed. This check covers the SDK definition, not the implementation behind it.

Four tests cover a tool called by `generate_reply()` after the entrypoint has awaited `session.start()`. Both awaited and background replies previously risked a timeout when the tool paused for another input. Each now returns 422 with a single file write before suspension. In both variants, a task that completes immediately produces the startup reply and the user reply in order. These tests measure effects in one attempt. A caller retry without the returned state still needs backend deduplication.

The [Pydantic checks](../tests/core/test_models.py) reproduce a callback that retained an old list while the resumed tool updated a different record. With Pydantic 2.14.4 on both SDKs, the callback recorded all three increments. An explicit assignment of the default value stayed distinguishable from an unset field. A second worker handed off to a specialist whose constructor received a list from the user's model. The specialist and tool context shared that list after a cold restart. These are separate regression tests outside the upstream count.

At `a640bc8`, all 90 tests passed on each SDK with both supplemental files supplied. A delayed duplicate test records each entrypoint start. Three distinct turns started it three times. Resubmitting the first two IDs with the third signed state returned the original outputs on both an empty host and one with a warm response cache. Changed metadata and removal of the signed index each returned 409. None of the retries started the worker.

At `6388153`, 17 focused checks passed on each SDK covering retries, the schema, CLI concurrency, tool request IDs, packaging and loopback provider streams. The ASGI test combines 1,200,000 characters of metadata with 900,000 characters of persistent userdata. A new host receives each request. Before the fix even the identical retry returned 413. The test now requires the exact signed response on retry, 409 for changed input, a counter of two on the next turn, and 413 for oversized payloads. The v1 schema and signature encoding are unchanged.

At `301aea9`, a cold-turn regression checks that the same SDK tool sees `z,10,2,a` on both turns after a caller sorts the keys. It exercises both default dataclass state and a custom codec, then checks that tampering with the positions returns 409. A separate Node round trip checks nested agent data and numeric keys. On SDK 1.8.11, a signed counter created at `32a8426` resumed at `301aea9` and advanced from 3 to 6 to 9 across processes.

At `37b29af`, all 83 tests under `tests/core` passed on each SDK with both supplemental files supplied and no skips. Seven tests catch attempted background audio, audio passed to speech or device attachment inside the worker. The host returns 422 and a marker verifies the worker never entered the greeting. An eighth test explicitly passes `agents.NOT_GIVEN` for audio and verifies the text greeting and response.

The collection test shows that an agent-owned list inside a public dictionary fails on mutation, while sharing that list with session userdata preserves two consecutive updates. Tests also cover detached aliases and changed dictionary order.

A fresh local Git clone of `4669d93` used an empty home directory, Python 3.12 virtual environment and public PyPI with the pip cache disabled. The README install selected 1.9.2. Both the three-turn NPC and four-turn transfer demos passed. Installing the voice extra, running Silero prewarm and console import, and comparing the four HTTP turns against the continuous inference client also passed. Both installations passed `pip check`. The two worker files came from the local upstream checkout and retained their pinned hashes. The public clone and raw GitHub download steps were not exercised.

A local clone of `4bc6bb8` installed with `python -m pip install .` into a new Python 3.12 virtual environment with a clean environment and home directory. It selected SDK 1.9.2. The unchanged, pre-downloaded file with the README pin was supplied locally. The demo ran through the public `run_turn` function with an explicit local model factory. All three deterministic turns completed, including the tool call, same-class handoff and rapport check. The README SQLite caller ran twice in separate interpreters and returned the same messages and signature. This does not verify a public clone or example download. The public repository has not been updated by this local work.

A focused nested task completes in one request and runs again in a fresh worker with its prior count preserved. A separate ASGI check emits SDK error events during generation. A recoverable event permits a reply. An unrecoverable event returns a generic 500 without state. The worker can continue using the previous signed state.

All 58 focused checks at `bdebc71` passed on each SDK. A handler now sees the same nested dataclass record as a tool after a cold restart. The tests verify shared references, reconstruction from a known initializer, and refusal when an untyped dictionary would lose the runtime class of a stored record. The custom codec checks cover state binding, malformed output, inexact round trips and rejection of client-specified code. They include the new package dependency and two aliased SDK constructors, including a worker that catches the exception and tries to continue. The runtime must still refuse with 422. A four-turn test hands off to a different class with its own context. The specialist reads the original tool result twice across restarts, with exactly two handoff and two configuration records in session history and no old events returned. The tests cover an entrypoint event handler that retains the same nested list as a tool, typed dataclass collections, explicitly cleared userdata and private SDK access confinement. A second test captures the session history list before start and checks that an application listener observes only one initial handoff over two requests. The optional provider-path test starts a loopback Responses API server, sends six SDK model requests over HTTP, and validates model selection, available tools, function outputs, follow-up speech and handoff. This is a protocol test with synthetic answers.

### Dynamic instruction history

A custom SDK node returned the creation time of its stored dynamic system message. In a continuous session the time stayed constant across both requests. Before `7aa3d40`, a fresh process on turn two returned a new timestamp. Both SDKs now preserve the original timestamp. The test compares across turns within each run, since separate conversations have different start times. The [integration notes](upstream.md) describe the private fallback.

Both versions passed the dynamic instruction, handoff history, startup listener and private access checks at `7aa3d40`. The ASGI test at `fea79b3` also passed on each version with an empty request event omitting the body. It returned HTTP 400 with a JSON error. The rebuilt Docker image passed the Worker fault-injection check.

### Repeated initialization after session start

A local counter worker assigned 10 after `session.start()` and incremented the counter once per input. Before the correction, the continuous SDK returned 11, 12, 13 and the cold worker returned 11, 11, 11. With the correction, both paths returned 11, 12, 13 on both SDKs. The focused test also checks an event handler that captures the userdata object. Separate requests exercise startup changes to the userdata object, an unexpected counter assignment, a second run, changed history, changed instructions and a different active agent. Each conflict must return 422 before an instrumented tool runs. The worker also rejects an equal-JSON replacement of a nested list because it would detach an existing callback. These are local regression checks outside the upstream denominator.

### Handoff regression checks

Two focused workers reproduced a reset to a constructor default after the first handoff. The same-class case also restored a removed transfer tool on the next request. The tests now check that a specialist resumes with the original store and that a same-class successor retains only the selected tool through another restart. Three negative cases exercise a conflicting same-name constructor argument, a changed public counter and a replacement tool with the same ID. A fourth test checks mutation across a nested task. A changed environment setting must also fail before a tool runs, with no extra plaintext field in the response. These checks are separate from the unmodified upstream examples.

### Concurrency and retry verification

At `533e2f4` all five checks in the following command passed on both versions. Two of these checks were added after the 46-test run.

```sh
python -m pytest -q tests/core/test_retries.py tests/core/test_core.py::test_cli_cold_restart_concurrency_handoff
```

The library check shares a cache across signing keys and mutates returned data to detect accidental aliasing. The scheduler check uses two colliding keys from the former striped locking scheme and verifies that an overlapping duplicate shares its failure. The ASGI check covers invalid configuration, duplicate credentials, non-finite JSON and a missing worker. The CLI test covers concurrent users, handoff, restart and conflict handling.

The [caller example](../examples/durable_caller.py) test runs separate Python callers with simultaneous duplicate deliveries and a second principal. It terminates a caller after SQLite commit and before response delivery, retries in a new process, verifies a previous result after a newer turn and checks the actual tool invocation log. This does not test a crash between the tool write and SQLite commit. That window requires backend deduplication.

### Same-file voice and text demo

At `ecc20ad`, a clean local clone used the pinned upstream file from the local examples checkout. In a new Python 3.12 virtual environment with a clean home, a pip package cache and no provider credentials, `python -m pip install .` selected 1.9.2. The offline three-turn text demo passed. Installing `.[voice]` selected the matching Silero 1.9.2 plugin. `pip check`, `--voice-check` and the repeated text demo passed. The worker SHA-256 remained `a5ef7a2ed1d6015412cef628e18beff21b291208f0241a60859493f34f863602`.

| Offline check using the same pinned file | 1.8.11 | 1.9.2 |
| --- | --- | --- |
| Original worker prewarm produced a Silero VAD | Pass | Pass |
| Original LiveKit console CLI loaded | Pass | Pass |
| Three text turns with voice plugin installed | Pass | Pass |
| Live microphone, playback and hosted speech | Unverified | Unverified |

The two-version checks ran in separate network-disabled, read-only containers with the corresponding SDK and plugin installed. The voice check uses a real SDK `JobProcess` and runs `console --help`. Both SDKs mark this CLI command deprecated in favor of `lk agent console`. Three launcher tests and the loopback provider test passed on each SDK. The launcher test verifies the exact executable and arguments without starting a paid session. The host had no microphone.

### Offline audio comparison

At `37b29af`, the [audio harness](../tests/core/voice_loop.py) ran the two hash-pinned workers with Python 3.12, FFmpeg 6.1.1 and matching versions of the LiveKit SDK and Silero plugin. Each row includes one opening greeting.

| Unmodified worker | User turns | 1.8.11 matched replies | 1.9.2 matched replies | Captured PCM bytes per SDK |
| --- | ---: | ---: | ---: | ---: |
| `state_tracking.py` | 3 | 4/4 | 4/4 | 157,440 |
| `agent_transfer.py` | 4 | 5/5 | 5/5 | 329,280 |

The harness runs the public text API in disposable processes. Separately it invokes the original worker’s prewarm and entrypoint with a local job context and a continuous voice session. It attaches in-memory SDK input and output devices and injects offline inference providers. FFmpeg Flite synthesizes the prompts as mono 16 kHz PCM. Silero segments the speech. A fixed-vocabulary recognizer identifies the prompt by matching 100 ms of its waveform. The scripted model supplies the same decisions in each mode.

After each user turn the test compares the active class, cumulative ordered messages, tool calls and arguments, results and error flags, and handoff IDs. It also checks the NPC’s rapport. Every output segment must contain the generated speech bytes unchanged, allowing a single optional 10 ms silent marker from the SDK. Neither worker file changed. Run the [README commands](../README.md#compare-voice-and-text-offline) to repeat the comparison.

These checks exercise the SDK audio pipeline without a room. They exclude real microphone capture, speaker timing, interruption handling, general speech recognition, RTC transport and hosted speech providers. They add no cases to the archive score.

### Separate hosted demo

On 13 December 2026 the pinned upstream `state_tracking.py` completed the three-turn `--provider --model gpt-6-luna` demo through the OpenAI Responses API with LiveKit Agents and the OpenAI plugin at 1.8.11. The run used the public library, a new interpreter per turn and a synthetic conversation. It observed `adjust_rapport`, `return_to_main` and a same-class handoff. Rapport remained 12 through the final turn. SHA-256 matched before and after. This single live run is separate from the scripted matrix and the offline benchmark. It does not establish output repeatability, microphone input or voice parity.

## Mixed-worker image

At `4052323` the generated Dockerfile installed the pinned OpenAI plugin even though the upstream folder had no requirements file. The packaged source SHA-256 matched the upstream file. The network-disabled, read-only image ran the public library with a scripted model, two fresh text workers and a separate failed transfer. The test supplies its offline model through stdin. Running `livetxt deploy` on the same file named Alloy in a realtime warning and completed the Wrangler dry run without uploading. It does not exercise a hosted telemetry collector or a remote Cloudflare environment.

From the repository root with the pinned examples archive extracted, run the following with the correct path to the unmodified example.

```sh
livetxt package /path/to/examples/voice_agents/otel_trace.py --out .livetxt/otel
docker build -t livetxt-sdk:otel .livetxt/otel
python tests/core/mixed_image.py livetxt-sdk:otel
```

## Local Worker and SDK container

The generated Worker and SDK image from `37b29af` ran locally with Wrangler 4.173.1's workerd and Miniflare. Build the root `worker.py` image with the README commands and install the locked Node dependencies with `npm ci`. Both checks use temporary credentials.

```sh
node tests/core/edge.cjs .livetxt/sdk livetxt-sdk:local
node tests/core/edge.cjs .livetxt/sdk livetxt-sdk:local --native
```

The first check substitutes the platform container handle and sends HTTP to the SDK inside a network-disabled Docker container. It forces a failed health probe and drops a completed POST response. The Worker returns 503 without sending the POST twice. Retrying with the same ID recovers the original result from that server's short-lived cache.

Both modes passed the large-body regression at `37b29af`. The first request carried 1,999,000 characters of metadata. After a container restart the request including signed state exceeded 2,000,000 bytes. The retry returned the same result, changed input returned 409 and a new ID advanced the count from five to ten. Oversized input alone returned 413. The native run used three disposable proxy namespaces with the workaround below. The host setting remained unchanged.

The second check uses Miniflare's native Docker connection through `/var/run/docker.sock` and the generated Durable Object binding. It requires the local SDK image and the pinned public proxy image in Docker.

```sh
docker pull cloudflare/proxy-everything:3cb1195@sha256:0ef6716c52430096900b150d84a3302057d6cd2319dae7987128c85d0733e3c8
```

The ARM64 test host inherited `net.ipv4.conf.all.src_valid_mark=1` in the proxy network namespace. Native startup timed out until we set it to 0 inside each disposable proxy namespace. The test does not change host settings or apply this workaround automatically.

Both checks passed invalid configuration, bearer authentication, route, method, malformed request and size checks. The counter tool returned five. After a cold restart the JavaScript client resubmitted the signed state, recovered the same response and received 409 on input or conversation mismatch. A second restart preserved the specialist handoff. Wrangler also completed a dry run. These checks exclude hosted scheduling, remote image builds and public network traffic.

## Cold container restart

Run `python tests/core/restart.py livetxt-sdk:local` after building the root `worker.py` example as shown in the README. The script starts the image with its default command and a read-only filesystem, uses loopback inside each container, and removes each instance before the next request. No host port is published.

At `e1172eb`, eight fresh containers passed. The final two requests sent the first ID after the conversation had advanced to a specialist. The identical request recovered the original greeting, tool events and result with the third turn's state intact. The changed request received 409. At `92e9f59`, the local Worker check with a fault-injecting container handle also passed the delayed duplicate checks for both an ordinary request and one with 1,999,000 characters of metadata. Wrangler completed its dry run. The earlier native proxy evidence above predates this change.

At `4669d93`, all six fresh containers passed. At `4bc6bb8`, a second image packaged the local counter example with a custom codec. Two independent containers returned counts 1 and 2. The default worker also passed Wrangler 4.173.1 dry run without an upload. The first turn counted five items. The second returned the exact original result given the resulting state and request ID. A changed input and a swapped conversation each returned 409 without state. The fifth turn handed off to a specialist, and the sixth retained the caller and count. The generated API and HTTP files matched the checkout byte for byte.

## Container measurement

Measured at local revision `e1172eb` on Linux ARM64 with two CPUs, Python 3.12, SDK 1.8.11, network disabled, read-only filesystem and the generated Dockerfile. The offline worker called its counter tool once per request. The benchmark checks every response and the cumulative counter. It uses a warm ASGI server and a fresh Python SDK process per turn. No provider latency or Cloudflare scheduling is included.

| Metric | Result |
| --- | ---: |
| Docker launch to healthy, local image | 1,031 ms |
| Server process launch to healthy | 563 ms |
| First turn after health | 2,107 ms |
| Warm p50, turns 2–20 | 2,090 ms |
| Warm p95, turns 2–20 | 2,119 ms |
| Peak sampled aggregate RSS | 156,240 KiB |

RSS sums the server and its children every 10 ms, excluding the benchmark driver. Shared pages may count twice. Percentiles use nearest rank, so p95 of 19 samples is the maximum. Signed state sizes in compact JSON bytes, in turn order, were

```text
3374 4386 5531 6675 7818 8961 10105 11246 12390 13540
14686 15832 16976 18122 19268 20413 21557 22698 23843 24990
```

Before the request ID index, the same script at `37b29af` used 20,362 bytes at turn 20. The latest run used 4,628 additional bytes, about 231 bytes per turn for this worker. The number and length of SDK item IDs affect that cost.

Run `python tests/core/bench.py livetxt-sdk:local` after the README Docker build. Measurements are a single local run.

## Size

Physical lines including comments and blank lines, measured with `wc -l src/livetxt/core/*.py src/livetxt/{cli,__init__}.py`. The 2.0 POC before the optional startup experiment contains 3,111 lines including compatibility, static checks, migration, streaming, terminal client and embedded edge JavaScript. Tests, examples and legacy implementations are excluded.

## LiveTxt 2.0 POC check

The local Docker release checkpoint at `b537150` passed 117 core tests on each SDK and reproduced the checked-in matrix byte for byte. The follow-up prototype passed 119 tests per SDK, including process identity, concurrent conversations, a deliberate process crash and a replacement worker. Both versions passed the local Docker restart demo with and without preloading. The [pitch guide](livekit-pitch.md) reports independent migration and benchmark results. The complete core now has 3,241 physical lines including the opt-in reserve.
