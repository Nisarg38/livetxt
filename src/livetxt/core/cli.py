import argparse
import ast
import json
import os
import shutil
import subprocess
import tempfile
import tomllib
from pathlib import Path

from packaging.requirements import InvalidRequirement, Requirement
from packaging.utils import canonicalize_name

from .http import serve
from .policy import preflight


def dependencies(folder, needs_openai, sdk="1.9.2", *, metadata_only=False):
    requirements = folder / "requirements.txt"
    if not metadata_only and requirements.is_file():
        return requirements.read_text()
    project = folder / "pyproject.toml"
    lines = []
    if project.is_file():
        try:
            with project.open("rb") as file:
                config = tomllib.load(file)
            metadata = config.get("project", {})
            overrides = config.get("tool", {}).get("uv", {}).get("sources", {})
            sources = {canonicalize_name(name) for name in overrides}
            if "dependencies" in metadata.get("dynamic", []):
                raise ValueError(
                    "Dynamic dependencies require an adjacent requirements.txt"
                )
            declared = metadata.get("dependencies", [])
            if not isinstance(declared, list):
                raise ValueError("Expected a list of project dependencies")
            for raw in declared:
                if (
                    not isinstance(raw, str)
                    or len(raw.splitlines()) != 1
                    or "${" in raw
                ):
                    raise ValueError("Invalid project dependency")
                dep = Requirement(raw)
                name = canonicalize_name(dep.name)
                if dep.url or name in sources:
                    raise ValueError(
                        "Direct references and source overrides require an explicit requirements.txt"
                    )
                if name == "livekit-plugins-openai":
                    needs_openai = False
                lines.append(str(dep) + "\n")
        except (InvalidRequirement, tomllib.TOMLDecodeError, AttributeError, TypeError):
            raise ValueError("Invalid pyproject.toml or project dependencies") from None
    if needs_openai:
        lines.append(f"livekit-plugins-openai=={sdk}\n")
    return "".join(lines)


