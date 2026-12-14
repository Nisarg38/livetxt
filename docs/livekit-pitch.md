# LiveTxt 2.0 · LiveKit engineering demo

A backend sends one message and its previous signed state. A disposable Python process runs the real SDK and returns the next state. The SDK executes the tools. The caller owns storage, request IDs and write deduplication. No room, replay or tool proxy on the text path.

## Prepare before the meeting

From the source checkout use Python 3.12, Docker and FFmpeg with the Flite filter. Use two terminals in the same checkout. Keep terminal A open for the client so it retains the bearer token. No provider account is needed.

```sh
python3.12 -m venv .pitch
. .pitch/bin/activate
python -m pip install '.[voice]' 'livekit-agents==1.9.2' 'livekit-plugins-silero==1.9.2'
livetxt check worker.py
livetxt deploy worker.py --sdk 1.9.2 --out .livetxt/pitch
export LIVETXT_KEY="$(openssl rand -hex 32)" LIVETXT_TOKEN="$(openssl rand -hex 32)"
docker run -d --name livetxt-pitch --read-only --tmpfs /tmp --cap-drop ALL \
  -p 127.0.0.1:8080:8080 -e LIVETXT_KEY -e LIVETXT_TOKEN livetxt:local
curl --retry 10 --retry-all-errors --retry-delay 1 -fsS http://127.0.0.1:8080/health
```

Use a new output directory on each build. Docker is local. The secondary target is always a dry run, using `npm ci` then `livetxt deploy worker.py --target cloudflare --dry-run --sdk 1.9.2`.

## Three minutes

**0:00–0:30 · Show worker.py.** Point to the typed counter, the add tool and the return of Specialist. Run `livetxt check worker.py --json` in A. Put the same command in CI to catch new incompatible paths.

**0:30–1:30 · Compare channels.** In B, run `.pitch/bin/python tests/core/pitch_voice.py`. In A, run `livetxt chat --demo --restart livetxt-pitch`. Both use the shop entrypoint and its deterministic model node. B runs a continuous SDK audio session with a local participant fixture, Silero, synthesized PCM and a fixed vocabulary. It prints captured audio lengths. It does not use a microphone, PSTN or hosted inference.

| Input | What to show |
| --- | --- |
| hello | Greeting and Ada's identity |
| add 3 | SDK tool call, output 3, signed state |
| account | Transfer tool returns the specialist |
| balance | Specialist still knows Ada |

**1:30–2:10 · Explain the restart.** After turn two the client restarts Docker, resends the same ID and returned state and asserts the complete response matches. The next turn resumes from the signed snapshot. A lost response with only older state can re-execute. A durable caller must serialize each conversation and deduplicate effects with `LIVETXT_REQUEST_ID`. Try `livetxt chat` for an interactive session and `add -1` for a tool error.

**2:10–3:00 · Show the boundary.** Show the [matrix](sdk-gate.md), then the migration below. A suspended Python coroutine cannot be reconstructed from JSON. We keep the voice workflow and give text an explicit next agent and typed data. Ask for [SDK resume, task continuation and channel hooks](upstream.md).

Clean up with `docker rm -f livetxt-pitch`. No remote deployment is required.

## Compatibility

| Evidence | SDK 1.8.11 | SDK 1.9.2 |
| --- | --- | --- |
| Unmodified upstream examples vs continuous SDK | 10/18 | 10/18 |
| Additional unmodified handoff scenarios | 2/2 | 2/2 |
| Migrated data_capture_sim name confirmation | 4 cold turns | 4 cold turns |
| Migrated frontdesk simulated booking with email confirmation | 5 cold turns | 5 cold turns |

The upstream suite uses deterministic model fixtures. Three matches also use retrieval doubles. Eight refusals remain in the denominator. The two migrations compare selected flows against their original voice loops and stay outside that score. They cover neither real shared scheduling nor the other data-capture tasks. Text and voice use different internal tool sequences as the handoffs replace nested awaits.

## Diagnose and migrate

`livetxt check path/to/agent.py` reports file, line, code and guidance. Add `--json` for CI. Exit 0 means no recognized blockers, 1 means review the diagnostics, 2 means invalid configuration. Use the same SDK and policy on every run. LT101 flags possible suspended tasks, LT102 opaque state, LT201 live-room operations, LT202 voice models, LT203 unknown policy IDs and LT001 syntax errors. The scan follows local Python imports without loading the worker. It is conservative about dormant paths and cannot resolve arbitrary dynamic Python. Always pair it with cold-turn tests.

