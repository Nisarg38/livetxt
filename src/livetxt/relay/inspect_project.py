"""Static inspection never executes application modules."""

import ast
import hashlib

from ..project import Project


def digest(data):
    return hashlib.sha256(data).hexdigest()


def scan(entry):
    project = Project(entry, "python").validate()
    fields = {}
    for name, source in project.sources.items():
        for cls in ast.walk(ast.parse(source)):
            if isinstance(cls, ast.ClassDef):
                attrs = {
                    a.target.id
                    for a in cls.body
                    if isinstance(a, ast.AnnAssign) and isinstance(a.target, ast.Name)
                }
                attrs.update(
                    a.attr
                    for a in ast.walk(cls)
                    if isinstance(a, ast.Attribute)
                    and isinstance(a.ctx, ast.Store)
                    and isinstance(a.value, ast.Name)
                    and a.value.id == "self"
                )
                if attrs:
                    fields[name + "." + cls.name] = sorted(attrs)
    facts = project.report()
    return {
        **{
            key: facts[key]
            for key in (
                "agents",
                "tasks",
                "tools",
                "warnings",
                "replay_risks",
                "modules",
            )
        },
        "fields": fields,
        "sources": {n: digest(s.encode()) for n, s in project.sources.items()},
    }


def inputs(project, rows):
    return {k: project[k] for k in ("agents", "tools", "tasks", "fields")} | {
        "turns": [
            [
                {
                    "tool": x.get("name"),
                    "arguments": {
                        k: type(v).__name__ for k, v in x.get("args", {}).items()
                    },
                }
                if isinstance(x, dict)
                else "reply"
                for x in r.get("model_frames", [])
            ]
            for r in rows
        ]
    }
