# Relay for LiveTxt

Relay is optional and requires an editable checkout. The SDK simulation below uses the real LiveKit SDK. The portable conversion tools are described separately below.

## Reconstruct an offline task

Use only trusted, deterministic workers in a network-disabled container with a read-only filesystem, a private temporary directory and no credentials. To try the repository's in-memory approval example from an editable checkout, run

```sh
livetxt legacy relay simulate examples/approval/worker.py \
  --cases examples/approval/sdk.json --replay-safe
```

The first turn greets the user. The second pauses inside a quantity task. The third pauses for confirmation. The fourth returns to the shop with one confirmed order for three items. The CLI checks each response twice with its returned state and compares messages, active agent and declared userdata expectations.

### How it works

`livetxt.relay.tasks.simulate_turn(worker, request, key=key, fixture=path)` takes a trusted worker path, at least 32 random key bytes and an optional trusted fixture path. The request contains `conversation`, `id`, `input`, `model_frames` and the preceding response's `state`. Each frame is assistant text or a scripted tool call such as `{"name":"order","args":{}}`. The caller keeps the key and state. No HTTP route accepts these frames.

A fresh Python process executes the earlier turns again with the recorded frames. This reconstructs the waiting Python function, including nested tasks. Before each new input, Relay compares earlier messages, tools, normalized histories, model inputs, current agent and observed application data with signed digests. Divergence stops the run. A repeat of the last ID with the returned state returns the same result without launching a child. Changing the input, worker file, fixture file, SDK version or conversation invalidates that retry. Imported dependencies must also stay fixed. The state is readable by its holder. Limits are 32 steps, 500,000 bytes of scripted inputs and 1.5 MB of state. Reconstructing N turns across N cold calls takes N(N+1)/2 SDK turns.

**Earlier tools execute again.** This mode is suitable only when those executions are harmless. A Python audit hook rejects common file writes, subprocess launches, network connections and file-backed SQLite connections even if a tool catches the exception. It cannot isolate native extensions or make external writes safe. Never point it at a real booking service. The SDK server continues to reject suspended tasks with 422.

### Choose each response as the conversation unfolds

A Python caller can omit `model_frames` and supply `respond` instead. For example, with the approval worker from the CLI example, the following decision function asks the worker to start an order when its tool is available.

```python
import secrets
from livetxt.relay.tasks import simulate_turn

def respond(prompt):
    if "order" in prompt["tools"]:
        return {"name": "order", "args": {}}
    return "What would you like?"

key = secrets.token_bytes(32)
result = simulate_turn(
    "examples/approval/worker.py",
    {"conversation": "cart", "id": "1", "input": "Order"},
    key=key, checkpoint=True, respond=respond,
)
assert result["messages"] == ["How many?"]
```

The synchronous callback runs in a caller thread on POSIX and receives the SDK history, tool names, schemas, tool choice, request ID and zero-based model call index. It returns text, one tool call or a `calls` list in a dictionary. Use only trusted model code and set a timeout for any provider. The child has 90 seconds for the whole turn and uses a local socket pair with up to 32 exchanges of 500,000 bytes per direction each. Your callback sees private conversation content. Keep provider credentials out of prompts, application state and responses.

Only the new turn calls the function. Earlier pending decisions are retained in the signed prefix and replayed locally. Inference can still repeat if a caller loses an uncommitted result or concurrently submits the same stale request. Keep callback behavior limited to inference. The booking comparisons use deterministic callbacks in network-disabled containers and make no hosted provider calls.

### Checkpoint completed work

