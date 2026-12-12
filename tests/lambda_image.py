"""Run the official Lambda runtime client in Docker against a loopback Runtime API."""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import threading, subprocess, queue, os, sys, secrets, json, time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CLI = Path(sys.executable).parent / "livetxt"


def exercise(real=False):
    name = "livetxt-lambda-" + secrets.token_hex(5)
    token = secrets.token_hex(32)
    tasks, results = queue.Queue(), queue.Queue()

    class Runtime(BaseHTTPRequestHandler):
        def do_GET(self):
            assert self.path.endswith("/runtime/invocation/next")
            task = tasks.get()
            if task is None:
                return
            request_id, event = task
            data = json.dumps(event).encode()
            self.send_response(200)
            self.send_header("Lambda-Runtime-Aws-Request-Id", request_id)
            self.send_header(
                "Lambda-Runtime-Deadline-Ms", str(int(time.time() * 1000) + 120000)
            )
            self.send_header(
                "Lambda-Runtime-Invoked-Function-Arn",
                "arn:aws:lambda:us-east-1:000000000000:function:local",
            )
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(202)
            self.end_headers()
            results.put((self.path, json.loads(body)))

    subprocess.run(
        [
            CLI,
            "deploy",
            "examples/shop/worker.py" if real else "worker.py",
            "--target",
            "aws-image",
            "--engine",
            "sdk",
            "--name",
            name,
            "--dry-run",
        ],
        cwd=ROOT,
        check=True,
    )
    with ThreadingHTTPServer(("127.0.0.1", 0), Runtime) as api:
        threading.Thread(target=api.serve_forever, daemon=True).start()
        env = dict(
            os.environ,
            AWS_LAMBDA_RUNTIME_API=f"127.0.0.1:{api.server_port}",
            LIVETXT_TOKEN=token,
            LIVETXT_KEY=secrets.token_hex(32),
        )
        cmd = [
            "docker",
            "run",
            "--rm",
            "--init",
            "--read-only",
            "--tmpfs",
            "/tmp",
            "--network",
            "host",
            "--cap-drop=ALL",
            "--name",
            name,
        ]
        for var in ("AWS_LAMBDA_RUNTIME_API", "LIVETXT_KEY", "LIVETXT_TOKEN"):
            cmd += ["-e", var]
        if real:
            env.update(
                LIVETXT_BASE_URL="http://127.0.0.1:18921/v1", LIVETXT_MODEL="qwen3"
            )
            cmd += ["-e", "LIVETXT_BASE_URL", "-e", "LIVETXT_MODEL"]
        proc = subprocess.Popen(cmd + [name + ":lambda"], env=env)
        try:
            state = None
            for i in range(4):
                request_id = str(i)
                event = dict(
                    rawPath="/v1/run",
                    requestContext={"http": {"method": "POST"}},
                    headers={"authorization": "Bearer " + token} if i else {},
                    body=json.dumps(
                        dict(
                            conversation="alpha",
                            id=str(min(i, 2)),
                            metadata={"store": "Corner Shop"},
                            input=(
                                "Start a new order"
                                if i <= 1
                                else "Add 3 units to my cart"
                            )
                            if real
                            else "add 3",
                            state=state,
                        )
                    ),
                )
                tasks.put((request_id, event))
                path, response = results.get(timeout=100)
                assert path.endswith("/" + request_id + "/response"), path
                if not i:
                    assert response["statusCode"] == 401
                    continue
                assert response["statusCode"] == 200, response
                data = json.loads(response["body"])
                state = data["state"]
                if real:
                    assert state["agent"] == "Ordering"
                    assert state["userdata"]["cart"]["quantity"] == (0 if i == 1 else 3)
                    assert [
                        e["name"] for e in data["events"] if e["type"] == "tool"
                    ] == {1: ["order"], 2: ["add"], 3: []}[i]
                else:
                    assert state["userdata"]["count"] == min(i, 2) * 3
                assert data["duplicate"] == (i == 3)
            print(
                "Lambda image passed authorization, two SDK turns and duplicate delivery"
            )
        finally:
            if proc.poll() is None:
                subprocess.run(["docker", "stop", "-t", "2", name], check=False)
            proc.wait(timeout=10)
            tasks.put(None)
            api.shutdown()
            subprocess.run(["docker", "image", "rm", name + ":lambda"], check=True)


if __name__ == "__main__":
    exercise("--real" in sys.argv)
