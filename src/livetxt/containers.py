"""Container artifacts use an allowlisted build context, never the project directory."""

import json
import os
import re
import subprocess
import signal
import sys

EDGE = """
import { DurableObject } from 'cloudflare:workers';
const keys = ["LIVETXT_MCP_RECEIPT_URL","LIVETXT_SESSION_KEY","LIVETXT_ACTION_KEY","LIVETXT_SETUP_URL","LIVETXT_EVENT_URL","LIVETXT_ACTION_URL","LIVETXT_ACTION_URLS","LIVETXT_MCP_URL","LIVETXT_MCP_PROGRESS","LIVETXT_WARM_TRANSFER",
              "LIVETXT_KEY","LIVETXT_TOKEN","OPENAI_API_KEY","LIVETXT_BASE_URL",
              "LIVETXT_PROVIDER_KEY","LIVETXT_MODEL","LIVEKIT_URL","LIVEKIT_API_KEY","LIVEKIT_API_SECRET"];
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
    return new Response("Container unavailable",{status:503});
  }
}
export default {
  async fetch(request,env) {
    const path = new URL(request.url).pathname;
    if (path === "/health") return Response.json({runtime:"cloudflare-edge"});
    if (!["/v1/run","/v1/sms","/v1/whatsapp","/v1/webhook","/v1/stream"].includes(path)) return new Response("Not found",{status:404});
    if (request.method !== "POST") return new Response("POST required",{status:405});
    if (!env.LIVETXT_TOKEN || !env.LIVETXT_KEY) return new Response("Missing bindings",{status:503});
    const encode = new TextEncoder();
    const actual = encode.encode(request.headers.get("Authorization") || "");
    const expected = encode.encode("Bearer " + env.LIVETXT_TOKEN);
    if (actual.length !== expected.length || !crypto.subtle.timingSafeEqual(actual,expected)) return new Response("Unauthorized",{status:401});
    const instance=env.RUNTIME.getByName("pool-"+Math.floor(Math.random()*2));
    return instance.fetch(request);
  }
};
"""


def local_edge(root, args, name, wrangler):
    """Run a local Docker backend through a real loopback-only workerd proxy."""
    from .testing import serve

    print(
        "Local Cloudflare development uses workerd + Docker. Container scheduling is not emulated.",
        flush=True,
    )
    command = [
        sys.executable,
        "-m",
        "livetxt.cli",
        "dev",
        str(args.worker.resolve()),
        "--target",
        "docker",
        "--engine",
        args.engine,
        "--name",
        name,
    ]
    for timer in getattr(args, "omit_voice_timer", ()):
        command.extend(["--omit-voice-timer", timer])
    if getattr(args, "end_call", "refuse") == "close":
        command.extend(["--end-call", "close"])
    if getattr(args, "guard_io", False):
        command.append("--guard-io")
    if args.guard_realtime:
        command.append("--guard-realtime")
    if args.mcp_http:
        command.extend(["--mcp-http", args.mcp_http])
        if getattr(args, "mcp_env", None):
            command.extend(["--mcp-env", args.mcp_env])
    for key in args.env:
        command.extend(["--env", key])
    if args.simulate:
        command.append("--simulate")
    if args.requirements:
        command.extend(["--requirements", str(args.requirements.resolve())])

    def terminate(*_):
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, terminate)
    with serve(command, root) as backend:
        (root / "local.js").write_text(
            """
export default {
  fetch(request) {
    const url = new URL(request.url);
    return fetch(new Request(BACKEND + url.pathname + url.search, request), {redirect:"manual"});
  }
};
""".replace("BACKEND", json.dumps(backend))
        )
        config = dict(name=name, main="local.js", compatibility_date="2026-06-01")
        (root / "wrangler.jsonc").write_text(json.dumps(config))
        cmd = wrangler + [
            "dev",
            "--local",
            "--ip",
            "127.0.0.1",
            "--port",
            str(args.port),
            "--show-interactive-dev-session=false",
        ]
        with subprocess.Popen(cmd, cwd=root) as proc:
            try:
                raise SystemExit(proc.wait())
            finally:
                if proc.poll() is None:
                    proc.terminate()


