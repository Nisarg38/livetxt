"""Reproduce the two reviewed prompt-only candidates from the pinned archive."""

import hashlib
import shutil
import sys
from pathlib import Path
from textwrap import indent

HERE = Path(__file__).resolve().parent
HASHES = {
    "frontdesk": "d51515944bc46b11d2a3ab8eafde90d375a5ab410499f5893e76ab33fdadf270",
    "data_capture_sim": "4535b391db184a5d4a3fb524974803016597e7b22b03800a67f636ff25ffe2e5",
}
VOICE = 'if os.getenv("LIVETXT_CHANNEL") != "text":\n'


def prepare(source, dst):
    for name, digest in HASHES.items():
        file = source / name / "agent.py"
        if hashlib.sha256(file.read_bytes()).hexdigest() != digest:
            raise ValueError("Use the pinned examples")
        root = dst / name
        root.mkdir(parents=True)
        s = file.read_text()
        desk = name == "frontdesk"
        if desk:
            s = s.replace(
                "import simulation\n", VOICE + "    import simulation\n"
            ).replace(
                "from ui_view import UIView", VOICE + "    from ui_view import UIView"
            )
            a = s.index("@dataclass\nclass Userdata")
            b = s.index("server = AgentServer()")
            f = "frontdesk_agent"
        else:
            s = "import os\n" + s
            a = s.index("class DataCaptureAgent")
            b = s.index("server = AgentServer()")
            f = "entrypoint"
        s = s[:a] + VOICE + indent(s[a:b], "    ") + s[b:]
        a = s.index("\n", s.index("async def " + f + "(")) + 1
        b = s.index('if __name__ == "__main__"')
        s = (
            s[:a]
            + """    if os.getenv("LIVETXT_CHANNEL") == "text":
        from text_flow import start
        await start(ctx)
    else:
"""
            + indent(s[a:b], "    ")
            + s[b:]
        )
        (root / "agent.py").write_text(s)
        shutil.copyfile(HERE / (name + ".py"), root / "text_flow.py")


if __name__ == "__main__":
    prepare(Path(sys.argv[1]), Path(sys.argv[2]))
