"""Source-only compatibility checks. Never import the application."""

import ast
import json
from pathlib import Path

from .policy import REALTIME, VOICE, mixed_models, text_tree, tool_name, voice_model

TASK_FIX = "Move progress into typed session userdata. Return an Agent handoff and complete the flow in a later tool."
DATA_FIX = "Store JSON fields in typed userdata. Rebuild clients outside state or supply a trusted userdata codec."
VOICE_FIX = "Keep the voice path. Omit this tool with a text policy or guard live-room work by channel."


def load_policy(path):
    if not path:
        return {}
    obj = json.loads(Path(path).read_text())
    if not isinstance(obj, dict) or set(obj) - {"omit", "guidance", "escalate"}:
        raise ValueError("Text policy accepts only omit, guidance and escalate")
    omit = obj.get("omit", [])
    guidance = obj.get("guidance", "")
    if (
        not isinstance(omit, list)
        or any(not isinstance(k, str) or not k.strip() for k in omit)
        or len(set(omit)) != len(omit)
        or not isinstance(guidance, str)
    ):
        raise ValueError("Expected distinct tool IDs and string guidance")
    mapping = obj.get("escalate", {})
    if not isinstance(mapping, dict) or any(
        k not in omit
        or not k.isascii()
        or not k.isidentifier()
        or len(k) > 56
        or not isinstance(v, str)
        or not v.strip()
        for k, v in mapping.items()
    ):
        raise ValueError(
            "escalate maps omitted tool identifiers to nonempty destinations"
        )
    return {
        "omit": sorted(omit),
        "guidance": guidance,
        **({"escalate": mapping} if mapping else {}),
    }


def package_parts(root):
    """Return the ordinary Python package prefix without importing it."""
    package = []
    for folder in (root, *root.parents):
        if not (folder / "__init__.py").is_file():
            break
        package.insert(0, folder.name)
    return package


def sources(worker, *, include_voice=False):
    root = worker.parent
    # Resolve package-qualified imports without expanding the fix staging root.
    package = package_parts(root)
    queue = [worker]
    seen = set()
    while queue:
        path = queue.pop()
        if (
            path in seen
            or not path.is_file()
            or not path.resolve().is_relative_to(root)
        ):
            continue
        seen.add(path)
        try:
            tree = (
                ast.parse(path.read_bytes(), filename=str(path))
                if include_voice
                else text_tree(path)
            )
        except SyntaxError as exc:
            yield path, exc
            continue
        yield path, tree
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
                base = root
            elif isinstance(node, ast.ImportFrom):
                base = (
                    path.parents[node.level - 1]
                    if node.level and node.level <= len(path.parents)
                    else root
                )
                names = [
                    (node.module + "." if node.module else "") + a.name
                    for a in node.names
                ]
            else:
                continue
            for name in names:
                parent = base
                parts = name.split(".")
                if (
                    package
                    and not getattr(node, "level", 0)
                    and parts[: len(package)] == package
                ):
                    queue.append(root / "__init__.py")
                    parts = parts[len(package) :]
                for part in parts:
                    folder = parent / part
                    queue.extend([folder.with_suffix(".py"), folder / "__init__.py"])
                    parent = folder