For a decorated voice tool, put `{"omit":["transfer_to_human"],"guidance":"Offer a callback. Never promise a live transfer."}` in policy.json and pass `--text-policy policy.json` to check, dev and deploy. Omission removes the tool from model selection. Guidance alone cannot guarantee what a model will say. See [limits](limits.md).

`livetxt fix path/to/agent.py` prints a migration prompt only when there are diagnostics. Use an installed coding CLI with `--agent codex` or `--agent claude` only when authorized to share the staged Python source with that provider. Both modes need the trusted test flags below. This demo uses locally reviewed candidates and never contacts a coding service.

Using the extracted [pinned archive](sdk-gate.md) with EXAMPLES pointing to its examples directory, run in the prepared voice environment with FFmpeg available. Use a fresh work directory.

```sh
work=$(mktemp -d)
python tests/migration/prepare.py "$EXAMPLES" "$work/candidates"
for app in data_capture_sim frontdesk; do
  livetxt fix "$EXAMPLES/$app/agent.py" --agent prompt-only \
    --candidate "$work/candidates/$app" --out "$work/review/$app" \
    --voice-test tests/migration/voice.py --text-test tests/migration/text.py --json || exit 1
done
```

Each trusted test receives the absolute worker filename. Its last stdout line must be JSON with nonempty messages and outcome. Voice must report a positive audio_frames count and text at least two cold_turns. The runner compares the original and proposed voice messages, outcome and tool sequence, then compares text messages and outcome. The supplied tests also assert actual tool success, state after handoff and the calendar or confirmed name. A failed check leaves the original untouched. Review migration.diff and the staged sources before adopting them. The tool limits edits to diagnosed files and new Python helpers. It cannot determine semantic scope within a file. Run only trusted code in a disposable environment with no production credentials. The temporary directory is not a security sandbox.

## Optional startup experiment

For the meeting, use the default image above. To explore lower latency with pauses, add `-e LIVETXT_WARM_WORKERS=2` to docker run. The reserve pre-imports the SDK, waits before reporting ready, consumes a fresh process for every turn and starts a replacement. The application is loaded after dispatch. Processes share no user session and no worker ever serves a second request. Importing the SDK created two OS threads on both test images, so this experiment avoids forking an initialized SDK. Zero is the default, one or two enables preloading. Restart the container after changing its environment.

Measured locally with Docker, Python 3.12 and the deterministic shop worker. Each row is one 20-turn run with a real increment tool. Times are milliseconds. Health includes Docker startup. Percentiles exclude the first turn and the optional three-second pause. With 19 observations the nearest-rank p95 is the maximum. RSS sums server and child processes and can double-count shared pages.

| SDK | Reserve | Pause | Health | First | p50 | p95 | Peak MiB |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 1.8.11 | 0 | 0 | 1,017 | 2,185 | 2,313 | 2,374 | 152.6 |
| 1.8.11 | 2 | 0 | 5,620 | 85 | 1,171 | 4,605 | 269.7 |
| 1.9.2 | 0 | 0 | 1,262 | 2,482 | 2,379 | 2,540 | 155.5 |
| 1.9.2 | 2 | 0 | 5,955 | 79 | 599 | 4,622 | 275.2 |
| 1.9.2 | 0 | 3 s | 1,113 | 2,392 | 2,395 | 2,477 | 155.5 |
| 1.9.2 | 2 | 3 s | 6,106 | 80 | 91 | 226 | 275.9 |

Preloading moves import work into startup and idle time. Under sustained traffic users can wait for replacements. The higher memory, slower readiness and worse back-to-back p95 make this an opt-in prototype. These measurements exclude hosted model latency. [Raw samples](worker-pool.json) include each turn's duration and signed state size. State grew from about 3.4 KB to 25 KB across the conversation.

To reproduce on each SDK, build that version using the command above with a new output path, then run the following. The benchmark driver disables container networking.

```sh
for n in 0 2; do
  LIVETXT_WARM_WORKERS=$n BENCH_PAUSE=0 python tests/core/bench.py livetxt:local
  LIVETXT_WARM_WORKERS=$n BENCH_PAUSE=3 python tests/core/bench.py livetxt:local
done
```
