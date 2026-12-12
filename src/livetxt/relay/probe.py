"""Disposable child for a single portable turn."""

import json
import os
import sys


def run():
    import offline

    offline.install()

    sys.path.insert(0, sys.argv.pop(1))
    import main as app

    key = os.environ.get("RELAY_STATE_KEY")
    if not key:
        raise SystemExit("Missing Relay signing key")
    app.LOCAL_KEY = key
    if sys.argv[1:] == ["--check-replay"]:
        # This disposable verification process deliberately exercises the
        # fallback even when checkpointing is possible. No SDK changes.
        class ReplayOnly(app.Snapshot):
            def save(self):
                raise app.NeedsReplay("Reference replay")

        app.Snapshot = ReplayOnly
    if len(sys.argv) == 1 or sys.argv[1:] == ["--check-replay"]:
        r = app.dispatch("/v1/run", "POST", {}, sys.stdin.read())
        print("RESULT " + json.dumps([r.status, json.loads(r.body)]))
        return


if __name__ == "__main__":
    run()