def package(
    worker,
    root,
    userdata_codec=None,
    *,
    text_policy=None,
    sdk="1.9.2",
    agent_factory=None,
):
    # Use a fresh allowlisted context so project secrets and old builds stay out.
    package = Path(__file__).parent
    app = root / "app"
    app.mkdir()
    from .check import package_parts, sources

    parts = package_parts(worker.parent)
    prefix = Path(*parts)
    project = worker.parent
    pending = [worker]
    if parts:
        # Keep the package layout for absolute and relative imports. Follow only
        # the worker's source graph, never recursively copy the project root.
        pending.extend(path for path, _ in sources(worker, include_voice=True))
        pending.append(worker.parent / "__init__.py")
        source_root = worker.parents[len(parts)]
        if (
            source_root.name == "src"
            and not any(
                (project / n).is_file() for n in ("pyproject.toml", "requirements.txt")
            )
            and (source_root.parent / "pyproject.toml").is_file()
        ):
            project = source_root.parent
    copied = set()
    needs_openai = bool(agent_factory)
    needs_testing = False
    while pending:
        file = pending.pop()
        if file in copied:
            continue
        copied.add(file)
        rel = prefix / file.relative_to(worker.parent)
        if any(
            p.startswith(".") or p in ("node_modules", "venv", "__pycache__")
            for p in rel.parts
        ):
            continue
        if file.suffix not in (".py", ".md") or not file.is_file():
            continue
        if file.resolve() != file:
            raise ValueError(f"Unsupported symlink {rel}")
        if file.suffix == ".py":
            for node in ast.walk(ast.parse(file.read_bytes())):
                names = []
                if isinstance(node, ast.Import):
                    names = [alias.name for alias in node.names]
                elif (
                    isinstance(node, ast.ImportFrom) and node.module and not node.level
                ):
                    names = [node.module]
                    if node.module in {"livekit.plugins", "livetxt.core"}:
                        names.extend(f"{node.module}.{a.name}" for a in node.names)
                if any(
                    n == "livekit.plugins.openai"
                    or n.startswith("livekit.plugins.openai.")
                    for n in names
                ):
                    needs_openai = True
                if "livetxt.core.factory" in names:
                    needs_openai = True
                if "livetxt.core.testing" in names:
                    needs_testing = True
                for name in names:
                    base = worker.parent / name.split(".")[0]
                    if base.is_dir() and base not in copied:
                        copied.add(base)
                        pending.extend(base.rglob("*.py"))
                    elif base.with_suffix(".py").is_file():
                        pending.append(base.with_suffix(".py"))
                if (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "glob"
                    and node.args
                    and isinstance(node.args[0], ast.Constant)
                    and node.args[0].value == "*.md"
                ):
                    pending.extend(file.parent.glob("*.md"))
                if (
                    isinstance(node, ast.Constant)
                    and isinstance(node.value, str)
                    and node.value.endswith(".md")
                    and Path(node.value).name == node.value
                ):
                    pending.append(file.parent / node.value)
        (app / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(file, app / rel)
    (root / "livetxt/core").mkdir(parents=True)
    for file in [
        package.parent / "__init__.py",
        package.parent / "selection.py",
        package / "__init__.py",
        package / "runner.py",
        package / "factory.py",
        *([package / "testing.py"] if needs_testing else []),
        package / "state.py",
        package / "compat.py",
        package / "api.py",
        package / "policy.py",
        package / "pool.py",
        package / "check.py",
        package / "http.py",
    ]:
        shutil.copyfile(file, root / file.relative_to(package.parent.parent))
    if userdata_codec is not None:
        shutil.copyfile(userdata_codec, root / "app" / ".livetxt-userdata.py")
    if text_policy:
        shutil.copyfile(text_policy, root / "app" / ".livetxt-policy.json")
    (root / "requirements.txt").write_text(
        f"livekit-agents=={sdk}\npython-dotenv\nuvicorn>=0.30\n"
        + dependencies(
            project, needs_openai, sdk, metadata_only=project != worker.parent
        )
    )
    (root / "Dockerfile").write_text(
        f"""FROM python:3.12-slim-trixie
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1
RUN pip install --no-cache-dir --disable-pip-version-check livekit-agents=={sdk}
ENV PYTHONPATH=/opt
WORKDIR /opt
COPY requirements.txt .
RUN pip install --no-cache-dir --disable-pip-version-check -r requirements.txt && pip check
COPY --chown=65534:65534 livetxt livetxt
COPY --chown=65534:65534 app app
USER 65534:65534
EXPOSE 8080
"""
        + "CMD "
        + json.dumps(
            [
                "python",
                "-c",
                "from livetxt.core.http import serve; serve("
                + repr((Path("app") / prefix / worker.name).as_posix())
                + ",8080,False"
                + (
                    ",userdata_codec='app/.livetxt-userdata.py'"
                    if userdata_codec is not None
                    else ""
                )
                + (f",agent_factory={agent_factory!r}" if agent_factory else "")
                + (",text_policy='app/.livetxt-policy.json'" if text_policy else "")
                + ")",
            ]
        )
        + "\n"
    )
    (root / "edge.js").write_text(EDGE)
    config = dict(
        name="livetxt",
        main="edge.js",
        compatibility_date="2026-06-01",
        containers=[
            dict(
                class_name="LiveTxt",
                scheduling_policy="durable_object",
                images={"base": {"dockerfile": "./Dockerfile"}},
            )
        ],
        durable_objects=dict(bindings=[dict(name="RUNTIME", class_name="LiveTxt")]),
        migrations=[dict(tag="v1", new_sqlite_classes=["LiveTxt"])],
    )
    (root / "wrangler.jsonc").write_text(json.dumps(config))


def main():
    parser = argparse.ArgumentParser(
        description="Run an unchanged LiveKit worker as a roomless text API"
    )
    parser.add_argument(
        "command",
        choices=["dev", "deploy", "package", "check", "doctor", "scaffold", "fix"],
    )
    parser.add_argument("worker", type=Path, nargs="?")
    parser.add_argument(
        "--probe-tools",
        action="store_true",
        help="doctor only, without a worker: send a synthetic tool test to your configured text model",
    )
    parser.add_argument("--out", type=Path)
    parser.add_argument(
        "--probe",
        action="store_true",
        help="doctor only: execute two cold turns in a trusted worker with local inference",
    )
    parser.add_argument(
        "--factory",
        help="start a named Agent or factory in this module. For scaffold, use module:factory",
    )
    parser.add_argument(
        "--from-worker",
        type=Path,
        help="scaffold from a worker or its imported Agent definition",
    )
    parser.add_argument(
        "--tool-schema",
        type=Path,
        help="check signatures against a published tools/list JSON file",
    )
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Generate Docker context only. Cloudflare always runs a dry run.",
    )
    parser.add_argument(
        "--userdata-codec",
        type=Path,
        help="Trusted Python file defining dump(data) and restore(data, saved)",
    )
    parser.add_argument("--target", choices=["docker", "cloudflare"], default="docker")
    parser.add_argument("--sdk", choices=["1.8.11", "1.9.2"], default="1.9.2")
    parser.add_argument("--tag", default="livetxt:local", help="Docker image tag")
    parser.add_argument("--text-policy", type=Path)
    parser.add_argument("--json", action="store_true")
    parser.add_argument(
        "--agent", choices=["codex", "claude", "prompt-only"], default="prompt-only"
    )
    parser.add_argument("--text-test", type=Path)
    parser.add_argument("--voice-test", type=Path)
    parser.add_argument(
        "--candidate",
        type=Path,
        help="Verify a separately prepared migration directory",
    )
    args = parser.parse_args()
    if args.probe_tools:
        if args.command != "doctor" or args.worker or args.probe or args.factory:
            parser.error("Run livetxt doctor --probe-tools without a worker")
        from .doctor import probe_tools

        return probe_tools(args.json)
    if not args.worker:
        parser.error("Specify the worker path")
    if args.probe and args.command != "doctor":
        parser.error("--probe requires doctor")
    if args.tool_schema and args.command != "check":
        parser.error("--tool-schema requires check")
    if args.from_worker and (args.command != "scaffold" or args.factory):
        parser.error("--from-worker requires scaffold without --factory")
    if args.factory is not None and args.command != "scaffold":
        if (
            args.command not in {"dev", "doctor", "package", "deploy"}
            or not args.factory.isidentifier()
            or args.factory.startswith("_")
        ):
            parser.error(
                "--factory expects a public name with dev, doctor, package or deploy"
            )
    if args.command == "scaffold":
        from .doctor import scaffold

        try:
            return scaffold(args.worker, args.factory, args.from_worker)
        except (ValueError, OSError, SyntaxError) as exc:
            parser.error(str(exc))
    if args.out is None:
        args.out = Path(".livetxt/review" if args.command == "fix" else ".livetxt/sdk")
    if not args.tag or args.tag.startswith("-"):
        parser.error("Invalid image tag")
    if args.userdata_codec is not None:
        if not args.userdata_codec.is_file():
            parser.error("Missing userdata codec")
        compile(args.userdata_codec.read_bytes().decode("utf8"), "<userdata>", "exec")
    worker = args.worker.resolve()
    if not worker.is_file():
        parser.error("Worker file not found")
    try:
        from .check import diagnose, load_policy, report

        policy = load_policy(args.text_policy)
        if args.command == "doctor":
            from .doctor import doctor

            return doctor(worker, args, policy)
        if args.command in {"check", "fix"}:
            results = diagnose(worker, policy, args.userdata_codec is not None)
            if args.tool_schema:
                from .contracts import compare_schema

                results.extend(
                    compare_schema(worker, json.loads(args.tool_schema.read_text()))
                )
            if args.command == "fix" and results:
                from .fix import fix

                return fix(args, worker, results)
            report(worker, results, args.json)
            if results:
                if not args.json:
                    import shlex

                    print(
                        "Inspect shared Agents and startup dependencies with",
                        shlex.join(["livetxt", "doctor", str(args.worker)]),
                    )
                raise SystemExit(1)
            return
        preflight(worker, policy=policy)
    except (ValueError, OSError, SyntaxError, subprocess.TimeoutExpired) as exc:
        parser.error(str(exc))
    if args.command == "dev":
        return serve(
            worker, args.port, True, args.userdata_codec, args.text_policy, args.factory
        )

    def generate(root):
        try:
            package(
                worker,
                root,
                args.userdata_codec,
                text_policy=args.text_policy,
                sdk=args.sdk,
                agent_factory=args.factory,
            )
        except ValueError as exc:
            parser.error(str(exc))

    if args.command == "package" or args.target == "docker":
        if args.out.exists():
            parser.error("Select a new --out directory")
        args.out.mkdir(parents=True)
        generate(args.out)
        print(f"Container context in {args.out}")
        if args.command == "deploy" and not args.dry_run:
            subprocess.run(
                [
                    "docker",
                    "build",
                    "--pull=false",
                    "-t",
                    args.tag,
                    str(args.out),
                ],
                check=True,
            )
        return
    wrangler = shutil.which("wrangler") or next(
        (
            str(p / "node_modules/.bin/wrangler")
            for p in (Path.cwd(), *Path(__file__).parents)
            if (p / "node_modules/.bin/wrangler").exists()
        ),
        None,
    )
    if not wrangler:
        parser.error("Install Wrangler 4.173.1 locally to check the Cloudflare bundle")
    with tempfile.TemporaryDirectory() as tmp:
        generate(Path(tmp))
        print(
            "SDK container plan + Wrangler edge dry run. No image build or upload.",
            flush=True,
        )
        subprocess.run(
            [wrangler, "deploy", "--dry-run", "--containers-rollout", "none"],
            cwd=tmp,
            check=True,
            env={**os.environ, "WRANGLER_SEND_METRICS": "false"},
        )