Add `--checkpoint` to the approval command or pass `checkpoint=True` to `simulate_turn`. Use `--codec path.py` or `codec=path` for the same trusted [userdata codec](limits.md#custom-userdata) interface as the SDK runtime. The mode and codec source are bound to the signed conversation. A failed snapshot ends the turn. Relay never silently restarts from scratch.

After the SDK returns from the waiting parent tool, Relay saves the active agent, both histories and application state and clears the pending script. The next process restores the checkpoint before consuming new input. A still-suspended task instead keeps its steps since the last checkpoint. A task lasting N messages can still require quadratic work. A completed turn followed by ordinary text costs one new SDK turn. The fixture's initial dump remains available for the independent comparison.

The [SQLite caller](../examples/relay_caller.py) shows how a trusted backend can own the only durable effect. It runs the disposable simulation outside the write lock. It checks for a competing commit, compares the completed application projection with the previous completed projection and writes the change and response in one transaction. Pending turns save only the response. An identical retry returns that saved response, even after reopening SQLite. The caller must authenticate each request, isolate storage by deployment, validate shared inventory constraints, keep this plaintext database private and never publish an old response as the latest state. Only writes through the same SQLite transaction are atomic. External service calls inside a worker or commit callback remain unsafe.

### Application fixtures

The optional `--fixture` module runs inside the child. Its paired `dump(session)` and `restore(session, saved)` hooks capture JSON after startup and before the first user input. Restore updates fresh objects in place, returns None and must reproduce the original dump. This lets a random calendar start with the same slots on every run while preserving references held by the agent. The initial dump cannot fix effects or model decisions made earlier during startup.

An optional `setup(session, ctx)` configures test dependencies. An optional `project(session)` returns the JSON data to compare after each turn, defaulting to the SDK userdata serializer. Include every change relevant to the test. A fixture may route a report to the one disposable file supplied to `output_file(session, path)` by explicitly returning True. The parent removes that file when the child finishes.

### Compare with continuous SDK sessions

Use the same pinned LiveKit examples archive and test dependencies as the [SDK gate](sdk-gate.md). From the editable checkout in an isolated environment with writable temporary storage, run

```sh
python tests/relay_tasks.py /path/to/agents-1.8.11.tar.gz
python -m pytest -q tests/test_relay_tasks.py
```

The [harness](../tests/relay_tasks.py) verifies the archive hash, extracts the original examples and checks their Python files after each scenario. It compares cold Relay turns against an independent process running a single continuous SDK session. Each side uses the same scripted decisions and initial application data. The comparison covers ordered messages, tool arguments and outputs, handoffs, active agent and tools, instructions, both histories, model inputs and the [fixture's application state](../tests/relay_fixture.py). It excludes volatile SDK IDs and timestamps and renames generated XML tool IDs consistently within summary prompts. A duplicate with the returned state must match exactly. Changed input, a different conversation or a modified signed prefix must fail.

Both SDK 1.8.11 and 1.9.2 matched the continuous reference in all 23 turns on 14 December 2026. The four-turn front desk conversation called the model callback nine times, and the seven-turn healthcare conversation called it sixteen times. The test asserts the exact request ID and index of every callback. Each retry was served from saved state or the caller database. Name capture took four turns and the configured survey took eight.

Both booking examples use their own synthetic storage. The front desk uses a test tagger and cannot display its room UI. Healthcare has no live transfer. The survey test first checks for the original SDK exception, then applies the same summary view to the example in both processes. This hides trailing configuration updates only when they follow a marked summary. It redirects the CSV to a disposable file and checks the contents before cleanup.

## Portable conversion

### Try a multi-agent conversation

Run these from the repository root with LiveTxt installed. Use a trusted offline test project. Verification executes its Python tools.

```sh
livetxt legacy relay analyze examples/shop/worker.py --agent rules
livetxt legacy relay compile examples/shop/worker.py
livetxt legacy relay verify examples/shop/worker.py
livetxt legacy relay diff examples/shop/worker.py
```

The analyzer reads the project without importing it. The optional rules planner repeats turns whose first tool has a positive integer argument and whose last frame emits text. Boolean confirmations do not count as integers. Proposals have at most 16 steps. When a long text script would repeat the baseline exactly, the planner chooses a shorter prefix. The entire original baseline still runs. It scales positive integer tool arguments to exercise state changes. The shop script revisits the ordering agent and adds to the cart twice per visit. A rule may generate an invalid transition. Review the plan before verification.

- `worker.relay.json` contains module hashes, discovered agents, fields, tools, risks, the baseline digest and the optional proposal. Field names are hints. The runtime still selects its own state strategy.
- `worker.relay.lock` pins that manifest, the generated portable release, the simulated build and the Relay implementation. Compiler or runtime updates can require a reviewed lock refresh.
- `.livetxt/relay-worker/main.py` is the standard portable Python release for this entrypoint. The directory is beside the source. The simulated artifact used by tests is built in a temporary directory.
- `.livetxt/relay-worker/evidence.json` records trace digests, active agents, completed tool names, state modes and the optional SDK version. Keep generated artifacts private.

For a different agent, replace the entrypoint throughout. Relay looks for a sibling `turns.json` by default. Use `--cases path/to/cases.json` on every command for another transcript. Analysis and compilation can run without cases. Verification needs a single scripted text conversation using `input`, optional `metadata`, optional `model_frames` and optional string `id`. Supply nonempty `expect` objects on each baseline turn unless using the SDK reference. Explicit retries must repeat the preceding turn exactly. Use the standard `livetxt test` for other channels and negative HTTP cases.

## Review and CI

Run `diff` before regenerating the manifest. Review and commit the manifest, lock and sanitized baseline alongside the voice sources. Run `verify` from a clean checkout in CI, without regenerating the contract. Keep the verifier and CI policy under independent review. Lock files detect drift but cannot establish who approved changes.

Relay runs each simulated turn in a fresh interpreter and compares ordinary state restoration with forced journal replay. It checks the baseline expectations and retries each request against its latest signed state. Generated scenarios add coverage and cannot replace the baseline. A tool error in a proposed scenario fails verification. Neither conversion nor the default verifier starts the original voice worker.

For a stronger reference, optionally install the SDK extra on a test machine and run

```sh
livetxt legacy relay verify examples/shop/worker.py --sdk
```

This also runs the original code twice in separate roomless SDK sessions with scripted inference. The adapter supplies a virtual job, participant and metadata. It supports a single registered AgentServer job or an entrypoint or job function, including package-relative imports and module-level AgentSession aliases. The child supplies placeholder credentials for SDK constructor checks and replaces the initial model with scripted inference. It blocks common outbound calls. Applications that construct their own clients, dynamically import sessions or override the model later may still fail offline. It compares assistant messages, JSON userdata, active agents and completed tool calls, arguments, outputs and error flags. Tool output text is compared literally. Use positive transcripts here and keep expected HTTP errors in `livetxt test`. It does not prove equivalence of prompts, voice, side effects or arbitrary Python state. Verify other runtimes separately.

## Optional local coding agent

```sh
livetxt legacy relay analyze examples/shop/worker.py --agent codex
```

Only this explicit option invokes the installed Codex CLI. It uses the developer's login and can send symbol names, field names and tool argument shapes to a remote model provider. Check those names for sensitive data before opting in. Output is limited to existing turn numbers and an integer multiplier. Inspect the manifest and recompile before verification. Running analyze without an agent resets the proposal. CI needs neither Codex nor its credentials.

## Safety limits

Use isolated CI with outbound access disabled and no production credentials. The child process blocks some common network and process calls, but this is not a sandbox. Trusted application code can still mutate local resources. Static checks are incomplete. The verifier may reject a workflow that cannot replay safely. Neither a passing comparison nor retrying the latest state protects against concurrent stale submissions or an external commit followed by a crash. Keep the caller's conversation lock and downstream idempotency controls.
