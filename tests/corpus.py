"""Audit the public SDK examples without importing or executing their code."""

import argparse
import ast
from collections import Counter
import hashlib
import io
import json
from pathlib import Path
import tarfile
import tempfile
from urllib.request import urlopen

from livetxt.project import Project

REVISION = "296f28b0198dea71211f9a5e5cb8187292ab896a"
URL = f"https://codeload.github.com/livekit/agents/tar.gz/{REVISION}"
SHA256 = "558a416d9eedbf2dc108882fac79c8314c89aececc517f6ea721b7b418b9159b"


def scan(content, root):
    if hashlib.sha256(content).hexdigest() != SHA256:
        raise ValueError("Unexpected upstream archive digest")
    with tarfile.open(fileobj=io.BytesIO(content), mode="r:gz") as tar:
        for entry in tar:
            path = Path(entry.name)
            if (
                not entry.isfile()
                or path.parts[:2] != (f"agents-{REVISION}", "examples")
                or ".." in path.parts
                or path.suffix not in (".py", ".txt", ".md")
            ):
                continue
            file = root.joinpath(*path.parts[2:])
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_bytes(tar.extractfile(entry).read())
    results = {}
    counts = Counter()
    failures = Counter()
    for path in sorted(root.rglob("*.py")):
        source = path.read_text()
        try:
            tree = ast.parse(source)
        except SyntaxError:
            counts["syntax_errors"] += 1
            continue
        counts["python_files"] += 1
        if not any(
            isinstance(n, ast.Call) and ast.unparse(n.func).split(".")[-1] == "run_app"
            for n in ast.walk(tree)
        ):
            continue
        counts["entrypoints"] += 1
        project = Project(path)
        media = sorted(project.media_requirements)
        counts["media_only" if media else "text_meaningful"] += 1
        errors = list(dict.fromkeys(project.errors))
        if not errors:
            for name, module in project.sources.items():
                compile(module, project.files[name], "exec")
            counts["compiled"] += 1
        for reason in set(e.split(": ", 1)[-1] for e in errors):
            failures[reason] += 1
        sdk = Project(path, "python", "sdk")
        sdk_errors = list(dict.fromkeys(sdk.errors + sdk.replay_risks))
        if not sdk_errors:
            for name, module in sdk.sources.items():
                compile(module, sdk.files[name], "exec")
            counts["sdk_compiled"] += 1
        results[path.relative_to(root).as_posix()] = dict(
            category="live media" if media else "text",
            requires=media,
            errors=errors,
            warnings=project.warnings,
            sdk_errors=sdk_errors,
            sdk_warnings=sdk.warnings,
        )
    return dict(
        revision=REVISION,
        scope="Static checks and Python compilation only. compiled counts portable Workers. sdk_compiled counts CPython SDK builds. No execution or host dependency checks.",
        counts=dict(counts),
        frequent_errors=sorted(failures.items(), key=lambda x: (-x[1], x[0]))[:12],
        results=results,
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--archive", type=Path)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as tmp:
        report = scan(
            args.archive.read_bytes()
            if args.archive
            else urlopen(URL, timeout=90).read(),
            Path(tmp),
        )
    if args.output:
        args.output.write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps(report["counts"]))
    for reason, count in report["frequent_errors"]:
        print(count, reason)
