"""Optional, offline SDK simulation for trusted, replay-safe workers only.

A new interpreter reconstructs pending tasks from scripted inputs on each call.
Never use with a production service or a tool that has external side effects.
"""

import hashlib
import hmac
import json
import os
import runpy
import subprocess
import sys
import tempfile
from importlib.metadata import version
from pathlib import Path

from livetxt.core.api import TurnError, digest, encode
from livetxt.core.policy import preflight

from .inference import connect, exchange, predict


def simulate_turn(
    worker, request, *, key, fixture=None, checkpoint=False, codec=None, respond=None
):
    """Run one isolated text turn, accepting only a signed Relay prefix."""
    if not isinstance(key, bytes) or len(key) < 32:
        raise ValueError("Use a private simulation key of at least 32 bytes")
    worker = Path(worker).resolve()
    fixture = Path(fixture).resolve() if fixture else None
    if not isinstance(request, dict):
        raise TurnError(400, "Expected a scripted request")
    step = dict(request)
    prior = step.pop("state", None)
    if respond is not None:
        if not callable(respond) or "model_frames" in step:
            raise TurnError(
                400, "Caller inference requires a callback and no scripted frames"
            )
        step["model_frames"] = []
    if (
        set(step) != {"conversation", "input", "id", "model_frames"}
        or not all(
            isinstance(step[k], str) and step[k].strip()
            for k in ("conversation", "input", "id")
        )
        or not isinstance(step["model_frames"], list)
    ):
        raise TurnError(400, "Expected conversation, id, input and model_frames")
    if codec and not checkpoint:
        raise ValueError("Checkpoint mode is required for a userdata codec")
    source = Path(codec).read_text() if codec else None
    scope = digest(
        [
            version("livekit-agents"),
            checkpoint,
            respond is not None,
            source,
            str(worker),
            hashlib.sha256(worker.read_bytes()).hexdigest(),
            hashlib.sha256(fixture.read_bytes()).hexdigest() if fixture else None,
            step["conversation"],
        ]
    )

    def sign(body):
        return hmac.digest(
            key, b"livetxt.relay.tasks.v1:" + encode(body), "sha256"
        ).hex()

    state = {"scope": scope, "steps": [], "checks": [], "ids": []}
    if prior is not None:
        if not isinstance(prior, dict):
            raise TurnError(409, "Invalid Relay state")
        state = dict(prior)
        signature = state.pop("signature", None)
        if (
            not isinstance(signature, str)
            or not signature.isascii()
            or not hmac.compare_digest(signature, sign(state))
            or state["scope"] != scope
        ):
            raise TurnError(409, "Relay state or conversation changed")
        for index, (rid, fingerprint) in enumerate(state["ids"]):
            if rid == step["id"]:
                if fingerprint != digest(step):
                    raise TurnError(409, "Relay request ID conflict")
                if index == len(state["ids"]) - 1:
                    return json.loads(encode(dict(state["last"], state=prior)))
                raise TurnError(409, "Stale Relay request ID")
    # Preserve the model's original JSON argument order in SDK history.
    steps = [*state["steps"], json.dumps(step, allow_nan=False)]
    if len(state["ids"]) >= 32 or len(encode(steps)) > 500_000:
        raise TurnError(413, "Relay simulation transcript is too large")
    try:
        unavailable = preflight(worker, defer_transfers=True)
    except ValueError as exc:
        raise TurnError(422, str(exc)) from exc
    env = {
        k: os.environ[k]
        for k in ("PATH", "PYTHONPATH", "LANG", "TZ")
        if k in os.environ
    }
    env.update(
        PYTHONHASHSEED="0",
        PYTHONDONTWRITEBYTECODE="1",
        PYTHON_DOTENV_DISABLED="1",
        HOME="/nonexistent",
    )
    with tempfile.TemporaryDirectory() as folder, exchange(respond) as fds:
        artifact = str(Path(folder).resolve() / "output")
        try:
            result = subprocess.run(
                [sys.executable, "-c", "from livetxt.relay.tasks import main; main()"],
                input=encode(
                    [
                        str(worker),
                        str(fixture) if fixture else None,
                        steps,
                        state["checks"],
                        unavailable,
                        state.get("initial"),
                        artifact,
                        state.get("memory"),
                        source,
                        checkpoint,
                        sign(["config", scope]),
                        fds,
                    ]
                ),
                env=env,
                pass_fds=fds,
                cwd=worker.parent,
                stdout=subprocess.PIPE,
                timeout=90,
            )
        except subprocess.TimeoutExpired as exc:
            raise TurnError(504, "Relay simulation timed out") from exc
    if result.returncode or b"\nRELAY " not in result.stdout:
        raise TurnError(500, "Relay child failed")
    row = json.loads(result.stdout.rsplit(b"\nRELAY ", 1)[1])
    if "error" in row:
        raise TurnError(row["status"], row["error"])
    if respond is not None:
        steps[-1] = row.pop("generated")
        if len(encode(steps)) > 500_000:
            raise TurnError(413, "Relay simulation transcript is too large")
    state["initial"] = row.pop("initial")
    memory = row.pop("checkpoint", None)
    state.update(steps=steps, checks=[*state["checks"], digest(row)], last=row)
    state["ids"].append([step["id"], digest(step)])
    if memory is not None:
        state.update(memory=memory, steps=[], checks=[])
    state["signature"] = sign(state)
    if len(encode(state)) > 1_500_000:
        raise TurnError(413, "Relay state is too large")
    return json.loads(encode(dict(row, state=state)))


