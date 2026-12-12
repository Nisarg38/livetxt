# Relay for LiveTxt

Relay is an optional, experimental check for portable Python agents. Existing LiveTxt commands, the playground and deployment continue to work independently. **Converting the application requires no LiveKit server, SDK, room, model credentials, Codex or Relay service.** The SDK engine still needs its own dependencies if you choose that runtime.

## Try a multi-agent conversation

Run these from the repository root with LiveTxt installed. Use a trusted offline test project. Verification executes its Python tools.

```sh
livetxt relay analyze examples/shop/worker.py --agent rules
livetxt relay compile examples/shop/worker.py
livetxt relay verify examples/shop/worker.py
livetxt relay diff examples/shop/worker.py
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
livetxt relay verify examples/shop/worker.py --sdk
```

This also runs the original code twice in separate roomless SDK sessions with scripted inference. The adapter supplies a virtual job, participant and metadata. It supports a single registered AgentServer job or an entrypoint or job function, including package-relative imports and module-level AgentSession aliases. The child supplies placeholder credentials for SDK constructor checks and replaces the initial model with scripted inference. It blocks common outbound calls. Applications that construct their own clients, dynamically import sessions or override the model later may still fail offline. It compares assistant messages, JSON userdata, active agents and completed tool calls, arguments, outputs and error flags. Tool output text is compared literally. Use positive transcripts here and keep expected HTTP errors in `livetxt test`. It does not prove equivalence of prompts, voice, side effects or arbitrary Python state. Verify other runtimes separately.

## Optional local coding agent

```sh
livetxt relay analyze examples/shop/worker.py --agent codex
```

Only this explicit option invokes the installed Codex CLI. It uses the developer's login and can send symbol names, field names and tool argument shapes to a remote model provider. Check those names for sensitive data before opting in. Output is limited to existing turn numbers and an integer multiplier. Inspect the manifest and recompile before verification. Running analyze without an agent resets the proposal. CI needs neither Codex nor its credentials.

## Safety limits

Use isolated CI with outbound access disabled and no production credentials. The child process blocks some common network and process calls, but this is not a sandbox. Trusted application code can still mutate local resources. Static checks are incomplete. The verifier may reject a workflow that cannot replay safely. Neither a passing comparison nor retrying the latest state protects against concurrent stale submissions or an external commit followed by a crash. Keep the caller's conversation lock and downstream idempotency controls.