def container(root, args, name, wrangler):
    dev = args.action == "dev"
    if dev and args.target == "cloudflare":
        return local_edge(root, args, name, wrangler)
    dockerfile = """FROM python:3.12-slim-trixie
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1
"""
    if args.engine == "sdk":
        dockerfile += "RUN pip install --no-cache-dir --disable-pip-version-check livekit-agents==1.8.11\n"
        dockerfile += "RUN pip install --no-cache-dir livekit-plugins-openai==1.8.11 && pip check\n"
        from .project import Project

        project = Project(
            args.worker,
            args.target,
            "sdk",
            guard_io=getattr(args, "guard_io", False),
            guard_realtime=getattr(args, "guard_realtime", False),
            text_model=getattr(args, "text_model", None),
            sdk_assets=bool(getattr(args, "asset", None)),
            session_sqlite=getattr(args, "session_sqlite", None),
            append_event=getattr(args, "append_event", None),
        )
        if project.requests_client:
            dockerfile += (
                "RUN pip install --no-cache-dir requests==2.34.2 && pip check\n"
            )
        mcp_pin = "mcp==2.3.0"
        if getattr(args, "mcp_http", None):
            if args.requirements and re.search(
                r"(?im)^\s*mcp\s*==\s*1\.30\.0[ \t]*(?:#.*)?$",
                args.requirements.read_text(),
            ):
                mcp_pin = "mcp==1.30.0"
            dockerfile += f"RUN pip install --no-cache-dir {mcp_pin} && pip check\n"
    if args.requirements:
        # Only an explicitly supplied container dependency list goes into the context.
        (root / "requirements.txt").write_bytes(args.requirements.read_bytes())
        dockerfile += "COPY requirements.txt ./\nRUN pip install --no-cache-dir -r requirements.txt && pip check\n"
    if args.target == "cloudflare":
        # Wrangler builds linux/amd64 even on ARM. Never execute a foreign binary.
        wheels = " ".join(
            "--platform manylinux_2_" + str(v) + "_x86_64" for v in range(36, 16, -1)
        )
        wheels += " --platform manylinux2014_x86_64 --platform manylinux_2_5_x86_64 --platform manylinux1_x86_64"
        dockerfile = """FROM --platform=$BUILDPLATFORM python:3.12-slim-trixie AS builder
WORKDIR /app
"""
        if args.requirements:
            dockerfile += "COPY requirements.txt ./\n"
        deps = (
            " livekit-agents==1.8.11 livekit-plugins-openai==1.8.11"
            if args.engine == "sdk"
            else ""
        )
        if args.engine == "sdk":
            if project.requests_client:
                deps += " requests==2.34.2"
            if project.mcp_client:
                deps += " " + mcp_pin
        if args.requirements:
            deps += " -r requirements.txt"
        dockerfile += "RUN mkdir /wheels\n"
        if deps:
            dockerfile += (
                "RUN pip install --no-compile --no-cache-dir --disable-pip-version-check --only-binary=:all: --target /wheels "
                + wheels
                + deps
                + "\n"
            )
        dockerfile += """FROM python:3.12-slim-trixie
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1
COPY --from=builder /wheels /usr/local/lib/python3.12/site-packages/
"""
    dockerfile += """COPY --chmod=0444 main.py ./
USER 65534:65534
EXPOSE 8080
CMD ["python","main.py","8080"]
"""
    if args.target == "aws-image":
        dockerfile = (
            dockerfile.split("COPY --chmod=0444 main.py ./")[0]
            + """RUN pip install --no-cache-dir awslambdaric==4.2.3 && pip check
COPY --chmod=0444 main.py ./
USER 65534:65534
ENTRYPOINT ["python","-m","awslambdaric"]
CMD ["main.handler"]
"""
        )
    (root / "Dockerfile").write_text(dockerfile)
    (root / ".dockerignore").write_text(
        "*\n!main.py\n!Dockerfile\n"
        + ("!requirements.txt\n" if args.requirements else "")
    )
    if args.target == "cloudflare":
        (root / "edge.js").write_text(
            EDGE.replace(
                "const keys = [", "const keys = [..." + json.dumps(args.env) + ","
            )
        )
        config = dict(
            name=name,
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
        if args.action == "build":
            return
        os.chdir(root)
        cmd = wrangler + ["deploy"]
        if args.dry_run:
            print(
                "Container dry run builds with Docker and may download packages. "
                "Use deploy --plan for selection only.",
                flush=True,
            )
            cmd += ["--dry-run", "--outdir", str(root.parent / (name + "-edge-dist"))]
        os.execvp(cmd[0], cmd)
    image = f"{name}:" + ("dev" if dev else "release")
    if args.target == "aws-image":
        image = f"{name}:lambda"
    subprocess.run(["docker", "build", "-t", image, str(root)], check=True)
    print("Built", image, flush=True)
    if args.action == "build" or args.dry_run:
        return
    if args.target == "aws-image":
        subprocess.run(["docker", "tag", image, args.image_uri], check=True)
        subprocess.run(["docker", "push", args.image_uri], check=True)
        os.execvp(
            "aws",
            [
                "aws",
                "lambda",
                "update-function-code",
                "--function-name",
                args.name,
                "--image-uri",
                args.image_uri,
            ],
        )
    run = [
        "docker",
        "run",
        "--rm",
        "--init",
        "--read-only",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        "--tmpfs",
        "/tmp",
        "-p",
        f"127.0.0.1:{args.port}:8080",
    ]
    if not dev:
        run += ["--detach"]
        if not all(os.getenv(k) for k in ("LIVETXT_KEY", "LIVETXT_TOKEN")):
            raise ValueError(
                "Set LIVETXT_KEY and LIVETXT_TOKEN before starting a release container"
            )
    for key in (
        "LIVETXT_KEY",
        "LIVETXT_TOKEN",
        "LIVETXT_SESSION_KEY",
        "LIVETXT_MCP_RECEIPT_URL",
        "LIVETXT_ACTION_KEY",
        "LIVETXT_SETUP_URL",
        "LIVETXT_EVENT_URL",
        "LIVETXT_ACTION_URL",
        "LIVETXT_ACTION_URLS",
        "LIVETXT_MODEL",
        "OPENAI_API_KEY",
        "LIVETXT_BASE_URL",
        "LIVETXT_PROVIDER_KEY",
        "LIVEKIT_API_KEY",
        "LIVEKIT_API_SECRET",
        "LIVEKIT_URL",
    ):
        if key in os.environ and (
            not args.simulate
            or key
            in {
                "LIVETXT_SESSION_KEY",
                "LIVETXT_SETUP_URL",
                "LIVETXT_EVENT_URL",
                "LIVETXT_ACTION_URL",
                "LIVETXT_ACTION_URLS",
                "LIVETXT_ACTION_KEY",
                "LIVETXT_MCP_RECEIPT_URL",
            }
        ):
            run.extend(["--env", key])
    for key in args.env:
        if key not in os.environ:
            raise ValueError(f"Missing application variable {key}")
        run.extend(["--env", key])
    os.execvp("docker", run + [image])
