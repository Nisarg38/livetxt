"""Build an isolated Workers entry point without importing the voice project."""

import argparse
from .assets import read_assets
from .shared_append import bind_append
from .project import Project, collect, REALTIME_ID
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import zipfile

WRANGLER = "4.173.1"


def local_server_sources(project, only=None):
    # Only the local server's reachable Python files. Never copy configuration
    # directories, credentials, or the installed environment.
    files = {}
    for name in sorted(project.local_stdio):
        if only and only != name:
            continue
        entry = project.location(name)
        if entry.name == "__init__.py":
            raise ValueError("Use an explicit MCP server module")
        server = Project(entry, "python", "sdk")
        for rel in server.files.values():
            file = (server.root / rel).resolve()
            if not file.is_relative_to(project.root) or file.suffix != ".py":
                raise ValueError("MCP module escaped the application source root")
            files[file.relative_to(project.root).as_posix()] = file.read_text()
    return files


def stdio_blocker(project):
    names = ", ".join(sorted(project.local_stdio))
    return (
        f"Direct Python MCP subprocess ({names}) needs a replay-safe server binding. "
        "Use dev --target python --engine sdk --simulate for isolated local testing. For one equivalent stateless HTTP service, use --mcp-http MODULE."
    )


def check_http_binding(project, module, mcp_env=None):
    if not module or project.local_stdio != {module}:
        raise ValueError(
            "--mcp-http requires exactly one matching local MCP server module"
        )
    if project.stdio_launch_override:
        raise ValueError("--mcp-http cannot preserve cwd or dynamic launch overrides")
    if project.stdio_env and mcp_env != "caller":
        raise ValueError(
            "--mcp-http cannot preserve child environment. Use --mcp-env caller only when the service independently supplies all child configuration."
        )
    if project.engine != "sdk" or project.target not in (
        "python",
        "cloudflare",
        "docker",
        "aws-image",
    ):
        raise ValueError("--mcp-http needs a Python SDK or SDK container target")
    note = (
        " Caller supplies all child configuration. Child env is discarded."
        if mcp_env
        else ""
    )
    return f"{module} mapped to a caller-owned stateless MCP server via LIVETXT_MCP_RECEIPT_URL (no child process or environment forwarding){note}"


def append_blockers(project, binding):
    return [
        f"Unbound shared append to {name}. For a write-only list use "
        f"--shared-append {name} and commit collection_append events in the caller. "
        "Shared reads and edits require a caller-owned service."
        for name in sorted(project.imported_appends - {binding})
    ]


def voice_timers(project, names):
    """Resolve only explicitly named asynchronous timer functions in this bundle."""
    import inspect
    from types import CodeType

    def nested(code):
        for child in code.co_consts:
            if isinstance(child, CodeType):
                yield child
                yield from nested(child)

    timers = []
    for name in sorted(set(names)):
        module, _, qualname = name.partition(":")
        matches = []
        if module in project.sources:
            path = project.files[module]
            code = compile(project.sources[module], path, "exec")
            matches = [
                (path, fn.co_qualname, fn.co_firstlineno)
                for fn in nested(code)
                if fn.co_qualname == qualname
                and fn.co_flags & inspect.CO_COROUTINE
                and "sleep" in fn.co_names
            ]
        if len(matches) != 1:
            raise ValueError(
                f"Expected one async voice timer containing sleep at {name}. "
                "Use module:qualified_name, with __main__ for the entrypoint."
            )
        timers.extend(matches)
        print(
            f"Text policy cancels scheduled voice timer {name} before it runs.",
            file=sys.stderr,
        )
    return timers


