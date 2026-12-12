"""Executable crash/retry and real loopback effect checks."""

import os
import json
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import httpx
from livetxt.testing import serve

ROOT = Path(__file__).resolve().parents[1]
CLI = str(Path(sys.executable).parent / "livetxt")


def exercise(target, engine="portable"):
    writes = []
    os.environ["LIVETXT_DEV_KEY"] = os.urandom(32).hex()

    class Ledger(BaseHTTPRequestHandler):
        def do_POST(self):
            record = (
                self.path,
                self.headers["Idempotency-Key"],
                json.loads(self.rfile.read(int(self.headers["Content-Length"]))),
            )
            writes.append(record)
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"committed":true}')

    with (
        tempfile.TemporaryDirectory() as temp,
        ThreadingHTTPServer(("127.0.0.1", 0), Ledger) as ledger,
    ):
        tmp = Path(temp)
        (tmp / "node_modules").symlink_to(ROOT / "node_modules")
        threading.Thread(target=ledger.serve_forever, daemon=True).start()
        source = (ROOT / "examples/approval/worker.py").read_text()
        fixture = tmp / "fixture.py"
        code = f"""import httpx
async def write(label):
    async with httpx.AsyncClient() as client:
        response=await client.post("http://127.0.0.1:{ledger.server_port}/"+label,json={{"value":1}})
        assert response.json()["committed"]
"""
        source = (
            source.replace("    session = ", "    await write('start')\n    session = ")
            .replace(
                "        quantity = await Quantity()",
                "        await write('reserve')\n        quantity = await Quantity()\n        await write('confirm')",
            )
            .replace(
                "        await self.session.say(f",
                "        await write('asked')\n        await self.session.say(f",
            )
        )
        fixture.write_text(code + source)
        steps = json.loads((ROOT / "examples/approval/turns.json").read_text())
        command = [
            CLI,
            "dev",
            fixture,
            "--simulate",
            "--target",
            target,
            "--engine",
            engine,
        ]
        state = None
        for index, step in enumerate(steps):
            with serve(command, tmp) as url:
                data = dict(step["request"], conversation="a", state=state)
                data.setdefault("id", str(index + 1))
                res = httpx.post(
                    url + "/v1/run", json=data, timeout=30, trust_env=False
                )
                assert res.status_code == 200, (index, res.text[:400])
                r = res.json()
                assert r["messages"] == step["expect"]["messages"]
                state = r["state"]
                if index == 3:
                    assert state["userdata"]["confirmed"] == 1
                if index == 4:
                    assert r["duplicate"]
        assert [w[0] for w in writes] == ["/start", "/reserve", "/asked", "/confirm"], (
            writes
        )
        assert len(set(w[1] for w in writes)) == 4 and all(w[1] for w in writes)
        print(target, "cold restarts passed", writes, flush=True)
        ledger.shutdown()


if __name__ == "__main__":
    exercise(*sys.argv[1:])
