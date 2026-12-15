"""Source diagnostics and an explicit two-turn probe for trusted local workers."""

import ast
import json
import keyword
import secrets
import shlex
import tempfile
import tomllib
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

from packaging.requirements import Requirement

from .api import TurnError, run_turn
from .check import diagnose, sources


def environment_checks(worker):
    # Only use the nearest project. A monorepo can have independent workers.
    for directory in worker.parents:
        project = directory / "pyproject.toml"
        if not project.is_file():
            continue
        metadata = tomllib.loads(project.read_text()).get("project", {})
        if type(metadata) is not dict:
            raise ValueError("Expected a project table in pyproject.toml")
        dependencies = metadata.get("dependencies", [])
        if not isinstance(dependencies, list) or not all(
            isinstance(d, str) for d in dependencies
        ):
            raise ValueError("Expected a list of project dependencies")
        for spec in dependencies:
            req = Requirement(spec)
            if req.marker and not req.marker.evaluate():
                continue
            try:
                installed = version(req.name)
                if installed in req.specifier:
                    continue
            except PackageNotFoundError:
                installed = "missing"
            yield f"{req.name}{req.specifier} ({installed})"
        break


def phone_edges(worker, modules):
    for path, tree in modules:
        if isinstance(tree, ast.Module):
            for n in ast.walk(tree):
                if getattr(n, "attr", None) == "PARTICIPANT_KIND_SIP" or (
                    isinstance(n, ast.Constant)
                    and n.value in ("sip.phoneNumber", "sip.trunkPhoneNumber")
                ):
                    yield f"{path.relative_to(worker.parent)}:{n.lineno}"


def probe(worker, args):
    key = secrets.token_bytes(32)
    state = None
    failure = {}

    def locate(kind, location):
        failure["exception"] = kind
        if location:
            failure["file"], failure["line"] = location

    for i, text in enumerate(("Hello", "Continue"), 1):
        try:
            result = run_turn(
                worker,
                {"id": str(i), "input": text, "conversation": "doctor", "state": state},
                key=key,
                model_factory=Path(__file__).with_name("smoke.py"),
                userdata_codec=args.userdata_codec,
                text_policy=args.text_policy,
                on_failure=locate,
                agent_factory=getattr(args, "factory", None),
            )
        except TurnError as exc:
            advice = {
                504: "Time imports and startup separately. Each turn has a 90 second limit.",
                409: "Check whether the worker or state changed between turns.",
                422: "Review the static findings, entrypoint and supported session state.",
            }.get(
                exc.status,
                "Inspect the worker location and its required configuration.",
            )
            if (
                exc.status == 422
                and getattr(args, "factory", None)
                and str(exc).startswith(("Factory ", "Select a top-level"))
            ):
                advice = str(exc)
            if failure.get("exception") == "ModuleNotFoundError":
                advice = "Install the worker package and LiveTxt together in the same environment."
            return dict(ok=False, turn=i, status=exc.status, fix=advice, **failure)
        if not result["messages"]:
            return {
                "ok": False,
                "turn": i,
                "fix": "No reply. Check the text model and entrypoint.",
            }
        state = result["state"]
    current = state["memory"]["chat_ctx"]["current"]
    return {
        "ok": True,
        "cold_turns": 2,
        "agent": current["id"],
        "tools": current["tools"],
    }


def doctor(worker, args, policy):
    findings = diagnose(worker, policy, args.userdata_codec is not None)
    dependencies = sorted(environment_checks(worker))
    modules = list(sources(worker))
    sip = sorted(set(phone_edges(worker, modules)))
    result = probe(worker, args) if args.probe else None
    ok = not findings and not dependencies and (result is None or result["ok"])
    hints = []
    if dependencies:
        hints.append(
            "Install the worker project and LiveTxt together in one virtual environment."
        )
    candidates = list(agent_candidates(worker, modules))
    if sip:
        hints.append(
            "Text senders have STANDARD kind and no SIP attributes. If dispatch requires a call, "
            "use --factory or scaffold a text entrypoint with trusted account routing."
        )
    if not args.factory and (sip or findings or (result and not result["ok"])):
        hints.extend(startup_hints(args.worker, candidates))
    if sip and result and result.get("file") in {ref.rsplit(":", 1)[0] for ref in sip}:
        result["hint"] = (
            "This module inspects SIP participants. Check for a required call before session.start()."
        )
    if args.json:
        print(
            json.dumps(
                {
                    "version": 1,
                    "ok": ok,
                    "diagnostics": findings,
                    "dependencies": dependencies,
                    "phone_edges": sip,
                    "agent_candidates": candidates,
                    "hints": hints,
                    "probe": result,
                },
                sort_keys=True,
            )
        )
    else:
        from .check import report

        report(worker, findings, False)
        for dep in dependencies:
            print("Dependency:", dep)
        if sip:
            print("Check phone assumptions at", ", ".join(sip))
        for hint in hints:
            print(hint)
        if result is None:
            print("Static only. Use --probe on a trusted worker to run two cold turns.")
        elif result["ok"]:
            print("Active agent:", result["agent"])
            print("Registered tools:", ", ".join(result["tools"]) or "(none)")
            print(
                "Two cold turns passed. Static findings still require review."
                if not ok
                else "Two cold turns passed."
            )
        else:
            where = f"{result['file']}:{result['line']} " if "file" in result else ""
            print(
                f"Turn {result['turn']} failed. {where}{result.get('exception', '')} {result['fix']}"
            )
            if result.get("hint"):
                print(result["hint"])
    if not ok:
        raise SystemExit(1)


