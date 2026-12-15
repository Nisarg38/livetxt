"""Keep the local server and the terminal client inside the same demo container."""

import subprocess
import sys
import time
import urllib.request

from livetxt.core.chat import main

if __name__ == "__main__":
    server = subprocess.Popen(
        [sys.executable, "-m", "livetxt.cli", "dev", "worker.py"]
    )
    try:
        deadline = time.monotonic() + 60
        while server.poll() is None and time.monotonic() < deadline:
            try:
                with urllib.request.urlopen("http://127.0.0.1:8080/health", timeout=1):
                    break
            except OSError:
                time.sleep(0.2)
        else:
            sys.exit("Demo server failed to start")
        if not sys.argv[1:]:
            print('Try "hello", "add 3", "account", then "balance". Type /quit to exit.')
        main(sys.argv[1:])
    finally:
        server.terminate()
        server.wait()
