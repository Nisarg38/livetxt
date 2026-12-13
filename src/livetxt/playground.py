"""Optional local text client. Only the caller owns the conversation database."""

import argparse
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import sqlite3
from urllib.error import HTTPError
from urllib.request import Request, urlopen


def turn(database, endpoint, req):
    thread, request_id, route, text = (
        req[k] for k in ("thread", "id", "route", "input")
    )
    if not all(
        isinstance(x, str) and re.fullmatch("[a-zA-Z0-9-]{16,64}", x)
        for x in (thread, request_id)
    ):
        raise ValueError()
    if (
        route not in ("run", "sms", "whatsapp", "webhook")
        or not isinstance(text, str)
        or not 0 < len(text) <= 2000
    ):
        raise ValueError()
    with closing(sqlite3.connect(database, timeout=90)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("""CREATE TABLE IF NOT EXISTS turns(
        thread TEXT, id TEXT, route TEXT, input TEXT, result TEXT, state TEXT,
        PRIMARY KEY(thread,id))""")
        old = db.execute(
            "SELECT route,input,result FROM turns WHERE thread=? AND id=?",
            (thread, request_id),
        ).fetchone()
        if old:
            if old[:2] != (route, text):
                raise ValueError()
            return dict(json.loads(old[2]), duplicate=True)
        prior = db.execute(
            "SELECT route,state FROM turns WHERE thread=? ORDER BY rowid DESC LIMIT 1",
            (thread,),
        ).fetchone()
        if prior and prior[0] != route:
            raise ValueError()
        payload = dict(
            conversation=thread,
            id=request_id,
            state=json.loads(prior[1]) if prior else None,
        )
        if route in ("sms", "whatsapp"):
            payload.update(
                From="+12025550101", To="+12025550102", Body=text, MessageSid=request_id
            )
        else:
            payload["input"] = text
        request = Request(
            endpoint + "/v1/" + route,
            json.dumps(payload).encode(),
            {"Content-Type": "application/json"},
        )
        if token := os.getenv("LIVETXT_TOKEN"):
            request.add_header("Authorization", "Bearer " + token)
        with urlopen(request, timeout=90) as response:
            data = json.load(response)
        state = data["state"]
        result = dict(
            messages=data["messages"],
            agent=state["agent"],
            mode=state["mode"],
            version=state["version"],
            tools=[e["name"] for e in data["events"] if e["type"] == "tool"],
        )
        db.execute(
            "INSERT INTO turns VALUES(?,?,?,?,?,?)",
            (thread, request_id, route, text, json.dumps(result), json.dumps(state)),
        )
        return result


class Client(BaseHTTPRequestHandler):
    def respond(self, status, data):
        html = isinstance(data, bytes)
        body = data if html else json.dumps(data).encode()
        self.send_response(status)
        self.send_header(
            "Content-Type",
            ("text/html" if html else "application/json") + "; charset=utf-8",
        )
        self.send_header("Cache-Control", "no-store")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; frame-ancestors 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; base-uri 'none'",
        )
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/health":
            return self.respond(200, {"runtime": "playground"})
        if self.path != "/":
            return self.respond(404, {})
        self.respond(200, Path(__file__).with_name("playground.html").read_bytes())

    def do_POST(self):
        if (
            self.path != "/turn"
            or self.headers.get_content_type() != "application/json"
            or self.headers.get("X-LiveTxt") != "playground"
        ):
            return self.respond(403, {})
        try:
            n = int(self.headers.get("Content-Length", 0))
            if not 0 < n <= 16384:
                raise ValueError()
            result = turn(
                self.server.database,
                self.server.endpoint,
                json.loads(self.rfile.read(n)),
            )
            self.respond(200, result)
        except (KeyError, TypeError, ValueError):
            self.respond(400, {"error": "Invalid request or conflicting retry."})
        except HTTPError as exc:
            self.respond(
                exc.code,
                {"error": f"Agent returned HTTP {exc.code}. No state committed."},
            )
        except (OSError, sqlite3.Error):
            self.respond(503, {"error": "Local agent or database unavailable."})


def play(args, name):
    """Start a release runtime and a separate state-owning local client."""
    import signal
    import secrets
    import sys
    import tempfile
    from .cli import build, WRANGLER
    from .testing import serve

    if args.target not in ("workers", "python"):
        raise ValueError("play supports workers or python")
    if not args.model or not 0 < args.model_port < 65536:
        raise ValueError("play needs --model and a valid --model-port")
    if not re.fullmatch(r"[A-Za-z0-9._:/-]+", args.model):
        raise ValueError("Invalid model identifier")
    directory = Path.cwd()
    worker = args.worker.resolve()
    runtime = directory / ".livetxt"
    runtime.mkdir(mode=0o700, exist_ok=True)
    (runtime / ".gitignore").write_text("*\n")
    binary = directory / "node_modules/.bin/wrangler"
    config = dict(
        LIVETXT_KEY=secrets.token_hex(32),
        LIVETXT_TOKEN=secrets.token_hex(32),
        LIVETXT_BASE_URL=f"http://127.0.0.1:{args.model_port}/v1",
        LIVETXT_MODEL=args.model,
    )

    def exit_play(*args):
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, exit_play)
    with tempfile.TemporaryDirectory(dir=runtime) as scratch:
        try:
            os.chdir(scratch)
            root = build(
                worker,
                name,
                target=args.target,
                engine=args.engine,
                end_call=getattr(args, "end_call", "refuse"),
            )
        finally:
            os.chdir(directory)
        if args.target == "workers":
            (root / ".dev.vars").write_text(
                "".join(f"{key}={json.dumps(value)}\n" for key, value in config.items())
            )
            cmd = (
                [str(binary)]
                if binary.exists()
                else ["npx", "--yes", f"wrangler@{WRANGLER}"]
            )
            cmd += [
                "dev",
                "--local",
                "--ip",
                "127.0.0.1",
                "--show-interactive-dev-session=false",
            ]
        else:
            os.environ.update(config)
            cmd = [
                sys.executable,
                "-c",
                "import sys,main; sys.argv.pop(1); main.serve()",
            ]
        os.environ["LIVETXT_TOKEN"] = config["LIVETXT_TOKEN"]
        with serve(cmd, root) as endpoint:
            with ThreadingHTTPServer(("127.0.0.1", args.port), Client) as server:
                server.database = Path(scratch) / "client.sqlite"
                server.endpoint = endpoint
                print(f"Playground ready at http://127.0.0.1:{args.port}/", flush=True)
                server.serve_forever()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8793)
    parser.add_argument("--worker-port", type=int, default=8794)
    parser.add_argument(
        "--database", type=Path, default=Path(".livetxt/playground.sqlite")
    )
    args = parser.parse_args()
    os.umask(0o077)
    args.database.parent.mkdir(parents=True, exist_ok=True)
    with ThreadingHTTPServer(("127.0.0.1", args.port), Client) as server:
        server.database = args.database
        server.endpoint = f"http://127.0.0.1:{args.worker_port}"
        print("Ready on", server.server_address, flush=True)
        server.serve_forever()