def required_parameters(cls):
    init = next(
        (
            f
            for f in cls.body
            if isinstance(f, ast.FunctionDef) and f.name == "__init__"
        ),
        None,
    )
    if not init or len(init.args.posonlyargs) > 1:
        return None
    a = init.args
    positional = a.posonlyargs + a.args
    required = [x.arg for x in positional[1 : len(positional) - len(a.defaults)]]
    required += [x.arg for x, d in zip(a.kwonlyargs, a.kw_defaults) if d is None]
    return required


def agent_candidates(worker, modules):
    """Inspect local definitions and direct construction sites without importing them."""
    for path, tree in sorted(modules, key=lambda pair: pair[0]):
        if not isinstance(tree, ast.Module):
            continue
        bases = {"Agent"}
        for node in tree.body:
            if isinstance(node, ast.ImportFrom) and node.module == "livekit.agents":
                bases.update(
                    a.asname or a.name for a in node.names if a.name == "Agent"
                )
        for cls in tree.body:
            if not isinstance(cls, ast.ClassDef) or not any(
                ast.unparse(base).split(".")[-1] in bases for base in cls.bases
            ):
                continue
            sites = []
            for fn in tree.body:
                if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    for call in ast.walk(fn):
                        if (
                            isinstance(call, ast.Call)
                            and isinstance(call.func, ast.Name)
                            and call.func.id == cls.name
                        ):
                            sites.append({"function": fn.name, "line": call.lineno})
            yield {
                "file": path.relative_to(worker.parent).as_posix(),
                "line": cls.lineno,
                "name": cls.name,
                "required": required_parameters(cls),
                "constructed_in": sites,
            }


def startup_hints(worker, candidates):
    for candidate in candidates:
        src = worker.parent / candidate["file"]
        name = candidate["name"]
        required = candidate["required"]
        detail = f"Shared Agent candidate {name} at {src}:{candidate['line']}."
        for site in candidate["constructed_in"]:
            detail += (
                f" See {site['function']}() at line {site['line']} for existing setup."
            )
        yield detail
        if required is None:
            yield "Use an explicit --factory builder for this constructor."
        else:
            deps = [key for key in required if key not in ("ctx", "job_context")]
            if deps:
                yield "Supply trusted dependencies: " + ", ".join(deps) + "."
            elif not name.startswith("_"):
                yield shlex.join(
                    ["livetxt", "doctor", str(src), "--factory", name, "--probe"]
                )
    if len(candidates) == 1 and candidates[0]["required"] is not None:
        output = worker.with_name("text_worker.py")
        if output.exists():
            yield "Choose a new output file for scaffold. Existing files are never overwritten."
            return
        yield shlex.join(
            ["livetxt", "scaffold", str(output), "--from-worker", str(worker)]
        )
    elif len(candidates) > 1:
        yield "Select the starting Agent explicitly with a --factory builder."