def diagnose(worker, policy=None, codec=False):
    worker = Path(worker).resolve()
    results = []
    omit = set((policy or {}).get("omit", ()))
    declared = set()

    def add(node, code, detail, fix):
        results.append(
            dict(
                file=path.relative_to(worker.parent).as_posix(),
                line=node.lineno or 1,
                code=code,
                message=detail,
                fix=fix,
            )
        )

    modules = list(sources(worker))
    resources = {
        n.name
        for _, t in modules
        if isinstance(t, ast.Module)
        for n in t.body
        if isinstance(n, ast.ClassDef)
        and {"serialize", "from_bytes"}
        <= {m.name for m in n.body if isinstance(m, ast.FunctionDef)}
    }
    classes = {
        n.name
        for _, t in modules
        if isinstance(t, ast.Module)
        for n in t.body
        if isinstance(n, ast.ClassDef)
        and not n.decorator_list
        and (
            not n.bases
            or any(ast.unparse(b).split(".")[-1] == "Protocol" for b in n.bases)
        )
    }
    for path, tree in modules:
        if isinstance(tree, SyntaxError):
            add(tree, "LT001", tree.msg, "Correct Python syntax.")
            continue
        parents = {c: n for n in ast.walk(tree) for c in ast.iter_child_nodes(n)}
        aliases = {
            a.asname or a.name: a.name
            for n in ast.walk(tree)
            if isinstance(n, ast.ImportFrom)
            for a in n.names
        }

        def label(node):
            name = ast.unparse(
                node.value if isinstance(node, ast.Subscript) else node
            ).split(".")[-1]
            return aliases.get(name, name)

        agents = {"Agent"}
        for cls in tree.body:
            if isinstance(cls, ast.ClassDef) and any(
                label(b) in agents for b in cls.bases
            ):
                agents.add(cls.name)
                for stmt in ast.walk(cls):
                    if not isinstance(stmt, (ast.Assign, ast.AnnAssign)):
                        continue
                    v = stmt.value
                    if (
                        isinstance(
                            v,
                            (
                                ast.Dict,
                                ast.List,
                                ast.Set,
                                ast.DictComp,
                                ast.ListComp,
                                ast.SetComp,
                            ),
                        )
                        or isinstance(v, ast.Call)
                        and label(v.func)
                        in {"dict", "list", "set", "deque", "defaultdict"}
                    ):
                        for target in (
                            stmt.targets
                            if isinstance(stmt, ast.Assign)
                            else [stmt.target]
                        ):
                            if isinstance(target, ast.Attribute) and ast.unparse(
                                target
                            ).startswith("self._"):
                                add(
                                    target,
                                    "LT103",
                                    f"Private agent state {target.attr} resets across cold turns",
                                    DATA_FIX,
                                )
        optional = mixed_models(tree)
        tasks = {
            n.name
            for n in tree.body
            if isinstance(n, ast.ClassDef)
            and any(
                label(b.value if isinstance(b, ast.Subscript) else b) == "AgentTask"
                for b in n.bases
            )
        }
        plain = classes
        assigned = {}
        for n in ast.walk(tree):
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and tool_name(n):
                declared.add(tool_name(n))
            if isinstance(n, ast.Assign) and isinstance(n.value, ast.Call):
                for t in n.targets:
                    assigned[ast.unparse(t)] = label(n.value.func)

        def kind(value):
            return (
                label(value.func)
                if isinstance(value, ast.Call)
                else assigned.get(ast.unparse(value))
            )

        data_types = {
            kind(k.value)
            for n in ast.walk(tree)
            if isinstance(n, ast.Call)
            for k in n.keywords
            if k.arg == "userdata"
        }

        def owner(node):
            while node in parents:
                node = parents[node]
                if isinstance(
                    node, (ast.FunctionDef, ast.AsyncFunctionDef)
                ) and tool_name(node):
                    return tool_name(node)

        opaque_types = (
            plain
            | {
                "Client",
                "Connection",
                "JobContext",
                "object",
                "AgentSession",
                "Lock",
            }
        ) - resources
        for n in ast.walk(tree):
            tool = owner(n)
            if tool in omit:
                continue
            if (
                not codec
                and isinstance(n, ast.Assign)
                and any(
                    isinstance(t, ast.Attribute) and t.attr == "userdata"
                    for t in n.targets
                )
            ):
                assigned_type = kind(n.value)
                if assigned_type in opaque_types:
                    add(
                        n,
                        "LT102",
                        f"Opaque session userdata ({assigned_type})",
                        DATA_FIX,
                    )
            if isinstance(n, ast.Await):
                obj = n.value
                name = (
                    label(obj.func)
                    if isinstance(obj, ast.Call)
                    else assigned.get(ast.unparse(obj), "")
                )
                if (
                    name in tasks
                    or name == "TaskGroup"
                    or (
                        name.endswith("Task")
                        and name not in VOICE
                        and name != "create_task"
                    )
                ):
                    add(
                        n,
                        "LT101",
                        f"Awaiting {name} may suspend across messages",
                        TASK_FIX,
                    )
            if isinstance(n, ast.AnnAssign) and not codec:
                cls = parents[n]
                if isinstance(cls, ast.ClassDef) and (
                    cls.name in data_types
                    or cls.name.lower().endswith(("userdata", "sessiondata"))
                    or cls.name in assigned.values()
                    and any(
                        ast.unparse(d).startswith("dataclass")
                        for d in cls.decorator_list
                    )
                ):
                    names = {
                        label(a)
                        for a in ast.walk(n.annotation)
                        if isinstance(a, (ast.Name, ast.Attribute))
                    }
                    opaque = names.intersection(opaque_types)
                    if opaque:
                        add(
                            n,
                            "LT102",
                            "Opaque userdata field "
                            + ast.unparse(n.target)
                            + " ("
                            + ", ".join(sorted(opaque))
                            + ")",
                            DATA_FIX,
                        )
            if not isinstance(n, ast.Call):
                continue
            op = label(n.func)
            if (
                op in VOICE
                or op in {"BackgroundAudioPlayer", "perform_rpc", "remove_participant"}
                or op == "start"
                and any(
                    k.arg == "record"
                    and not (
                        isinstance(k.value, ast.Constant) and k.value.value is False
                    )
                    for k in n.keywords
                )
            ):
                add(
                    n,
                    "LT201",
                    f"{op} requires live media" + (f" in tool {tool}" if tool else ""),
                    VOICE_FIX,
                )
            if n not in optional and (
                op in REALTIME
                or any(
                    k.arg == "llm"
                    and isinstance(k.value, ast.Constant)
                    and isinstance(k.value.value, str)
                    and voice_model(k.value.value)
                    for k in n.keywords
                )
            ):
                add(
                    n,
                    "LT202",
                    "Voice-only model",
                    "Select a text LLM in the text channel. Keep realtime on voice.",
                )
            if not codec:
                for k in n.keywords:
                    if k.arg == "userdata":
                        data_kind = kind(k.value)
                        if data_kind in opaque_types:
                            add(
                                k,
                                "LT102",
                                f"Opaque session userdata ({data_kind})",
                                DATA_FIX,
                            )
    for missing in sorted(omit - declared):
        results.append(
            dict(
                file=worker.name,
                line=1,
                code="LT203",
                message=f"Unknown omitted tool {missing}",
                fix="Use the declared function tool ID.",
            )
        )
    return sorted(
        results, key=lambda row: (row["file"], row["line"], row["code"], row["message"])
    )


def report(worker, results, as_json):
    if as_json:
        print(
            json.dumps(
                dict(
                    version=1, worker=worker.name, ok=not results, diagnostics=results
                ),
                sort_keys=True,
            )
        )
    else:
        for r in results:
            print("{file}:{line} [{code}] {message}\n  {fix}".format(**r))
        print(f"{len(results)} blocker(s)" if results else "No static blockers found")
