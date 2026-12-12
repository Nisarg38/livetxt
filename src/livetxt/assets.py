"""Opt-in data files for SDK applications. No directory or wildcard discovery."""

import os
from pathlib import Path


def read_assets(project, paths):
    result = {}
    total = 0
    for path in paths:
        path = Path(os.path.abspath(path))
        try:
            relative = path.relative_to(project.root)
        except ValueError as exc:
            raise ValueError("Assets must be inside the agent project") from exc
        if any(
            part.startswith(".") for part in relative.parts
        ) or path.suffix.lower() not in {".txt", ".md", ".json", ".yaml", ".yml"}:
            raise ValueError("Expected a visible .txt, .md, .json, .yaml or .yml asset")
        current = project.root
        for part in relative.parts:
            current /= part
            if current.is_symlink():
                raise ValueError("Asset symlinks are not supported")
        if not path.is_file():
            raise ValueError(f"Missing asset file: {relative}")
        if relative.as_posix() in result:
            continue
        total += path.stat().st_size
        if total > 8_000_000:
            raise ValueError("SDK text assets exceed 8 MB")
        result[relative.as_posix()] = path.read_bytes().decode("utf-8")
    return dict(sorted(result.items()))
