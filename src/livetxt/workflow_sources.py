"""Build-time adapter for the Apache-2.0 LiveKit 1.8.11 workflow sources."""

import ast
from pathlib import Path


def bundle():
    # Resolve SDK-only relative imports against the request's text API.
    # Keep the upstream sources intact on disk and the generated bundle SDK-free.
    parts = ["WORKFLOW_PROGRAMS = {}"]
    for name in (
        "utils",
        "task_group",
        "name",
        "email_address",
        "phone_number",
        "address",
        "dob",
        "credit_card",
    ):
        file = Path(__file__).with_name("workflows") / (name + ".txt")
        tree = ast.parse(file.read_text())
        tree.body = [
            stmt
            for stmt in tree.body
            if not (
                isinstance(stmt, ast.ImportFrom)
                and (stmt.level or stmt.module == "pydantic")
            )
        ]
        source = ast.unparse(tree)
        parts.append(
            f"WORKFLOW_PROGRAMS[{name!r}] = compile({source!r}, 'workflows/{name}.py', 'exec')"
        )
    return "\n".join(parts) + "\n"
