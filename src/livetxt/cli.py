"""The default CLI has no dependency on the optional compatibility engines."""

import sys
from importlib.util import find_spec


def main():
    if sys.argv[1:2] == ["chat"]:
        from .core.chat import main as chat

        return chat(sys.argv[2:])
    if sys.argv[1:2] == ["legacy"]:
        if find_spec("livetxt.legacy_cli") is None:
            raise SystemExit(
                "Optional legacy engines require a source checkout. "
                "Run python -m pip install -e . from the repository root."
            )
        del sys.argv[1]
        from .legacy_cli import main as run
    else:
        from .core.cli import main as run
    run()


def __getattr__(name):
    # Existing imports of optional build helpers.
    if name.startswith("__") or find_spec("livetxt.legacy_cli") is None:
        raise AttributeError(name)
    from . import legacy_cli

    return getattr(legacy_cli, name)


if __name__ == "__main__":
    main()
