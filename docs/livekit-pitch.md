# LiveTxt · LiveKit engineering demo

[View the PDF](livekit-deck.pdf), [download PowerPoint with notes](livekit-deck.pptx) or open the [interactive deck](livekit-deck.html) locally. Use the arrow keys to advance, **Notes** for presenter cues and **PDF** to print all slides. Keep the terminal ready for slide 4.

**Opening question** — “You shipped a LiveKit voice agent last week. Today someone asks for it in web chat. How much of that agent should you have to write again?”

## Prepare before the meeting

From the source checkout use Python 3.12, Docker and FFmpeg with the Flite filter. Run the shared-rule comparison before the meeting. Keep the output open beside the worker. The Docker demo is optional. No provider account is needed.

```sh
python3.12 -m venv .pitch
. .pitch/bin/activate
python -m pip install '.[voice]' 'livekit-agents==1.9.2' 'livekit-plugins-silero==1.9.2'
livetxt check worker.py
python tests/core/pitch_rule.py
```

The comparison runs the original shop and a temporary copy with a two-item limit. Each version gets the same four inputs over synthesized local audio and cold text turns. Expect a tool error on each channel after the change. The test checks the resulting counts and the specialist replies. The audio harness uses a local participant fixture, fixed vocabulary and Silero. No live call is placed.

For an optional interactive follow-up, start Docker in the same shell.

```sh
livetxt deploy worker.py --sdk 1.9.2 --out .livetxt/pitch
export LIVETXT_KEY="$(openssl rand -hex 32)" LIVETXT_TOKEN="$(openssl rand -hex 32)"
docker run -d --name livetxt-demo --read-only --tmpfs /tmp --cap-drop ALL \
  -p 127.0.0.1:8080:8080 -e LIVETXT_KEY -e LIVETXT_TOKEN livetxt:local
curl --retry 10 --retry-all-errors --retry-delay 1 -fsS http://127.0.0.1:8080/health
```

Use a new output directory on each build. Docker builds locally with SDK 1.9.2 and tag `livetxt:local` by default. Use `--sdk 1.8.11` for the baseline. The secondary target is always a dry run, using `npm ci` then `livetxt deploy worker.py --target cloudflare --dry-run --sdk 1.9.2`.

## Three minutes

**0:00–0:30 · Slides 1–2.** Ask the opening question. Follow the two paths to one worker file. LiveKit supports text in a room. This customer already has a chat backend that receives a webhook long after the last session ended.

**0:30–1:00 · Slide 3.** Show [worker.py](../worker.py). Point out `Assistant.add` and `transfer`. Ask the room to look for a second implementation of either tool. The worker imports LiveKit and has no LiveTxt dependency.

**1:00–1:55 · Slide 4.** Show the comparison output. Find the two `Result 3` replies. Scroll to the two-line limit check, then the two `Limit is 2` outcomes. Both channels still reach Specialist. Explain that each deployment needs the updated file. The guard lives in one place.

**1:55–2:35 · Slides 5–6.** Trace one request through the SDK. On slide 6, point to `input` on the left, then `messages`, the handoff event and `state` on the right. The response is shortened for display. Send the complete state back with `m2` and `balance`. Specialist answers without the chat backend choosing an agent.

