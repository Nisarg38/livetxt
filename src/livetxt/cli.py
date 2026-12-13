"""The default CLI has no dependency on the optional compatibility engines."""

import sys


def main():
    if sys.argv[1:2] == ["legacy"]:
        del sys.argv[1]
        from .legacy_cli import main as run
    else:
        from .core.cli import main as run
    run()


def __getattr__(name):
    # Existing imports of optional build helpers.
    from . import legacy_cli

    return getattr(legacy_cli, name)


if __name__ == "__main__":
    main()