def history(ctx):
    return [
        {
            k: v
            for k, v in item.items()
            if k
            in (
                "type",
                "role",
                "content",
                "name",
                "arguments",
                "output",
                "is_error",
                "old_agent_id",
                "new_agent_id",
                "instructions",
                "tools_added",
                "tools_removed",
            )
        }
        for item in ctx.to_dict()["items"]
    ]


async def simulate(
    file,
    fixture,
    steps,
    checks,
    unavailable,
    initial,
    artifact,
    memory,
    codec,
    checkpoint,
    config_key,
    fds,
):
    from livekit.agents import NOT_GIVEN, llm
    from livekit.agents.llm.utils import build_legacy_openai_schema

    from livetxt.core.compat import open_worker
    from livetxt.core.runner import pack_memory, unpack_memory
    from livetxt.core.state import Unsupported, data_of, reply, snapshot, userdata

    from .reference import Offline

    if memory:
        unpack_memory(memory)

    channel = connect(fds[0]) if fds else None
    inference_errors = []
    denied = []
    allow_output = False

    def guard(event, args):
        if event == "open":
            if allow_output and args[0] == artifact:
                return
            if not args[2] & (
                os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND
            ):
                return
        elif event == "sqlite3.connect":
            if args[0] == ":memory:":
                return
        elif event not in {
            "os.chmod",
            "os.chown",
            "os.utime",
            "os.kill",
            "socket.connect",
            "socket.bind",
            "socket.sendto",
            "socket.getaddrinfo",
            "subprocess.Popen",
            "os.system",
            "os.exec",
            "os.posix_spawn",
            "os.mkdir",
            "os.rename",
            "os.remove",
            "os.rmdir",
            "os.truncate",
            "os.link",
            "os.symlink",
            "os.fork",
        }:
            return
        denied.append(event)
        raise PermissionError("External I/O during offline Relay simulation: " + event)

    sys.addaudithook(guard)
    model = Offline()
    chat = model.chat

    def observe(*, chat_ctx, tools=None, **kw):
        schemas = [
            t.info.raw_schema
            if isinstance(t, llm.RawFunctionTool)
            else build_legacy_openai_schema(t, internally_tagged=True)
            for t in tools or []
        ]
        inputs.append(
            dict(
                history=history(chat_ctx),
                schemas=schemas,
                tools=sorted(t.info.name for t in tools or []),
                choice="(unset)"
                if kw.get("tool_choice") is NOT_GIVEN
                else kw.get("tool_choice"),
            )
        )
        if channel is not None and i == len(checks):
            try:
                prompt = dict(
                    inputs[-1],
                    history=chat_ctx.to_dict()["items"],
                    request_id=step["id"],
                    index=len(inputs) - 1,
                )
                frame = predict(channel, prompt)
                step["model_frames"].append(frame)
                model.frames.append(frame)
            except Exception as exc:
                inference_errors.append(True)
                raise TurnError(502, "Invalid inference response") from exc
        return chat(chat_ctx=chat_ctx, tools=tools, **kw)

    model.chat = observe
    hooks = runpy.run_path(fixture) if fixture else {}
    seen = set()
    for i, raw in enumerate(steps):
        step = json.loads(raw)
        inputs = []
        model.frames = list(step["model_frames"])
        if i == 0:
            session = await open_worker(
                Path(file),
                step,
                memory,
                lambda *a, **kw: model,
                bytes.fromhex(config_key),
                codec,
                unavailable=unavailable,
                allow_pending=True,
            )
            if memory:
                seen.update(item.id for item in session.history.items)
            elif "dump" in hooks or "restore" in hooks:
                if not all(callable(hooks.get(k)) for k in ("dump", "restore")):
                    raise Unsupported("A Relay fixture needs both dump and restore")
                if checks:
                    if hooks["restore"](session, json.loads(initial)) is not None:
                        raise Unsupported("Relay fixtures must restore state in place")
                captured = json.dumps(hooks["dump"](session), allow_nan=False)
                if checks and initial != captured:
                    raise TurnError(409, "Relay initial state changed")
                initial = captured
            if "setup" in hooks:
                hooks["setup"](session, session.text_job)
            if "output_file" in hooks:
                allow_output = hooks["output_file"](session, artifact) is True
        os.environ["LIVETXT_REQUEST_ID"] = session.text_job.job.id = step["id"]
        await session.run(user_input=step["input"])
        if inference_errors:
            raise TurnError(502, "Invalid inference response")
        pending = bool(session.check_boundary())
        if model.missing or model.frames:
            raise Unsupported(
                f"Script mismatch on turn {i + 1}: missing={model.missing}, unused={len(model.frames)}"
            )
        agent = session.current_agent
        items = [item for item in session.history.items if item.id not in seen]
        seen.update(item.id for item in items)
        row = dict(
            instructions=agent.instructions
            if isinstance(agent.instructions, str)
            else vars(agent.instructions),
            agent=type(agent).__qualname__,
            agent_id=agent.id,
            pending=pending,
            active_tools=[t.id for t in agent.tools],
            model_inputs=inputs,
            history=history(agent.chat_ctx),
            session_history=history(session.history),
            application=hooks["project"](session)
            if "project" in hooks
            else userdata(data_of(session)),
            **reply(items),
        )
        if denied:
            raise Unsupported("External I/O during Relay simulation: " + denied[0])
        if i < len(checks) and digest(row) != checks[i]:
            raise TurnError(409, f"Relay replay diverged at turn {i + 1}")
    if channel is not None:
        channel.close()
        row["generated"] = json.dumps(step, allow_nan=False)
    if checkpoint and not pending:
        row["checkpoint"] = pack_memory(snapshot(session))
    if denied:
        raise Unsupported("External I/O during Relay simulation: " + denied[0])
    return dict(row, initial=initial)


