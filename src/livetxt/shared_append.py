"""Validate explicit write-only bindings without importing application code."""

import ast
import importlib.util


def bind_append(project, binding):
    module, sep, symbol = binding.rpartition(".")
    if not sep or not symbol.isidentifier() or module not in project.sources:
        raise ValueError("--shared-append requires a bundled module.NAME")
    count = 0
    declaration = None
    for name, source in project.sources.items():
        tree = ast.parse(source)
        modules = set()
        aliases = {symbol} if name == module else set()
        if name == module:
            for node in tree.body:
                if isinstance(node, (ast.Assign, ast.AnnAssign)):
                    targets = (
                        node.targets if isinstance(node, ast.Assign) else [node.target]
                    )
                    if (
                        len(targets) == 1
                        and isinstance(targets[0], ast.Name)
                        and targets[0].id == symbol
                        and isinstance(node.value, ast.List)
                        and not node.value.elts
                    ):
                        if declaration is not None:
                            raise ValueError(f"Multiple declarations of {binding}")
                        declaration = targets[0]
                        literal = node.value
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                modules.update(
                    a.asname or module for a in node.names if a.name == module
                )
            if isinstance(node, ast.ImportFrom):
                target = importlib.util.resolve_name(
                    "." * node.level + (node.module or ""), project.packages[name]
                )
                for a in node.names:
                    if ".".join(filter(None, [target, a.name])) == module:
                        modules.add(a.asname or a.name)
                if target == module:
                    for a in node.names:
                        if a.name == "*":
                            raise ValueError(
                                "Use explicit imports with --shared-append"
                            )
                        if a.name == symbol:
                            aliases.add(a.asname or a.name)

        def bound(node, aliases=aliases, modules=modules):
            return (isinstance(node, ast.Name) and node.id in aliases) or (
                isinstance(node, ast.Attribute)
                and node.attr == symbol
                and ast.unparse(node.value) in modules
            )

        allowed = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                obj = node.func.value
                if (
                    bound(obj)
                    and node.func.attr == "append"
                    and len(node.args) == 1
                    and not node.keywords
                    and not isinstance(node.args[0], ast.Starred)
                ):
                    allowed.add(obj)
                    count += 1
        for node in ast.walk(tree):
            if bound(node) and node is not declaration and node not in allowed:
                raise ValueError(
                    f"{project.files[name]}:{node.lineno}: {binding} must be write-only. "
                    "Only direct append(value) calls are supported."
                )
    if declaration is None or not count:
        raise ValueError(
            f"{binding} requires an empty module list and direct append calls"
        )
    # AST offsets are UTF-8 byte positions. Keep source filenames and line numbers.
    lines = project.sources[module].encode().splitlines(keepends=True)
    first, last = literal.lineno - 1, literal.end_lineno - 1
    lines[first : last + 1] = [
        lines[first][: literal.col_offset]
        + b"(__livetxt_append_sink__"
        + b"\n" * (last - first)
        + b")"
        + lines[last][literal.end_col_offset :]
    ]
    project.sources[module] = b"".join(lines).decode()
    return module, symbol
