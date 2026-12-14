"""Compare published tool inputs with Python declarations without imports."""

import ast

from .check import sources
from .policy import tool_name


def declaration(fn):
    name = tool_name(fn)
    for deco in fn.decorator_list:
        if isinstance(deco, ast.Call) and getattr(deco.func, "attr", "") == "tool":
            alias = next((kw.value for kw in deco.keywords if kw.arg == "name"), None)
            name = alias.value if isinstance(alias, ast.Constant) else fn.name
    return name


def simple_type(annotation):
    if isinstance(annotation, ast.Subscript):
        if ast.unparse(annotation.value).split(".")[-1] == "Annotated" and isinstance(
            annotation.slice, ast.Tuple
        ):
            return simple_type(annotation.slice.elts[0])
        annotation = annotation.value
    if not isinstance(annotation, ast.Name):
        return None
    return {
        "str": "string",
        "int": "integer",
        "float": "number",
        "bool": "boolean",
        "list": "array",
        "dict": "object",
    }.get(annotation.id)


def parameters(fn):
    args = fn.args
    positional = args.posonlyargs + args.args
    pairs = list(
        zip(positional, [None] * (len(positional) - len(args.defaults)) + args.defaults)
    )
    pairs.extend(zip(args.kwonlyargs, args.kw_defaults))
    for arg, default in pairs:
        hint = (
            ast.unparse(arg.annotation).split("[")[0].split(".")[-1]
            if arg.annotation
            else ""
        )
        if arg.arg not in {"self", "cls"} and hint not in {"RunContext", "Context"}:
            yield arg.arg, (default is None, simple_type(arg.annotation))


def published(document):
    if isinstance(document, dict):
        document = document.get("result", document)
    if isinstance(document, dict):
        document = document.get("tools")
    if not isinstance(document, list) or not document:
        raise ValueError("Expected a nonempty tools/list result or OpenAI tools array")
    seen = set()
    for entry in document:
        if isinstance(entry, dict):
            entry = entry.get("function", entry)
        if not isinstance(entry, dict):
            raise ValueError("Invalid tool descriptor")  # noqa: TRY004
        name = entry.get("name")
        schema = entry.get("inputSchema", entry.get("parameters"))
        if (
            not isinstance(name, str)
            or not name
            or name in seen
            or not isinstance(schema, dict)
        ):
            raise ValueError(
                "Expected unique named tools with inputSchema or parameters"
            )
        seen.add(name)
        props = schema.get("properties", {})
        required = schema.get("required", [])
        if (
            not isinstance(props, dict)
            or not isinstance(required, list)
            or not all(isinstance(x, str) for x in required)
            or schema.get("type", "object") != "object"
            or any(k in schema for k in ("$ref", "allOf", "oneOf", "anyOf"))
        ):
            raise ValueError(f"{name} needs a flat object input schema")
        yield name, props, set(required)


def compare_schema(worker, document):
    declarations = {}
    for path, tree in sources(worker):
        if isinstance(tree, ast.Module):
            for fn in ast.walk(tree):
                if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)) and (
                    name := declaration(fn)
                ):
                    declarations.setdefault(name, []).append((path, fn))
    for name, props, required in published(document):
        matches = declarations.get(name, [])
        path, fn = matches[0] if matches else (worker, None)
        problems = []
        if len(matches) != 1:
            problems.append(f"found {len(matches)} declarations, expected one")
        else:
            params = dict(parameters(fn))
            for key in sorted(required | props.keys() | params.keys()):
                if key not in props:
                    problems.append(f"{key} missing from properties")
                elif key not in params:
                    problems.append(f"{key} absent from signature")
                elif params[key][0] != (key in required):
                    problems.append(
                        f"{key} required only in "
                        + ("Python" if params[key][0] else "published schema")
                    )
                if key in params and isinstance(props.get(key), dict):
                    expected = params[key][1]
                    actual = props[key].get("type")
                    if expected and isinstance(actual, str) and actual != expected:
                        problems.append(
                            f"{key} is {expected} in Python and {actual} in the schema"
                        )
        if problems:
            yield {
                "file": path.relative_to(worker.parent).as_posix(),
                "line": fn.lineno if fn else 1,
                "code": "LT301",
                "message": f"{name}: " + ", ".join(problems),
                "fix": "Compare the published arguments with the Python tool. Supply all required inputs or align the schema and defaults.",
            }