def main():
    from livetxt.core.compat import run_once
    from livetxt.core.state import Unsupported

    try:
        row = run_once(simulate(*json.load(sys.stdin)))
    except (Unsupported, PermissionError, TurnError) as exc:
        row = dict(error=str(exc), status=getattr(exc, "status", 422))
    sys.__stdout__.write("\nRELAY " + encode(row).decode() + "\n")
    sys.__stdout__.flush()
    os._exit(0)


def transcript(worker, steps, fixture, **options):
    """Run Relay cases, retaining the signed prefix in the caller only."""
    key = os.urandom(32)
    state = None
    for step in steps:
        request = dict(
            step["request"], conversation="relay", id=step["id"], state=state
        )
        try:
            result = simulate_turn(worker, request, key=key, fixture=fixture, **options)
            state = result["state"]
            if (
                simulate_turn(
                    worker,
                    dict(request, state=state),
                    key=key,
                    fixture=fixture,
                    **options,
                )
                != result
            ):
                raise ValueError("Duplicate response changed")
        except TurnError as exc:
            raise ValueError(f"Turn {step['id']} ({exc.status}): {exc}") from exc
        expected = step["expect"]
        if "messages" in expected and expected["messages"] != result["messages"]:
            raise ValueError(f"Unexpected messages at {step['id']}")
        fields = expected.get("state", {})
        if (
            fields.get("mode", "replay") != "replay"
            or set(fields) - {"mode", "agent", "userdata"}
            or set(expected) - {"messages", "state"}
        ):
            raise ValueError("Unsupported Relay simulation expectation")
        for name, field in (("agent", "agent"), ("userdata", "application")):
            if name in fields and fields[name] != result[field]:
                raise ValueError(f"Unexpected {name} at {step['id']}")
        print(json.dumps({k: result[k] for k in ("agent", "pending", "messages")}))
