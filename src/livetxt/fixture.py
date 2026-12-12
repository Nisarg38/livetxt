"""Trusted integration fixtures for local, simulated SDK runs only."""

import ast
import hashlib
import json
from pathlib import Path


def review_id(project):
    inputs = [project.files, project.sources, project.errors, project.replay_risks]
    return hashlib.sha256(json.dumps(inputs, sort_keys=True).encode()).hexdigest()


def load_fixture(project, path):
    if project.media_requirements:
        raise ValueError(project.errors[0])
    source = Path(path).read_text()
    expected = review_id(project)
    tree = ast.parse(source)
    pins = [
        n.value.value
        for n in tree.body
        if isinstance(n, ast.Assign)
        and len(n.targets) == 1
        and isinstance(n.targets[0], ast.Name)
        and n.targets[0].id == "REVIEWED_SOURCE"
        and isinstance(n.value, ast.Constant)
    ]
    if pins != [expected]:
        raise ValueError(
            "Fixture source differs from the reviewed project. Review check diagnostics and fixture bindings before setting REVIEWED_SOURCE."
        )
    print(
        f"LOCAL SDK SIMULATION ONLY. Fixture accepts {len(project.errors)} preflight findings and {len(project.replay_risks)} replay risks. Release checks remain active.",
        flush=True,
    )
    return source