def build(
    path,
    name,
    dev=False,
    simulate=False,
    target="workers",
    engine="portable",
    *,
    fixture=None,
    offline_sdk=False,
    text_model=None,
    guard_realtime=False,
    guard_io=False,
    assets=(),
    append_event=None,
    shared_append=None,
    session_sqlite=None,
    stdio_action=None,
    stdio_reads=(),
    stdio_service=None,
    mcp_http=None,
    mcp_env=None,
    stdio_flags=(),
    stdio_unset=(),
    end_call="refuse",
    omit_voice_timers=(),
):
    if end_call not in ("refuse", "close"):
        raise ValueError("Expected --end-call refuse or close")
    project = Project(
        path,
        target,
        engine,
        append_event=append_event,
        text_model=text_model,
        guard_realtime=guard_realtime,
        guard_io=guard_io,
        sdk_assets=bool(assets),
        session_sqlite=session_sqlite,
    )
    for warning in project.runtime_guards:
        print("Guard:", warning, file=sys.stderr)
    for warning in project.state_warnings:
        if not shared_append or f"--shared-append {shared_append} " not in warning:
            print("Warning:", warning, file=sys.stderr)
    for message in project.replacements:
        print(message, file=sys.stderr)
    if offline_sdk:
        if not (
            dev
            and simulate
            and target == "python"
            and engine == "sdk"
            and fixture is None
        ):
            raise ValueError(
                "--offline-sdk requires dev --simulate --target python --engine sdk without fixtures"
            )
        allowed = {
            "unrecorded operation asyncio.gather",
            "unrecorded nondeterminism secrets.choice",
            "unrecorded nondeterminism random.Random",
            "unrecorded I/O dependency aiohttp",
            "unrecorded operation open",
            "finally spanning await may run on suspension",
        }
        accepted = {
            r
            for r in project.replay_risks
            if r.split(": ", 1)[-1] in allowed or r.endswith(".write_bytes")
        }
        for r in sorted(accepted):
            print("Offline SDK only:", r, flush=True)
        project.errors = [r for r in project.errors if r not in accepted]
        project.replay_risks = [r for r in project.replay_risks if r not in accepted]
    for warning in project.realtime:
        if warning in project.warnings and warning not in project.runtime_guards:
            print("Warning:", warning, file=sys.stderr)
    fixture_source = ""
    if fixture is not None:
        if not (dev and simulate and target == "python" and engine == "sdk"):
            raise ValueError(
                "--fixture requires dev --simulate --target python --engine sdk"
            )
        from .fixture import load_fixture

        fixture_source = load_fixture(project, fixture)
    else:
        project.validate()
    if fixture is None and engine == "sdk" and project.replay_risks:
        raise ValueError("\n".join(project.replay_risks))
    sources = project.sources
    runtime = Path(__file__).with_name("runtime.py").read_text()
    runtime = (
        Path(__file__).with_name("action_protocol.py").read_text() + "\n" + runtime
    )
    overrides = {}
    reads = {}
    services = {}
    if (
        stdio_flags
        or stdio_unset
        or stdio_reads
        or stdio_action is not None
        or stdio_service is not None
    ):
        if not (dev and simulate and engine == "sdk" and not fixture_source):
            raise ValueError(
                "Local MCP flags require dev --simulate --engine sdk without fixtures"
            )
        for binding in stdio_reads:
            module, _, route = binding.partition(":")
            key, _, suffix = route.partition("/")
            if (
                module not in project.local_stdio
                or not re.fullmatch(r"[A-Z][A-Z0-9_]{0,95}", key)
                or key.startswith("LIVETXT_")
                or not re.fullmatch(r"[A-Za-z0-9_.~-]+(?:/[A-Za-z0-9_.~-]+)*", suffix)
                or any(x in (".", "..") for x in suffix.split("/"))
            ):
                raise ValueError("Expected --stdio-read MODULE:ORIGIN_ENV/exact/path")
            reads.setdefault(module, []).append((key, "/" + suffix))
        if stdio_service is not None:
            if stdio_action is not None:
                raise ValueError("Choose one of --stdio-action and --stdio-service")
            module, _, spec = stdio_service.partition(":")
            dependency, _, filename = spec.partition("=")
            adapter = Path(filename)
            if (
                module not in project.local_stdio
                or dependency == module
                or not all(part.isidentifier() for part in dependency.split("."))
                or dependency.replace(".", "/") + ".py"
                not in local_server_sources(project, module)
                or adapter.suffix != ".py"
                or not adapter.is_file()
                or adapter.stat().st_size > 16384
            ):
                raise ValueError(
                    "Expected --stdio-service CHILD:LOCAL_MODULE=adapter.py (up to 16 KiB)"
                )
            source = adapter.read_text(encoding="utf-8")
            try:
                compile(source, "<local service>", "exec")
            except SyntaxError as exc:
                raise ValueError("Invalid local service adapter") from exc
            services[module] = (dependency, source)
            reads.setdefault(module, [])
            print(
                f"Local simulation replaces {dependency} inside {module} with a caller-supplied service adapter",
                file=sys.stderr,
            )
        if stdio_action is not None:
            module, _, tool = stdio_action.partition(":")
            if module not in project.local_stdio or not re.fullmatch(
                r"[A-Za-z][a-zA-Z0-9_.-]{0,127}", tool
            ):
                raise ValueError("Expected local MCP module and public tool name")
            print(
                "Local action handler replaces the child implementation of",
                stdio_action,
                file=sys.stderr,
            )
        for entries, value in ((stdio_flags, "1"), (stdio_unset, None)):
            for entry in entries:
                module, _, key = entry.partition(":")
                if module not in project.local_stdio:
                    raise ValueError("Expected a declared local MCP module")
                if not re.fullmatch(
                    r"[A-Z][A-Z0-9]*_[A-Z0-9_]+", key
                ) or key.startswith(
                    ("PYTHON", "LIVETXT_", "LD_", "DYLD_", "SSL_", "OPENSSL_", "LC_")
                ):
                    raise ValueError(
                        "Expected an application flag name such as SHOP_READ_ONLY"
                    )
                flags = overrides.setdefault(module, {})
                if key in flags:
                    raise ValueError("Duplicate local MCP flag")
                flags[key] = value
        if overrides:
            print(
                "Local simulation uses explicit MCP child environment overrides for",
                ", ".join(overrides),
                file=sys.stderr,
            )
    if project.aiohttp_client:
        runtime = (
            Path(__file__).with_name("aiohttp_sdk.py").read_text() + "\n" + runtime
        )
    if project.requests_client:
        runtime = (
            Path(__file__).with_name("requests_sdk.py").read_text() + "\n" + runtime
        )
    if mcp_env is not None and (mcp_env != "caller" or not mcp_http):
        raise ValueError("--mcp-env caller requires --mcp-http MODULE")
    if mcp_http is not None:
        if (
            fixture_source
            or offline_sdk
            or stdio_action
            or services
            or reads
            or overrides
        ):
            raise ValueError(
                "--mcp-http cannot be combined with local MCP flags, fixtures or offline execution"
            )
        print(check_http_binding(project, mcp_http, mcp_env), file=sys.stderr)
        runtime = (
            f"MCP_HTTP_MODULE={mcp_http!r}\nMCP_CALLER_ENV={mcp_env == 'caller'!r}\n"
            + Path(__file__).with_name("mcp_http.py").read_text()
            + "\n"
            + runtime
        )
    elif project.local_stdio and not fixture_source:
        if not (dev and simulate and engine == "sdk"):
            raise ValueError(stdio_blocker(project))
        if offline_sdk:
            raise ValueError("--offline-sdk forbids starting a local MCP subprocess")
        if assets:
            raise ValueError("Isolated MCP simulation cannot share an asset directory")
        if reads:
            runtime = (
                Path(__file__).with_name("stdio_reads.py").read_text() + "\n" + runtime
            )
        runtime = (
            f"STDIO_SERVICES={services!r}\n"
            f"STDIO_READS={reads!r}\n"
            f"LOCAL_STDIO={sorted(project.local_stdio)!r}\n"
            f"STDIO_ACTION={stdio_action!r}\n"
            f"STDIO_OVERRIDES={overrides!r}\n"
            f"STDIO_FILES={local_server_sources(project)!r}\n" + runtime
        )
    if shared_append is not None:
        binding = bind_append(project, shared_append)
        runtime = f"SHARED_APPEND={binding!r}\n" + runtime
        print(
            f"Caller must commit collection_append events for {shared_append}",
            file=sys.stderr,
        )
    if problems := append_blockers(project, shared_append):
        raise ValueError("\n".join(problems))
    if session_sqlite:
        print(
            "SQLite is private to this conversation. No existing database is read or updated.",
            file=sys.stderr,
        )
        runtime = (
            f"SESSION_SQLITE={session_sqlite!r}\n"
            + Path(__file__).with_name("sqlite_session.py").read_text()
            + "\n"
            + runtime
        )
    if offline_sdk:
        runtime = "OFFLINE_SDK=True\n" + runtime
    if append_event:
        runtime = f"APPEND_EVENT={append_event!r}\n" + runtime
    if fixture_source:
        runtime = f"SDK_FIXTURE={fixture_source!r}\n" + runtime
    if project.workflows and engine == "portable":
        from .workflow_sources import bundle

        runtime = bundle() + runtime
    if target != "workers":
        adapter = Path(__file__).with_name("server.py").read_text()
        runtime = runtime.replace(
            "from workers import WorkerEntrypoint, Response, fetch", adapter
        )
        if engine == "sdk":
            runtime += "\n" + Path(__file__).with_name("native.py").read_text()
        runtime += "\nif __name__ == '__main__': serve()\n"
    if guard_io:
        if fixture_source:
            raise ValueError("--guard-io cannot be combined with fixtures")
        runtime = "GUARD_IO=True\n" + runtime
        if not assets:
            runtime = "SDK_ASSETS={}\n" + runtime
    if assets:
        if engine != "sdk" or target not in ("python", "cloudflare") or fixture_source:
            raise ValueError(
                "Assets require Python or Cloudflare SDK builds without fixtures"
            )
        runtime = f"SDK_ASSETS={read_assets(project, assets or [])!r}\n" + runtime
    if omit_voice_timers:
        if engine != "sdk" or fixture:
            raise ValueError("--omit-voice-timer requires an SDK build without fixtures")
        runtime = f"OMIT_VOICE_TIMERS={voice_timers(project, omit_voice_timers)!r}\n" + runtime
    if end_call == "close":
        runtime = "END_CALL_CLOSE = True\n" + runtime
    revision = hashlib.sha256(
        (
            runtime
            + repr(sources)
            + repr(project.files)
            + target
            + repr((dev, simulate, engine))
        ).encode()
    ).hexdigest()[:16]
    suffix = (
        "-" + target + "-" + engine
        if target in ("docker", "cloudflare", "aws-image")
        else "-python-sdk"
        if target == "python" and engine == "sdk"
        else "-python"
        if target == "python"
        else "-deps"
        if project.dependencies
        else ""
    )
    if not re.fullmatch("[a-z][a-z0-9-]{0,62}", name):
        raise ValueError("Invalid Worker name")
    root = Path.cwd() / ".livetxt" / (name + suffix + ("-dev" if dev else "-release"))
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    (root.parent / ".gitignore").write_text("*\n")
    config = dict(
        name=name,
        main="main.py",
        compatibility_date="2026-06-01",
        compatibility_flags=["python_workers", "disable_python_external_sdk"],
    )
    if dev and target == "workers":
        bindings = root / ".dev.vars"
        bindings.touch(mode=0o600, exist_ok=True)
        if not re.search(r"(?m)^LIVETXT_KEY\s*=", bindings.read_text()):
            with bindings.open("a") as stream:
                stream.write(f"\nLIVETXT_KEY={secrets.token_hex(32)}\n")
        if simulate:
            config["vars"] = {"SIMULATE": "1"}
    if project.dependencies:
        config["compatibility_flags"] = ["python_workers"]
        config["main"] = "src/main.py"
        (root / "src").mkdir(exist_ok=True)
        (root / "wrangler.jsonc").write_text(json.dumps(config))
        (root / "pyproject.toml").write_text(
            '[project]\nname="agent-bundle"\nversion="0.1.0"\nrequires-python=">=3.12"\ndependencies='
            + json.dumps(sorted(project.dependencies))
            + "\n"
        )
        subprocess.run(
            ["uvx", "--from", "workers-py==1.17.10", "pywrangler", "sync"],
            cwd=root,
            check=True,
        )
    elif target == "workers":
        (root / "wrangler.json").write_text(json.dumps(config))
    header = f"ENGINE = {engine!r}\nTARGET = {target!r}\nSIMULATION = {simulate!r}\nREVISION = {revision!r}\nDEV = {dev!r}\n"
    header += f"REALTIME_ID = {REALTIME_ID!r}\n"
    header += f"APP_ENV = {sorted(project.environment)!r}\n"
    header += f"REPLAY_RISKS = {project.replay_risks!r}\nPACKAGES = {project.packages!r}\nFILES = {project.files!r}\n"
    for mod, source in sources.items():
        header += (
            f"PROGRAMS[{mod!r}] = compile({source!r}, {project.files[mod]!r}, 'exec')\n"
        )
    (root / config["main"]).write_text("PROGRAMS = {}\n" + header + runtime)
    print(f"{name} {revision} | {len(sources)} Python source(s) | {root}", flush=True)
    return root


