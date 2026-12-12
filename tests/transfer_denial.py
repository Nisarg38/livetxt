"""Default policy on the unchanged warm transfer example, without a live call."""

import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

import httpx
from corpus import scan
from text_score import CLI, ROOT, SCENARIOS, serve

with tempfile.TemporaryDirectory() as tmp:
    folder = Path(tmp)
    scan(Path(sys.argv[1]).read_bytes(), folder)
    (folder / "node_modules").symlink_to(ROOT / "node_modules")
    name = "warm-transfer/warm_transfer.py"
    bindings = dict(
        LIVEKIT_SIP_OUTBOUND_TRUNK="synthetic",
        LIVEKIT_SUPERVISOR_PHONE_NUMBER="+12025550125",
        LIVEKIT_SIP_NUMBER="+12025550126",
    )
    output = folder / ".livetxt" / "deny-dev"
    output.mkdir(parents=True)
    (output / ".dev.vars").write_text(
        "".join(f'{k}="{v}"\n' for k, v in bindings.items())
    )
    with patch.dict(os.environ, bindings, WRANGLER_SEND_METRICS="false"):
        os.environ.pop("LIVETXT_WARM_TRANSFER", None)
        for target, engine in [("python", "sdk"), ("workers", "portable")]:
            cmd = [
                CLI,
                "dev",
                folder / name,
                "--simulate",
                "--name",
                "deny",
                "--target",
                target,
                "--engine",
                engine,
            ]
            with serve(cmd, folder) as url:
                data = dict(
                    SCENARIOS[name][0][0]["request"], conversation="demo", id="1"
                )
                r = httpx.post(url + "/v1/run", json=data, timeout=90, trust_env=False)
                assert r.status_code == 409 and "state" not in r.json(), r.text
                print(engine, "denied transfer without state")