EDGE = """
import { DurableObject } from 'cloudflare:workers';
const keys = ["LIVETXT_KEY","LIVETXT_TOKEN","OPENAI_API_KEY","LIVEKIT_URL","LIVEKIT_API_KEY","LIVEKIT_API_SECRET"];
const reply = (value, status = 200) =>
  Response.json(value, {status, headers:{"Cache-Control":"no-store"}});
const fail = (status, error) => reply({error}, status);
export class LiveTxt extends DurableObject {
  async fetch(request) {
    const container = this.ctx.container;
    if (!container.running) {
      const env = Object.fromEntries(keys.filter(k => typeof this.env[k] === "string").map(k => [k,this.env[k]]));
      container.start({image:container.images.base, instance:"standard-1", enableInternet:true, env});
    }
    container.setInactivityTimeout(120000);
    const port = container.getTcpPort(8080);
    // Probe safe GETs only. Never retry a turn after forwarding it.
    const deadline = Date.now() + 30000;
    for (let backoff = 50; Date.now() < deadline; backoff = Math.min(1000,backoff*2)) {
      let ready = false;
      try {
        const health = await port.fetch("http://container/health",{signal:AbortSignal.timeout(2000)});
        ready = health.ok;
        await health.body?.cancel();
      } catch {}
      if (ready) {
        const url = new URL(request.url);
        return port.fetch(new Request("http://container"+url.pathname+url.search,request));
      }
      if (!container.running) break;
      await scheduler.wait(backoff);
    }
    return fail(503, "Container unavailable");
  }
}
export default {
  async fetch(request,env) {
    const path = new URL(request.url).pathname;
    if (path === "/health") return reply({runtime:"cloudflare-edge"});
    if (path !== "/v1/run") return fail(404, "Unknown route");
    if (request.method !== "POST") return fail(405, "POST required");
    const {LIVETXT_TOKEN: token, LIVETXT_KEY: key} = env;
    if (typeof token !== "string" || !token.trim() || typeof key !== "string" ||
        [...key].length < 32 || key === token) return fail(503, "Invalid runtime bindings");
    const encode = new TextEncoder();
    const actual = encode.encode(request.headers.get("Authorization") || "");
    const expected = encode.encode("Bearer " + env.LIVETXT_TOKEN);
    if (actual.length !== expected.length || !crypto.subtle.timingSafeEqual(actual,expected)) return fail(401, "Unauthorized");
    try {
      return await env.RUNTIME.getByName("sdk").fetch(request);
    } catch {
      return fail(503, "Turn outcome unknown. Retry with the same request ID.");
    }
  }
};
"""