def explain_blockers(engine, diagnostics):
    """Group repeated locations without hiding distinct build failures."""
    grouped = {}
    for diagnostic in dict.fromkeys(diagnostics):
        match = re.match(r"^(.+?\.py:\d+): (.+)$", diagnostic)
        where, issue = match.groups() if match else ("", diagnostic)
        grouped.setdefault(issue, []).append(where)
    if grouped:
        print(f"{engine} blocked by {len(grouped)} distinct issues", file=sys.stderr)
    for issue, locations in grouped.items():
        example = f"{locations[0]}: " if locations[0] else ""
        extra = f" (+{len(locations) - 1} more locations)" if len(locations) > 1 else ""
        print(f"  {example}{issue}{extra}", file=sys.stderr)


def select_cloudflare(args):
    portable = Project(args.worker, text_model=args.text_model)
    if args.shared_append is not None:
        bind_append(portable, args.shared_append)
    if problems := append_blockers(portable, args.shared_append):
        raise ValueError("\n".join(problems))
    guard_io = getattr(args, "guard_io", False)
    guarded = getattr(args, "guard_realtime", False)
    incompatible = portable.media_requirements or (
        not guarded and portable.errors and portable.errors[0] in portable.realtime
    )
    if incompatible and not args.plan:
        raise ValueError(portable.errors[0])
    if args.plan:
        if args.shared_append:
            print(
                f"Caller must commit collection_append events for {args.shared_append}",
                file=sys.stderr,
            )
        for warning in portable.state_warnings:
            if (
                not args.shared_append
                or f"--shared-append {args.shared_append} " not in warning
            ):
                print("Warning:", warning, file=sys.stderr)
        for message in portable.replacements:
            print(message, file=sys.stderr)
        for warning in portable.realtime:
            if warning in portable.warnings:
                print("Warning:", warning, file=sys.stderr)
    mapping = getattr(args, "mcp_http", None)
    if (
        mapping is None
        and not guarded
        and not guard_io
        and not getattr(args, "omit_voice_timer", None)
        and not portable.errors
        and not portable.legacy_sse
        and not args.requirements
        and not args.append_event
        and not getattr(args, "session_sqlite", None)
        and not args.asset
        and not args.env
    ):
        args.target, args.engine = "workers", "portable"
        return "portable Workers compatibility checks passed"
    sdk = Project(
        args.worker,
        "cloudflare",
        "sdk",
        append_event=args.append_event,
        text_model=args.text_model,
        sdk_assets=bool(args.asset),
        session_sqlite=getattr(args, "session_sqlite", None),
        guard_realtime=guarded,
        guard_io=guard_io,
    )
    if getattr(args, "omit_voice_timer", None):
        voice_timers(sdk, args.omit_voice_timer)
    if args.plan:
        for warning in sdk.runtime_guards:
            print("Guard:", warning, file=sys.stderr)
    blockers = list(dict.fromkeys(sdk.errors + sdk.replay_risks))
    if mapping is not None:
        check_http_binding(sdk, mapping, getattr(args, "mcp_env", None))
    elif sdk.local_stdio:
        blockers.append(stdio_blocker(sdk))
    if args.plan and (incompatible or blockers):
        explain_blockers("Workers", portable.errors)
        explain_blockers("SDK container", blockers)
    if incompatible:
        raise ValueError(portable.errors[0])
    if mapping is not None:
        reason = check_http_binding(sdk, mapping, getattr(args, "mcp_env", None))
        if args.requirements:
            if not args.requirements.is_file():
                raise ValueError("Missing --requirements file")
            reason += " with explicit requirements"
    elif args.requirements:
        if not args.requirements.is_file():
            raise ValueError("Missing --requirements file")
        reason = "explicit requirements"
    elif getattr(args, "omit_voice_timer", None):
        reason = "explicit voice timer policy"
    elif guard_io:
        reason = "SDK runtime guards for dormant I/O"
    elif guarded:
        reason = "SDK guard for dormant realtime helpers"
    elif args.append_event:
        reason = "file append event policy"
    elif getattr(args, "session_sqlite", None):
        reason = "explicit conversation-private SQLite database"
    elif args.asset:
        reason = "explicit SDK assets"
    elif args.env:
        reason = "container environment"
    elif portable.legacy_sse:
        reason = "legacy MCP SSE endpoint"
    else:
        reason = portable.errors[0]
    if args.asset:
        read_assets(sdk, args.asset)
    if blockers:
        raise ValueError(f"Workers: {reason}. SDK container blocked: {blockers[0]}")
    args.target, args.engine = "cloudflare", "sdk"
    external = sdk.external - {
        "pydantic",
        "opentelemetry",
        "openai",
        "typing_extensions",
    }
    if sdk.mcp_client:
        external.discard("mcp")
    if external and not args.requirements:
        path = sdk.root / "requirements.txt"
        if not path.is_file() or path.is_symlink():
            raise ValueError(
                f"SDK container selected ({reason}). Supply --requirements for {', '.join(sorted(external))}"
            )
        # Never copy arbitrary pip options, indexes, URLs, local files or comments.
        pins = set()
        for line in path.read_text().splitlines():
            if not line.strip():
                continue
            pin = re.fullmatch(
                r"([a-zA-Z0-9][a-zA-Z0-9_.-]*)==[0-9][a-zA-Z0-9_.+-]*", line.strip()
            )
            if not pin:
                raise ValueError(
                    "Automatic requirements must contain only exact package==version pins. Review and supply --requirements explicitly."
                )
            pins.add(pin[1].lower().replace("-", "_"))
        if "pyyaml" in pins:
            pins.add("yaml")
        if "llama_index_core" in pins and all(
            path == "llama_index.core" or path.startswith("llama_index.core.")
            for path in sdk.external_paths
            if path.split(".")[0] == "llama_index"
        ):
            pins.add("llama_index")
        if not external <= pins:
            raise ValueError(
                "Cannot match import names to pins. Review and supply --requirements explicitly."
            )
        args.requirements = path
        reason += " (using pinned requirements.txt)"
    return reason