def shared_agent(source, output):
    from .check import package_parts

    source = source.resolve()
    if source.suffix != ".py" or not source.is_file():
        raise ValueError("Choose an existing Python worker")
    candidates = list(agent_candidates(source, sources(source)))
    # Preserve the explicit module choice when it already defines the Agent.
    choices = [c for c in candidates if c["file"] == source.name] or candidates
    if len(choices) != 1:
        raise ValueError(
            "Expected one top-level Agent subclass. Select the starting Agent with --factory module:build_agent"
        )
    candidate = choices[0]
    source = source.parent / candidate["file"]
    package = package_parts(source.parent)
    if not package and source.parent != output.resolve().parent:
        raise ValueError("Place the text entrypoint beside the source .py file")
    parts = [*package, *([] if source.stem == "__init__" else [source.stem])]
    if not parts or not all(
        p.isidentifier() and not keyword.iskeyword(p) for p in parts
    ):
        raise ValueError("Use an importable module or specify --factory")
    required = candidate["required"]
    if required is None:
        raise ValueError(
            "Inherited or positional-only constructor needs --factory module:build_agent"
        )
    if source.parent != output.resolve().parent:
        print("Install the source package in the text worker environment.")
    name = candidate["name"]
    call = ", ".join(f"{k}={k}" for k in required)
    setup = f"from {'.'.join(parts)} import {name} as SharedAgent\n\n\nasync def build_agent(ctx):\n"
    unresolved = [k for k in required if k not in ("ctx", "job_context")]
    if "job_context" in required:
        setup += "    job_context = ctx\n"
    if unresolved:
        setup += "    # Supply trusted dependencies here. Use await livetxt.enter_context(manager) for async clients.\n"
        setup += "    dependencies = await resolve_dependencies(ctx)\n"
        call = ", ".join(
            f"{k}=dependencies[{k!r}]" if k in unresolved else f"{k}={k}"
            for k in required
        )
        setup += f"    return SharedAgent({call})\n\n\nasync def resolve_dependencies(ctx):\n"
        print("Required dependencies:", ", ".join(unresolved))
        for site in candidate["constructed_in"]:
            print(
                f"Review {source}:{site['line']} in {site['function']}() for existing setup."
            )
        return (
            setup
            + f'    raise NotImplementedError("Supply {", ".join(unresolved)} before starting the shared Agent")'
        )
    return setup + f"    return SharedAgent({call})"


def scaffold(path, factory, source=None):
    if path.suffix != ".py":
        raise ValueError("Choose a new .py file")
    if source:
        setup = shared_agent(source, path)
    elif factory:
        module, sep, name = factory.partition(":")
        if not sep or not all(
            part.isidentifier() and not keyword.iskeyword(part)
            for part in [*module.split("."), name]
        ):
            raise ValueError("Use --factory package.module:build_agent")
        setup = f"from {module} import {name} as build_agent"
    else:
        setup = """def build_agent(ctx):
    # Replace this body with your existing Agent and allowed text tools.
    # Resolve the account in your trusted backend before running the agent.
    raise NotImplementedError("Connect your shared Agent in build_agent(ctx)")"""
    code = (
        '''"""Roomless entrypoint. Keep the original worker for voice."""
from livekit import agents
from livetxt.core.factory import start_agent


'''
        + setup
        + """


async def entrypoint(ctx: agents.JobContext):
    await start_agent(lambda ctx: build_agent(ctx), ctx)


if __name__ == "__main__":
    agents.cli.run_app(agents.WorkerOptions(entrypoint_fnc=entrypoint))
"""
    )
    with path.open("x") as f:
        f.write(code)
    print(
        f"Created {path}. Configure build_agent and the model, then run livetxt doctor {path} --probe."
    )


def probe_tools(as_json):
    """Prove native tool selection and result consumption without loading an app."""
    reason = (
        "No valid tool call. Check automatic tool choice and the model's chat template."
    )
    try:
        # Isolate imports from the package's http.py and the user's working tree.
        with tempfile.TemporaryDirectory() as root:
            worker = Path(root) / "probe.py"
            worker.write_bytes(Path(__file__).with_name("tool_probe.py").read_bytes())
            result = run_turn(
                worker,
                {
                    "id": "1",
                    "conversation": "probe",
                    "input": "Use lookup for product tea. What code did it return?",
                },
                key=secrets.token_bytes(32),
                agent_factory="Probe",
            )
    except TurnError as exc:
        reason = f"Text endpoint probe failed ({exc.status}). Check provider settings, model, plugin and timeout."
    else:
        calls = [e for e in result["events"] if e["type"] == "tool_call"]
        outputs = [e for e in result["events"] if e["type"] == "tool_output"]
        try:
            args = json.loads(calls[0]["arguments"]) if len(calls) == 1 else None
        except (ValueError, TypeError):
            args = None
        if args == {"product": "tea"} and calls[0]["name"] == "lookup":
            reason = "The tool was called but its code was not returned in the answer."
            if (
                len(outputs) == 1
                and not outputs[0]["error"]
                and outputs[0]["call_id"] == calls[0]["call_id"]
                and outputs[0]["output"]
                and outputs[0]["output"] in " ".join(result["messages"])
            ):
                reason = ""
    if as_json:
        print(json.dumps({"ok": not reason, "error": reason or None}))
    else:
        print(reason or "Native tool call and answer verified.")
    if reason:
        raise SystemExit(1)
