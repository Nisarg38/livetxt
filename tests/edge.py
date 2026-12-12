"""Run edge authorization and routing in workerd with a local Durable Object.

Only the Cloudflare-managed container is substituted. The backend is a genuine
authenticated Python release.
"""

from pathlib import Path
import json
import os
import secrets
import sys
import tempfile
import httpx
from livetxt.testing import serve
from livetxt.cli import build
from livetxt.containers import EDGE

ROOT = Path(__file__).resolve().parents[1]


def exercise():
    with tempfile.TemporaryDirectory() as folder:
        tmp = Path(folder)
        os.chdir(tmp)
        token = secrets.token_hex(32)
        key = secrets.token_hex(32)
        os.environ.update(
            LIVETXT_KEY=key, LIVETXT_TOKEN=token, WRANGLER_SEND_METRICS="false"
        )
        backend = build(ROOT / "worker.py", "edge-test", target="python")
        cmd = [sys.executable, "-c", "import sys,main; sys.argv.pop(1); main.serve()"]
        with serve(cmd, backend) as origin:
            # Only substitute the managed Container API at its boundary. Route
            # health probes and turn requests through real loopback HTTP.
            adapter = """const container = {
              running:true, setInactivityTimeout(){},
              getTcpPort(){return {fetch(input, init){
                const url = new URL(typeof input === "string" ? input : input.url);
                return fetch(new Request(ORIGIN + url.pathname, typeof input === "string" ? init : input));
              }}}
            };""".replace("ORIGIN", json.dumps(origin))
            assert "const container = this.ctx.container;" in EDGE
            (tmp / "edge.js").write_text(
                EDGE.replace("const container = this.ctx.container;", adapter)
            )
            (tmp / ".dev.vars").write_text(
                f"LIVETXT_KEY={key}\nLIVETXT_TOKEN={token}\n"
            )
            (tmp / "wrangler.jsonc").write_text(
                json.dumps(
                    dict(
                        name="edge-test",
                        main="edge.js",
                        compatibility_date="2026-06-01",
                        durable_objects=dict(
                            bindings=[dict(name="RUNTIME", class_name="LiveTxt")]
                        ),
                        migrations=[dict(tag="v1", new_sqlite_classes=["LiveTxt"])],
                    )
                )
            )
            with serve(
                [
                    ROOT / "node_modules/.bin/wrangler",
                    "dev",
                    "--local",
                    "--show-interactive-dev-session=false",
                ],
                tmp,
            ) as url:
                with httpx.Client(base_url=url, trust_env=False, timeout=30) as client:
                    req = dict(id="one", conversation="sample", input="add 3")
                    assert client.post("/v1/run", json=req).status_code == 401
                    headers = {"Authorization": "Bearer " + ("0" * len(token))}
                    assert (
                        client.post("/v1/run", json=req, headers=headers).status_code
                        == 401
                    )
                    headers["Authorization"] = "Bearer " + token
                    result = client.post("/v1/run", json=req, headers=headers)
                    assert result.status_code == 200, result.text[:180]
                    assert result.json()["messages"][-1] == "Result 3"
                    print("Local Durable Object authorization and forwarding passed")


if __name__ == "__main__":
    exercise()