def main():
    if sys.argv[1:2] == ["relay"]:
        from .relay import main as relay_main

        return relay_main(sys.argv[2:])
    parser = argparse.ArgumentParser(
        epilog="Optional integration checks: livetxt relay --help"
    )
    parser.add_argument(
        "action", choices=["check", "test", "build", "dev", "deploy", "play"]
    )
    parser.add_argument("worker", type=Path)
    parser.add_argument("--name")
    parser.add_argument(
        "--end-call",
        choices=["refuse", "close"],
        default="refuse",
        help="Map LiveKit EndCallTool to text closure without room deletion (default: refuse).",
    )
    parser.add_argument(
        "--omit-voice-timer", action="append", default=[], metavar="MODULE:QUALNAME",
        help="SDK only. Cancel this specific voice-only asyncio.create_task timer before it runs. Repeatable.",
    )
    parser.add_argument(
        "--guard-io",
        action="store_true",
        help="SDK only. Guard dormant AWS and LiveKit API clients and reject undeclared file reads.",
    )
    parser.add_argument(
        "--guard-realtime",
        action="store_true",
        help="SDK only. Use an existing text path and refuse realtime helper activation at runtime.",
    )
    parser.add_argument(
        "--text-model",
        help="Replace simple inline LiveKit realtime LLMs in the generated bundle with a provider/model ID",
    )
    parser.add_argument(
        "--offline-sdk",
        action="store_true",
        help="Simulated local SDK only. Block socket connections and disk writes and journal IDs and clocks.",
    )
    parser.add_argument(
        "--append-event",
        help="Return appends to this filename as caller-owned events in SDK mode.",
    )
    parser.add_argument(
        "--asset",
        action="append",
        type=Path,
        default=[],
        help="Bundle a project .txt, .md, .yaml, .yml or .json file in an SDK build. Repeat per file.",
    )
    parser.add_argument(
        "--fixture",
        type=Path,
        help="Trusted local SDK integration fixture for dev --simulate only",
    )
    parser.add_argument(
        "--env",
        action="append",
        default=[],
        metavar="NAME",
        help="Forward a named application variable to Docker or Cloudflare Containers. Repeat for multiple names.",
    )
    parser.add_argument(
        "--image-uri",
        help="Private ECR image URI including tag for aws-image deployments",
    )
    parser.add_argument("--cases", type=Path)
    parser.add_argument(
        "--target",
        choices=["workers", "python", "aws", "docker", "cloudflare", "aws-image"],
    )
    parser.add_argument("--engine", choices=["portable", "sdk"])
    parser.add_argument(
        "--requirements",
        type=Path,
        help="Additional pip requirements for container targets",
    )
    parser.add_argument("--model", help="OpenAI-compatible local model ID for play")
    parser.add_argument("--model-port", type=int, default=18921)
    parser.add_argument("--port", type=int, default=8787)
    parser.add_argument(
        "--simulate", action="store_true", help="dev only: accept model_frames"
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Build without publishing. Container builds may download packages. Use --plan for selection only.",
    )
    parser.add_argument(
        "--plan",
        action="store_true",
        help="Explain automatic Cloudflare selection without building or deploying",
    )
    parser.add_argument(
        "--shared-append",
        metavar="MODULE.NAME",
        help="Emit write-only list appends for atomic persistence by the caller.",
    )
    parser.add_argument(
        "--stdio-flag",
        action="append",
        default=[],
        metavar="MODULE:NAME",
        help="Simulated SDK dev only. Set an application flag to 1 in one local MCP child.",
    )
    parser.add_argument(
        "--stdio-unset",
        action="append",
        default=[],
        metavar="MODULE:NAME",
        help="Simulated SDK dev only. Remove an application variable from one local MCP child.",
    )
    parser.add_argument(
        "--mcp-env",
        choices=["caller"],
        help="Discard child env overrides when the caller supplies equivalent configuration on the mapped MCP server.",
    )
    parser.add_argument(
        "--mcp-http",
        metavar="MODULE",
        help="Replace one Python MCP child with a caller-owned signed stateless Streamable HTTP service on the SDK engine.",
    )
    parser.add_argument(
        "--stdio-read",
        action="append",
        default=[],
        metavar="MODULE:ORIGIN_ENV/PATH",
        help="SDK simulation only. Journal one exact loopback HTTPX GET route for a local MCP child.",
    )
    parser.add_argument(
        "--stdio-service",
        metavar="CHILD:LOCAL_MODULE=adapter.py",
        help="SDK simulation only. Bind one local MCP dependency to a caller-provided signed action adapter.",
    )
    parser.add_argument(
        "--stdio-action",
        metavar="MODULE:TOOL",
        help="Simulated SDK dev only. Route one discovered MCP tool to a signed loopback action handler.",
    )
    parser.add_argument(
        "--session-sqlite",
        metavar="PATH",
        help="Replay an initially empty, conversation-private SDK database. Never opens a real database file.",
    )
    args = parser.parse_args()
    if args.session_sqlite is not None and args.action in ("play", "test"):
        parser.error("--session-sqlite requires check, build, dev or deploy")
    if (
        args.stdio_flag
        or args.stdio_unset
        or args.stdio_read
        or args.stdio_service is not None
        or args.stdio_action is not None
    ) and args.action != "dev":
        parser.error("Local MCP flags require dev --simulate --engine sdk")
    if args.shared_append is not None and args.action in ("play", "test"):
        parser.error("--shared-append requires check, build, dev or deploy")
    if args.text_model and (args.action == "play" or args.fixture):
        parser.error("--text-model is unavailable with play or fixtures")
    if args.guard_io and (args.action in ("test", "play") or args.fixture):
        parser.error(
            "--guard-io requires check, build, dev or deploy without a fixture"
        )
    if args.guard_realtime and (
        args.action in ("test", "play") or args.fixture or args.text_model
    ):
        parser.error(
            "--guard-realtime requires check, build, dev or deploy without a fixture or --text-model"
        )
    if args.end_call == "close":
        print(
            "EndCallTool closes text only. No call or room will be terminated.",
            file=sys.stderr,
        )
    automatic = args.action == "deploy" and args.target is None and args.engine is None
    if args.plan and not automatic:
        parser.error("--plan requires deploy without --target or --engine")
    if args.mcp_env and not args.mcp_http:
        parser.error("--mcp-env caller requires --mcp-http MODULE")
    if automatic:
        try:
            reason = select_cloudflare(args)
        except (ValueError, OSError, SyntaxError) as exc:
            parser.error(str(exc))
        print(f"Selected {args.target} / {args.engine}: {reason}", flush=True)
    if args.mcp_http is not None:
        if args.action in ("test", "play") or args.fixture or args.offline_sdk:
            parser.error(
                "--mcp-http requires check, build, dev or deploy without fixtures or offline execution"
            )
        args.target = args.target or "python"
        args.engine = args.engine or "sdk"
    if args.omit_voice_timer and (args.action in ("test", "play") or args.fixture or args.engine == "portable"):
        parser.error("--omit-voice-timer requires SDK check, build, dev or deploy without fixtures")
    if args.guard_realtime or args.guard_io or args.omit_voice_timer:
        args.target = args.target or "python"
        args.engine = args.engine or "sdk"
    args.target = args.target or "workers"
    args.engine = args.engine or "portable"
    dev = args.action == "dev"
    if args.offline_sdk and not dev:
        parser.error("--offline-sdk requires dev")
    if (
        args.append_event == ""
        or args.append_event
        and (
            args.engine != "sdk"
            or args.action in ("test", "play")
            or args.target not in ("python", "cloudflare")
            or (dev and args.target != "python")
        )
    ):
        parser.error(
            "--append-event requires the Python or Cloudflare SDK engine and local dev requires Python"
        )
    if args.asset and not (
        args.engine == "sdk"
        and (
            args.action in ("check", "build", "deploy")
            and args.target in ("python", "cloudflare")
            or args.action == "dev"
            and args.target == "python"
        )
    ):
        parser.error(
            "--asset requires SDK check, Python SDK dev/build or Cloudflare SDK build/deploy"
        )
    if args.fixture and not (
        dev and args.simulate and args.target == "python" and args.engine == "sdk"
    ):
        parser.error("--fixture requires dev --simulate --target python --engine sdk")
    if args.image_uri and (args.target != "aws-image" or args.action != "deploy"):
        parser.error("--image-uri is only for aws-image deploy")
    if args.target == "aws-image":
        if args.action in ("dev", "test"):
            parser.error(
                "Use --target docker for HTTP development or tests/lambda_image.py to run the Runtime API test"
            )
        if args.image_uri and not re.fullmatch(
            r"[0-9]{12}\.dkr\.ecr\.[a-z0-9-]+\.amazonaws\.com(?:\.cn)?/[a-z0-9][a-z0-9._/-]*:[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}",
            args.image_uri,
        ):
            parser.error("Expected a private ECR repository URI with an explicit tag")
        if (
            args.action == "deploy"
            and not args.dry_run
            and not (args.name and args.image_uri)
        ):
            parser.error("Existing image function --name and --image-uri required")
    if args.simulate and not dev or args.dry_run and args.action != "deploy":
        parser.error("--simulate requires dev and --dry-run requires deploy")
    name = args.name or "livetxt-" + re.sub("[^a-z0-9-]", "-", args.worker.stem.lower())
    if not args.name and len(name) > 63:
        name = name[:54] + "-" + hashlib.sha256(name.encode()).hexdigest()[:8]
    target = "python" if args.target == "aws" else args.target
    if args.env and (
        target not in ("docker", "cloudflare")
        or args.action in ("test", "play", "check")
    ):
        parser.error(
            "--env applies to Docker or Cloudflare container build, dev and deploy"
        )
    if any(
        not re.fullmatch("[A-Za-z_][A-Za-z0-9_]*", key)
        or key.startswith(("LIVETXT_", "__"))
        for key in args.env
    ):
        parser.error("--env expects an application variable name, never a value")
    if args.requirements:
        if not args.requirements.is_file():
            parser.error("Missing --requirements file")
        for number, line in enumerate(args.requirements.read_text().splitlines(), 1):
            spec = re.sub(r"^(?:-e|--editable(?:=|\s))\s*", "", line.strip())
            if (
                spec
                and not spec.startswith("#")
                and (
                    re.match(r"^(?:[./~]|[A-Za-z]:[\\/])", spec)
                    or re.search(r"(?:^|@\s*)file:", spec, re.I)
                    or ("://" not in spec and "/" in spec.split("#")[0].split(";")[0])
                    or spec.lower().endswith((".whl", ".tar.gz"))
                    and "://" not in spec
                )
                and not re.match(r"^(?:-[rc]|--(?:requirement|constraint))", spec)
            ):
                parser.error(
                    f"--requirements line {number} refers to a local path outside the packaged manifest"
                )
            include = re.match(
                r"^\s*(?:-[rc]|--(?:requirement|constraint)(?:=|\s))\s*(.+)", line
            )
            if include and not include[1].strip("'\"").startswith(
                ("https://", "http://")
            ):
                parser.error(
                    f"--requirements line {number} references another file. "
                    "Only one manifest is packaged. Supply a self-contained requirements file."
                )
    if args.requirements and target not in ("docker", "cloudflare", "aws-image"):
        parser.error("--requirements requires a container target")
    if target == "workers" and args.engine == "sdk":
        parser.error(
            "Real LiveKit SDK requires CPython. Use python, aws, docker or cloudflare"
        )
    try:
        if args.action == "play":
            from .playground import play

            play(args, name)
            return
        if args.model:
            parser.error("--model requires play")
        if args.action == "test":
            from .testing import run_cases

            if not args.cases:
                parser.error("test requires --cases path.json")
            run_cases(
                args.worker,
                args.target,
                args.cases,
                args.engine,
                args.requirements,
                text_model=args.text_model,
                end_call=args.end_call,
            )
            return
        if args.cases:
            parser.error("--cases requires test")
        if args.action == "check":
            project = Project(
                args.worker,
                target,
                args.engine,
                append_event=args.append_event,
                session_sqlite=args.session_sqlite,
                guard_realtime=args.guard_realtime,
                guard_io=args.guard_io,
                sdk_assets=bool(args.asset),
                text_model=args.text_model,
            )
            if args.asset:
                read_assets(project, args.asset)
            if args.omit_voice_timer:
                voice_timers(project, args.omit_voice_timer)
            if args.engine == "sdk":
                from .fixture import review_id

                fingerprint = review_id(project)
                project.errors.extend(
                    r for r in project.replay_risks if r not in project.errors
                )
            if args.shared_append is not None:
                bind_append(project, args.shared_append)
            if args.mcp_http is not None:
                project.warnings.append(
                    check_http_binding(project, args.mcp_http, args.mcp_env)
                )
            elif project.local_stdio:
                project.errors.append(stdio_blocker(project))
            project.errors.extend(append_blockers(project, args.shared_append))
            report = project.report()
            if args.shared_append is not None:
                report["shared_append"] = args.shared_append
            if target == "python" and args.engine == "sdk":
                report["review_id"] = fingerprint
            report["end_call"] = args.end_call
            report["engine"] = args.engine
            if args.engine == "sdk":
                report["state"] = "bounded SDK replay"
            print(json.dumps(report, indent=2))
            raise SystemExit(int(bool(project.errors)))
        if args.plan:
            return
        root = build(
            args.worker.resolve(),
            name,
            dev,
            args.simulate,
            target,
            args.engine,
            fixture=args.fixture,
            session_sqlite=args.session_sqlite,
            guard_realtime=args.guard_realtime,
            guard_io=args.guard_io,
            stdio_action=args.stdio_action,
            stdio_reads=args.stdio_read,
            stdio_service=args.stdio_service,
            mcp_http=args.mcp_http,
            mcp_env=args.mcp_env,
            stdio_flags=args.stdio_flag,
            stdio_unset=args.stdio_unset,
            end_call=args.end_call,
            omit_voice_timers=args.omit_voice_timer,
            offline_sdk=args.offline_sdk,
            text_model=args.text_model,
            assets=args.asset,
            shared_append=args.shared_append,
            append_event=args.append_event,
        )
    except (
        SyntaxError,
        ValueError,
        OSError,
        RuntimeError,
        subprocess.CalledProcessError,
    ) as exc:
        parser.error(str(exc))
    if target in ("docker", "cloudflare", "aws-image"):
        from .containers import container

        os.environ["X_LOCAL_EXPLORER"] = "false"
        binary = Path.cwd() / "node_modules/.bin/wrangler"
        wrangler = (
            [str(binary)]
            if binary.exists()
            else ["npx", "--yes", f"wrangler@{WRANGLER}"]
        )
        try:
            container(root, args, name, wrangler)
        except (ValueError, OSError, subprocess.CalledProcessError) as exc:
            parser.error(str(exc))
        return
    if target == "python":
        if dev:
            os.execv(
                sys.executable, [sys.executable, str(root / "main.py"), str(args.port)]
            )
        archive = root / "function.zip"
        with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as out:
            out.write(root / "main.py", "main.py")
        print(
            f"CPython artifact {archive} (external dependencies supplied by host)",
            flush=True,
        )
        if args.action == "deploy" and not args.dry_run:
            if args.target != "aws" or not args.name:
                parser.error(
                    "Use --target aws --name EXISTING_FUNCTION for Lambda or build for self-hosting"
                )
            os.execvp(
                "aws",
                [
                    "aws",
                    "lambda",
                    "update-function-code",
                    "--function-name",
                    args.name,
                    "--zip-file",
                    "fileb://" + str(archive),
                ],
            )
        return
    if args.action == "build":
        return
    binary = Path.cwd() / "node_modules/.bin/wrangler"
    command = (
        [str(binary)] if binary.exists() else ["npx", "--yes", f"wrangler@{WRANGLER}"]
    )
    if dev:
        command += [
            "dev",
            "--local",
            "--ip",
            "127.0.0.1",
            "--port",
            str(args.port),
            "--show-interactive-dev-session=false",
        ]
    else:
        command += ["deploy"]
        if args.dry_run:
            command += ["--dry-run", "--outdir", str(root.parent / (name + "-dist"))]
    os.environ["X_LOCAL_EXPLORER"] = "false"
    os.chdir(root)
    os.execvp(command[0], command)


if __name__ == "__main__":
    main()