**2:35–3:00 · Slide 7.** Ask which tool the team would try first. Keep the [comparison](sdk-gate.md), [migration](#diagnose-and-migrate) and [SDK integration notes](upstream.md) for questions.

**Optional Docker follow-up.** Run `livetxt chat --demo --restart livetxt-demo` against the original worker. The retry uses the returned state. If the response is lost, a cold server with older state can execute a tool again. Show [backend deduplication](../examples/action_backend.py) if asked.

Clean up with `docker rm -f livetxt-demo`. No remote deployment is required.

## Live text LLM in Docker

Use the unmodified [pinned state_tracking.py](../README.md#three-turns-with-an-upstream-agent). The server loads a trusted [provider factory](../examples/text_model.py) in each disposable interpreter. It selects the LiveKit OpenAI text plugin for this worker’s inference LLM. The worker supplies all tools and handoffs. This path uses Chat Completions only. Realtime and duplex models remain unsupported.

With the pitch environment active, put the upstream file in a clean directory and set OPENAI_API_KEY and OPENAI_MODEL through your shell or secret manager. OPENAI_BASE_URL is optional for compatible text servers. Use a model with function calling. Keep the state key and bearer from the setup above.

```sh
src=$(mktemp -d)
cp state_tracking.py "$src/"
echo 'livekit-plugins-openai==1.9.2' > "$src/requirements.txt"
livetxt deploy "$src/state_tracking.py" --tag livetxt:luna --out "$src/image"
docker run -d --name luna --read-only --tmpfs /tmp --cap-drop ALL \
  -p 127.0.0.1:8081:8080 -e LIVETXT_KEY -e LIVETXT_TOKEN \
  -e OPENAI_API_KEY -e OPENAI_MODEL -e OPENAI_BASE_URL \
  -v "$PWD/examples/text_model.py:/opt/provider.py:ro" \
  -e LIVETXT_MODEL_FACTORY=/opt/provider.py livetxt:luna
python tests/core/live_docker.py luna
livetxt chat --port 8081
docker rm -f luna
```

The probe asks for a rapport increase of 12, asks to start over, restarts the app container, then asks for a legend. It checks successful tool outputs, an SDK handoff on turn two and exact retries using the latest signed state. Free-form models can choose different actions. Rehearse with a warmed provider and use the offline shop demo above for predictable timing or unavailable Wi-Fi.

**Measured locally on SDK 1.9.2.** llama.cpp served Qwen3-1.7B on loopback in a network-disabled Docker namespace shared with the app. No hosted API or scripted responses were used. The initial cold provider request exceeded the SDK timeout. After increasing the provider timeout and warming the model, the three-turn run called `adjust_rapport(delta=12)` and `return_to_main()`. A fresh instance of the same NPC class took over. Rapport stayed at 12 after restart. All three signed retries matched. This verifies the workflow, with no guarantee of meeting a live latency target.

## Hosted OpenAI test

[Slides](livekit-deck.html) · [Per-turn measurements and exact guidance](openai-e2e.json)

On 14 December 2026 we tested commit `2c65cb6` in Docker with SDK 1.9.2 and OpenAI Responses (`gpt-6-luna`). Both upstream files matched the SHA-256 pins in `demo.py`. We used its provider factory with `store=False` and the original workers’ tools. All four conversations ran locally except for the OpenAI calls. No room, microphone or SIP connection was involved.

The transfer worker followed both requested switches. The NPC’s original final score assertion failed twice across the original and modified final prompts. The score changed on a successful tool call in each case. Adding text guidance kept the score at 12 but produced three same-class handoffs on one turn. Use the transfer worker for the live walkthrough. Show the NPC as a case for backend validation.

To reproduce the setup, follow the Docker instructions above with either pinned worker and its matching filename. Mount a container-readable copy of `demo.py` as the factory in place of `examples/text_model.py`. Set `DEMO_PROVIDER=gpt-6-luna` and provide the OpenAI key through your secret manager. Use the prompts in `demo.py` and the variations in the measurements file. Time each authenticated JSON POST until the response body arrives, then resend the same request with the newly returned state and compare the complete JSON. Before retrying the second turn, remove and recreate the container with the same keys. Measurements exclude container provisioning. The 13 identical retries cover returned state only. The results do not measure lost-response recovery with stale state.

## Compatibility

| Evidence | SDK 1.8.11 | SDK 1.9.2 |
| --- | --- | --- |
| Unmodified upstream examples vs continuous SDK | 10/18 | 10/18 |
| Additional unmodified handoff scenarios | 2/2 | 2/2 |
| Migrated data_capture_sim name confirmation | 4 cold turns | 4 cold turns |
| Migrated frontdesk simulated booking with email confirmation | 5 cold turns | 5 cold turns |

The release candidate passed 125 core tests per SDK. The complete upstream runner exits 1 while any worker is refused. The [matrix validator](../tests/core/matrix.py) verified the expected outcomes and reproduced the checked-in matrix on both versions.

The upstream suite uses deterministic model fixtures. Three matches also use retrieval doubles. Eight refusals remain in the denominator. The two migrations compare selected flows against their original voice loops and stay outside that score. The migrated voice and cold text loops have identical ordered tools and active agents. Original voice uses nested tasks, so its tool completion order differs. Scheduling uses the upstream fake calendar. Other capture paths have separate text checks below. The card simulation accepts only synthetic references and does not reproduce card credential collection.

## Diagnose and migrate

`livetxt check path/to/agent.py` reports file, line, code and guidance. Add `--json` for CI. Exit 0 means no recognized blockers, 1 means review the diagnostics, 2 means invalid configuration. Use the same SDK and policy on every run. LT101 flags possible suspended tasks, LT102 opaque state, LT103 private mutable agent containers, LT201 live-room operations, LT202 voice models, LT203 unknown policy IDs and LT001 syntax errors. The scan follows local Python imports without loading the worker. It is conservative about dormant paths and cannot resolve arbitrary dynamic Python. Always pair it with cold-turn tests.

For a decorated voice tool, put `{"omit":["transfer_to_human"],"guidance":"Offer a callback. Never promise a live transfer."}` in policy.json and pass `--text-policy policy.json` to check, dev and deploy. Omission removes the tool from model selection. To emit an explicit follow-up request, add `"escalate":{"transfer_to_human":"support"}` and have the caller consume the committed escalation event. Guidance alone cannot guarantee what a model will say. See [limits](limits.md).

`livetxt fix path/to/agent.py` prints a migration prompt only when there are diagnostics. Use an installed coding CLI with `--agent codex` or `--agent claude` only when authorized to share the staged Python source with that provider. Without test flags, LiveTxt rechecks the candidate and runs two fresh text processes with an offline inference fixture. This verifies startup and state recovery only. A custom provider or required backend may need a trusted `--text-test`. Supply both test flags below to require voice and text parity. This demo uses locally reviewed candidates and never contacts a coding service.

Using the extracted [pinned archive](sdk-gate.md) with EXAMPLES pointing to its examples directory, run in the prepared voice environment with FFmpeg available. Use a fresh work directory.

```sh
work=$(mktemp -d)
python tests/migration/prepare.py "$EXAMPLES" "$work/candidates"
for app in data_capture_sim frontdesk; do
  livetxt fix "$EXAMPLES/$app/agent.py" --agent prompt-only \
    --candidate "$work/candidates/$app" --out "$work/review/$app" \
    --voice-test tests/migration/voice.py --text-test tests/migration/text.py --json || exit 1
done
python tests/migration/details.py "$work/review/data_capture_sim/agent.py"
```

The extra text check exercises email, phone, address, date of birth and a synthetic payment reference over three cold turns each.

Each trusted test receives the absolute worker filename. Its last stdout line must be JSON with nonempty messages and outcome. Voice must report a positive audio_frames count and text at least two cold_turns. The runner compares the original and proposed voice messages, outcome and tool counts, then compares the migrated channels on messages, outcome and any supplied tool and active-agent sequences. The supplied tests also assert actual tool success, state after handoff and the calendar or confirmed name. A failed check leaves the original untouched. Review migration.diff and the staged sources before adopting them. The tool limits edits to diagnosed files and new Python helpers. It cannot determine semantic scope within a file. Run only trusted code in a disposable environment with no production credentials. The temporary directory is not a security sandbox.

## Optional startup experiment

For the meeting, use the default image above. To explore lower latency with pauses, add `-e LIVETXT_WARM_WORKERS=2` to docker run. The reserve pre-imports the SDK, waits before reporting ready, consumes a fresh process for every turn and replenishes in the background after a short idle period. Only a process that has signaled readiness can be checked out. When the reserve is empty, requests start a regular on-demand child immediately. The application is loaded after dispatch. Processes share no user session and no worker ever serves a second request. Importing the SDK created two OS threads on both test images, so this experiment avoids forking an initialized SDK. Zero is the default, one or two enables preloading. Restart the container after changing its environment.

Measured locally with Docker, Python 3.12 and the deterministic shop worker. Each row is one 20-turn run with a real increment tool. Times are milliseconds. Health includes Docker startup. Percentiles exclude the first turn and the optional three-second pause. With 19 observations the nearest-rank p95 is the maximum. RSS sums server and child processes and can double-count shared pages.

| SDK | Reserve | Pause | Health | First | p50 | p95 | Peak MiB |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 1.8.11 | 0 | 0 | 1,194 | 2,382 | 2,455 | 2,721 | 152.2 |
| 1.8.11 | 2 | 0 | 5,518 | 82 | 2,490 | 3,163 | 268.2 |
| 1.8.11 | 0 | 3 | 1,181 | 2,946 | 2,546 | 2,838 | 152.2 |
| 1.8.11 | 2 | 3 | 5,442 | 77 | 93 | 112 | 268.5 |
| 1.9.2 | 0 | 0 | 1,092 | 2,492 | 2,401 | 2,767 | 154.3 |
| 1.9.2 | 2 | 0 | 5,403 | 80 | 2,426 | 2,676 | 272.4 |
| 1.9.2 | 0 | 3 | 1,065 | 2,322 | 2,355 | 2,707 | 154.3 |
| 1.9.2 | 2 | 3 | 4,339 | 75 | 86 | 99 | 272.7 |

With three-second pauses the reserve cut p95 below 115 ms on both SDKs. For uninterrupted requests the first two turns used the initial reserve. Later turns ran on demand without waiting for replacement imports. The back-to-back p95 improved by 91 ms on 1.9.2 and was 442 ms slower on 1.8.11. A single maximum on a shared two-core host cannot establish a latency guarantee. Keep the reserve off by default given the higher startup cost and memory usage. [Raw results](worker-pool.json) include per-turn times and signed state sizes.

To reproduce on each SDK, build that version using the command above with a new output path, then run the following. The benchmark driver disables container networking.

```sh
for n in 0 2; do
  LIVETXT_WARM_WORKERS=$n BENCH_PAUSE=0 python tests/core/bench.py livetxt:local
  LIVETXT_WARM_WORKERS=$n BENCH_PAUSE=3 python tests/core/bench.py livetxt:local
done
```
