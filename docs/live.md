# Run the full text path locally

The playground runs the same release handler as a deployment. It starts a separate local HTTP client with a temporary SQLite database. Each turn carries the previous signed state. No LiveKit server, long-lived agent session, external model subscription or messaging provider is required.

## Local model

Install Python 3.12, uv, Node 22 and npm. From the project root run the following.

```sh
uv venv --python 3.12
. .venv/bin/activate
uv pip install -e '.[sdk,test]'
npm ci
```

Start a local OpenAI-compatible chat server with tool calling. The verified model was [Qwen3 1.7B, Q4_K_M](https://huggingface.co/unsloth/Qwen3-1.7B-GGUF/tree/d7f544eead698dbd1f15126ef60b45a1e1933222) on llama.cpp build 13209 (a48159cd9) on Linux ARM64. The model download is about 1.1 GB. Keep it outside the project. With a compatible llama-server installed, run the following in a separate terminal.

```sh
mkdir -p "$HOME/.cache/livetxt"
model="$HOME/.cache/livetxt/qwen3.gguf"
curl -fL https://huggingface.co/unsloth/Qwen3-1.7B-GGUF/resolve/d7f544eead698dbd1f15126ef60b45a1e1933222/Qwen3-1.7B-Q4_K_M.gguf -o "$model"
echo "b139949c5bd74937ad8ed8c8cf3d9ffb1e99c866c823204dc42c0d91fa181897  $model" | sha256sum -c -
llama-server --host 127.0.0.1 --port 18921 -m "$model" -a qwen3 -c 4096 -t 2 -np 1 --jinja --chat-template-kwargs '{"enable_thinking":false}' --no-ui -n 180
```

Once the local model reports ready, start the playground.

```sh
livetxt play examples/shop/worker.py --model qwen3
```

Open http://127.0.0.1:8787/ and try “Start a new order”, “Add 3 units to my cart” and “Return to the previous agent”. The trace should show order, add and back. To use the real SDK on CPython run `livetxt play examples/shop/worker.py --model qwen3 --target python --engine sdk`. Pass `--model-port` or `--port` to change the model or client port. Only run trusted entrypoints with disposable integrations. Tools execute normally and can perform real side effects. The UI is a local development client with no login. Do not put it on the public internet.

The model lives outside the Worker. A remote Worker cannot reach your laptop's loopback address. A custom server uses LIVETXT_BASE_URL including the API version path, LIVETXT_MODEL and a separate LIVETXT_PROVIDER_KEY. Non-loopback endpoints require HTTPS and a dedicated key. The adapter never copies OPENAI_API_KEY into a custom provider request. Local inference sets temperature to zero. For SDK builds the provider plugin handles the model stream. The portable engine uses Chat Completions. Custom llm_node overrides retain control.

## What was exercised

```sh
python tests/real_model.py
python tests/real_model.py --sdk
python tests/lambda_image.py --real
python tests/verify_stateless.py --containers
python tests/corpus.py --output docs/corpus.json
```

The first two tests build the six-module shop and use the actual playground HTTP caller. Each sends SMS-shaped test data through three turns, checks virtual sender identity, exact tool calls, active class and the quantity stored in SQLite, retries every turn, and rejects a conflicting retry. Inference chooses all tool calls. There are no model frames. The tests check state rather than matching free-form generated wording. Model behavior can vary across builds and hardware.

The third test builds an SDK Lambda image on the local Docker host and runs the official AWS Python runtime interface client. A local HTTP double serves the [Lambda Runtime API](https://docs.aws.amazon.com/lambda/latest/dg/runtimes-api.html). The test covers denied access, a real-model handoff, a cart mutation and a duplicate. Linux host networking lets the container reach the local model and Runtime API. No AWS resource is used. The fourth command runs the offline regression suite including real workerd, SDK, Docker and AWS image execution with deterministic inference. The last command downloads a pinned public source archive for static checks only.

The client stores full results for safe HTTP retries. A repeated message ID returns the prior display result with duplicate=true, without invoking the agent or adding a new row. The underlying stateless handler returns empty outgoing events for a duplicate. The client exposes messages and a small trace, never the signed state, provider keys or raw history. SQLite serializes these demo turns globally. Use per-conversation coordination in production. Reloading the page starts a new thread. Stopping play removes the temporary database. Changing channel starts a new conversation. Channel selection exercises normalized inbound data without sending real SMS or WhatsApp messages.

## Ecosystem gate

The [audit](corpus.json) covers 83 Python files and 29 run_app entrypoints under [LiveKit Agents 1.8.11 examples](https://github.com/livekit/agents/tree/296f28b0198dea71211f9a5e5cb8187292ab896a/examples). Three passed portable static checks and compilation. Seven passed SDK static checks and compilation. For example, the homepage agent now compiles on portable, but its package resources and background tasks still need runtime validation. Preflight now rejects four additional entrypoints that rely on a duplex session, live RTC statistics, an external MCP server or IVR. The SDK check defers dependency and import availability to the host. These counts cannot predict successful turns. Several examples depend on telephony, avatars, audio, external databases, retrieval or remote tools. The scanner rejects some applications conservatively. Runtime errors are still possible.

The [official starter](https://github.com/livekit-examples/agent-starter-python/blob/5c988cc29b75214c8cc66007576fffb82f4d20f4/src/agent.py) and [data capture example](https://github.com/livekit/agents/blob/296f28b0198dea71211f9a5e5cb8187292ab896a/examples/data_capture_sim/agent.py) are unchanged, with hashes recorded. The starter passed two simulated turns on both engines. The SDK data capture run followed GetNameTask across three fresh processes, dynamically installed confirm_name and returned to the parent agent. A separate test sends an invalid synthetic email to GetEmailTask and checks that the model can ask for a correction. Do not use this alpha for payment or sensitive personal data. Other capture tools remain unverified.

## Lambda images

```sh
livetxt deploy worker.py --target aws-image --engine sdk --name livetxt-example --dry-run
```

This builds an image locally. The image includes Python, the SDK, its OpenAI plugin and awslambdaric. It uses the Docker host architecture. Match the Lambda architecture and test any native dependencies. The ZIP path remains available for lightweight projects. For a future authorized release, the same aws-image command without --dry-run requires --image-uri with an explicit private ECR tag. It tags and pushes using an existing Docker login and updates a named existing image-based function using the AWS CLI. No repository or function is created. Provision secrets, networking, timeouts, architecture and invocation permissions separately. See [AWS container-image requirements](https://docs.aws.amazon.com/lambda/latest/dg/images-create.html).
