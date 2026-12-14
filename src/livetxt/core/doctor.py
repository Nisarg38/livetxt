"""Source diagnostics and an explicit two-turn probe for trusted local workers."""

import ast
import json
import keyword
import secrets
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


def phone_edges(worker):
    for path, tree in sources(worker):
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
    return {"ok": True, "cold_turns": 2}


def doctor(worker, args, policy):
    findings = diagnose(worker, policy, args.userdata_codec is not None)
    dependencies = sorted(environment_checks(worker))
    sip = sorted(set(phone_edges(worker)))
    result = probe(worker, args) if args.probe else None
    ok = not findings and not dependencies and (result is None or result["ok"])
    hints = []
    if dependencies:
        hints.append(
            "Install the worker project and LiveTxt together in one virtual environment."
        )
    if sip:
        hints.append(
            "Text senders have STANDARD kind and no SIP attributes. If the entrypoint "
            "requires a phone call, use 'livetxt scaffold text_worker.py' with your "
            "existing agent and trusted account routing."
        )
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


def scaffold(path, factory):
    if path.suffix != ".py":
        raise ValueError("Choose a new .py file")
    if factory:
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
import inspect

from livekit import agents


'''
        + setup
        + """


async def entrypoint(ctx: agents.JobContext):
    agent = build_agent(ctx)
    if inspect.isawaitable(agent):
        agent = await agent
    # Set typed userdata here if your agent needs it. Select a text LLM.
    session = agents.AgentSession(llm="openai/gpt-4.1-mini")
    await session.start(agent=agent)


if __name__ == "__main__":
    agents.cli.run_app(agents.WorkerOptions(entrypoint_fnc=entrypoint))
"""
    )
    with path.open("x") as f:
        f.write(code)
    print(
        f"Created {path}. Configure build_agent and the model, then run livetxt doctor {path} --probe."
    )
