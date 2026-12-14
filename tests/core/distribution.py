"""Check the SDK release boundary on the artifacts built by python -m build."""

import sys
import tarfile
import tomllib
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / "src"
PACKAGE = SOURCE / "livetxt"


def check(folder):
    config = tomllib.loads((ROOT / "pyproject.toml").read_text())
    metadata = config["project"]
    version = metadata["version"]
    base = f"livetxt-{version}"
    expected = {
        path.relative_to(SOURCE).as_posix(): path.read_bytes()
        for path in (
            PACKAGE / "__init__.py",
            PACKAGE / "cli.py",
            PACKAGE / "selection.py",
            *(PACKAGE / "core").glob("*.py"),
        )
    }
    (wheel,) = folder.glob("*.whl")
    (archive,) = folder.glob("*.tar.gz")
    info = f"{base}.dist-info/"
    with zipfile.ZipFile(wheel) as z:
        files = [name for name in z.namelist() if not name.startswith(info)]
        if sorted(files) != sorted(expected):
            raise ValueError(f"Unexpected SDK wheel contents: {files}")
        for name, raw in expected.items():
            if z.read(name) != raw:
                raise ValueError(f"Stale wheel module: {name}")
        for name in metadata["license-files"]:
            if z.read(info + "licenses/" + name) != (ROOT / name).read_bytes():
                raise ValueError(f"License mismatch: {name}")
    with tarfile.open(archive) as tar:
        sources = [
            m.name for m in tar if m.isfile() and m.name.startswith(f"{base}/src/")
        ]
        if sorted(sources) != sorted(f"{base}/src/{name}" for name in expected):
            raise ValueError(f"Unexpected SDK source modules: {sources}")
        for name in [
            *config["tool"]["hatch"]["build"]["targets"]["sdist"][
                "force-include"
            ].values(),
            *("src/" + name for name in expected),
            *(
                p.relative_to(ROOT).as_posix()
                for p in (ROOT / "tests/core").glob("*.py")
            ),
            *(
                p.relative_to(ROOT).as_posix()
                for p in (ROOT / "tests/migration").glob("*.py")
            ),
            "tests/core/edge.cjs",
            "examples/local/worker.py",
            *metadata["license-files"],
        ]:
            if tar.extractfile(f"{base}/{name}").read() != (ROOT / name).read_bytes():
                raise ValueError(f"Source archive mismatch: {name}")
    print(
        f"{base}: {len(expected)} SDK files, {sum(map(len, expected.values()))} bytes"
    )


if __name__ == "__main__":
    check(Path(sys.argv[1] if len(sys.argv) > 1 else "dist"))
