"""Inspect local imports without importing or executing application code."""

import ast
from functools import cache
import importlib.util
import re
import sys
from pathlib import Path


REALTIME_ID = r"(?:^|/)(?:gpt-[^/]*realtime(?:-|$)|gpt-live(?:-|$)|gemini-(?:live-|[^/]*-live(?:-|$))|gemini-[^/]*-native-audio|(?:amazon\.)?nova(-2)?-sonic)"


@cache
def portable_exports():
    """Derive the public import paths from the request-local namespace declarations."""
    tree = ast.parse(Path(__file__).with_name("runtime.py").read_text())
    load = next(
        n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "load"
    )
    assignments = {
        n.targets[0].id: n.value
        for n in load.body
        if isinstance(n, ast.Assign) and isinstance(n.targets[0], ast.Name)
    }
    root = next(
        n.value
        for n in ast.walk(load)
        if isinstance(n, ast.keyword) and n.arg == "livekit"
    )
    exports = set()

    def visit(path, value):
        exports.add(path)
        if isinstance(value, ast.Name):
            value = assignments.get(value.id)
        if (
            isinstance(value, ast.Call)
            and isinstance(value.func, ast.Name)
            and value.func.id == "NS"
        ):
            for kw in value.keywords:
                visit(path + "." + kw.arg, kw.value)

    visit("livekit", root)
    return exports


def replace_expressions(source, replacements):
    raw = source.encode()
    lines = raw.splitlines(keepends=True)
    for node, value in reversed(
        sorted(replacements, key=lambda pair: (pair[0].lineno, pair[0].col_offset))
    ):
        start = sum(map(len, lines[: node.lineno - 1])) + node.col_offset
        end = sum(map(len, lines[: node.end_lineno - 1])) + node.end_col_offset
        raw = raw[:start] + value + raw[end:]
    return raw.decode()


class Project:
    def __init__(
        self,
        path,
        target="workers",
        engine="portable",
        *,
        append_event=None,
        text_model=None,
        guard_realtime=False,
        guard_io=False,
        sdk_assets=False,
        session_sqlite=None,
    ):
        if guard_realtime and (engine != "sdk" or text_model):
            raise ValueError(
                "--guard-realtime requires SDK execution without --text-model"
            )
        if guard_io and (
            engine != "sdk" or target not in ("cloudflare", "python", "docker")
        ):
            raise ValueError(
                "--guard-io requires a Python, Docker or Cloudflare SDK build"
            )
        self.guard_io = guard_io
        self.guard_realtime = guard_realtime
        if text_model is not None and (
            not re.fullmatch(r"[a-zA-Z0-9_.-]+/[a-zA-Z0-9_.:-]+", text_model)
            or re.search(REALTIME_ID, text_model, re.I)
        ):
            raise ValueError(
                "--text-model requires a text provider/model ID such as openai/gpt-4o-mini"
            )
        if session_sqlite is not None and (
            engine != "sdk"
            or not re.fullmatch(
                r"(?:[a-zA-Z0-9_-]+/)*[a-zA-Z0-9_-]+\.(db|sqlite|sqlite3)",
                session_sqlite,
            )
        ):
            raise ValueError(
                "--session-sqlite requires the SDK engine and a relative database filename"
            )
        self.session_sqlite = session_sqlite
        self.sdk_assets = sdk_assets and engine == "sdk"
        self.text_model = text_model
        self.replacements = []
        self.append_event = append_event
        if append_event:
            if engine != "sdk" or not re.fullmatch(
                r"[a-zA-Z0-9_-]+[.](?:csv|txt|jsonl)", append_event
            ):
                raise ValueError(
                    "--append-event requires a plain .csv, .txt or .jsonl filename and the SDK engine"
                )
        self.engine = engine
        self.entry = Path(path).resolve()
        root = self.entry.parent
        while (root / "__init__.py").exists():
            root = root.parent
        self.root = root
        self.target = target
        self.realtime = []
        self.state_warnings = []
        self.runtime_guards = []
        self.imported_appends = set()
        self.media_requirements = set()
        self.workflows = False
        self.legacy_sse = False
        self.mcp_client = False
        self.requests_client = False
        self.aiohttp_client = False
        self.local_stdio = set()
        self.stdio_import = False
        self.stdio_env = False
        self.stdio_launch_override = False
        self.dependencies = set()
        self.external = set()
        self.external_paths = set()
        self.environment = set()
        self.assets = []
        self.tasks = []
        self.replay_risks = []
        self.sources, self.packages, self.files = {}, {}, {}
        self.errors, self.warnings, self.agents, self.tools = [], [], [], []
        self.visit(
            "__main__", self.entry, ".".join(self.entry.parent.relative_to(root).parts)
        )

        if self.engine == "sdk" and self.stdio_import and not self.local_stdio:
            self.errors.append(
                "Raw MCP stdio requires a literal local Python server declaration"
            )
        self.errors[:0] = [r for r in self.realtime if r not in self.warnings]
        if text_model and not self.replacements and not self.realtime:
            self.errors.append(
                "--text-model found no supported inline realtime model to replace"
            )
        if self.media_requirements:
            self.errors.insert(
                0,
                "Live media required: "
                + ", ".join(sorted(self.media_requirements))
                + ". This entrypoint cannot run as stateless text.",
            )
        if self.tasks or self.workflows:
            self.errors.extend(self.replay_risks)
        else:
            self.warnings.extend(self.replay_risks)

    def location(self, name):
        base = self.root.joinpath(*name.split("."))
        for f in (base / "__init__.py", base.with_suffix(".py")):
            if f.is_file():
                if not f.resolve().is_relative_to(self.root):
                    raise ValueError(f"Local import escapes source root: {name}")
                return f

    def include(self, name, where, optional=False):
        if not name:
            return
        f = self.location(name)
        if f:
            parent = name.rpartition(".")[0]
            if parent:
                self.include(parent, where)
            self.visit(name, f, name if f.name == "__init__.py" else parent)
            return
        directory = self.root.joinpath(*name.split("."))
        if (
            directory.is_dir()
            and directory.resolve().is_relative_to(self.root)
            and name.split(".")[0] not in sys.stdlib_module_names
        ):
            parent = name.rpartition(".")[0]
            if parent:
                self.include(parent, where)
            self.sources.setdefault(name, "")
            self.packages[name] = name
            self.files[name] = name.replace(".", "/") + "/__init__.py"
            return
        if self.guard_io and name == "boto3":
            msg = f"{where}: boto3 access rejects this turn with HTTP 409. No AWS client is created."
            self.runtime_guards.append(msg)
            self.warnings.append(msg)
            return
        if optional and name not in ("urllib.request", "http.client"):
            return
        top = name.split(".")[0]
        if "." in name and (self.root / top / "__init__.py").is_file():
            self.errors.append(
                f"{where}: missing local module {name}. Check the project root and generated source files."
            )
            return
        if self.engine == "sdk" and name == "aiohttp":
            if not self.aiohttp_client:
                msg = f"{where}: SDK journals buffered aiohttp GET. JSON POST requires LIVETXT_ACTION_URL, a signed route in LIVETXT_ACTION_URLS or a signed pre-session LIVETXT_SETUP_URL. Other operations and redirects reject the turn."
                self.runtime_guards.append(msg)
                self.warnings.append(msg)
            self.aiohttp_client = True
            return
        if self.engine == "sdk" and name in ("requests", "requests.exceptions"):
            if not self.requests_client:
                msg = f"{where}: SDK journals Requests GET. JSON POST requires LIVETXT_ACTION_URL, a signed route in LIVETXT_ACTION_URLS or a signed pre-session LIVETXT_SETUP_URL. Other operations and redirects reject the turn."
                self.runtime_guards.append(msg)
                self.warnings.append(msg)
            self.requests_client = True
            return
        if self.session_sqlite and name == "sqlite3":
            return
        if top in (
            "sqlite3",
            "subprocess",
            "socket",
            "requests",
            "aiohttp",
            "boto3",
            "psycopg",
            "redis",
            "ftplib",
            "smtplib",
            "ctypes",
        ) or name in ("urllib.request", "http.client"):
            self.replay_risks.append(f"{where}: unrecorded I/O dependency {name}")
        if top in ("dotenv", "livekit", "httpx") or top in sys.stdlib_module_names:
            return
        if top == "pydantic" and self.target == "workers":
            self.dependencies.add("pydantic==2.10.6")
            return
        if self.append_event and name == "aiofiles":
            return
        self.external.add(top)
        self.external_paths.add(name)
        if self.target != "workers":
            self.warnings.append(
                f"{where}: install external dependency {top} on server"
            )
        else:
            self.errors.append(f"{where}: unsupported dependency {name}")

    def bundle_text(self, file, source, tree):
        # Restrict automatic inclusion to static, module-relative text resources.
        replacements = []
        resources = {
            a.asname or a.name
            for stmt in tree.body
            if isinstance(stmt, ast.ImportFrom) and stmt.module == "importlib.resources"
            for a in stmt.names
            if a.name == "files"
        }
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and len(node.args) == 1 and not node.keywords:
                func = ast.unparse(node.func)
                arg = node.args[0]
                single = (
                    func
                    in ("Path(__file__).with_name", "pathlib.Path(__file__).with_name")
                    and isinstance(arg, ast.Constant)
                    and isinstance(arg.value, str)
                    and Path(arg.value).name == arg.value
                    and arg.value.endswith((".txt", ".md"))
                )
                directory = None
                if func in resources:
                    if ast.unparse(arg) == "__package__":
                        directory = file.parent
                    elif (
                        isinstance(arg, ast.JoinedStr)
                        and len(arg.values) == 2
                        and ast.unparse(arg.values[0]) == "{__package__}"
                        and isinstance(arg.values[1], ast.Constant)
                    ):
                        suffix = arg.values[1].value
                        if suffix.startswith(".") and suffix[1:].isidentifier():
                            directory = file.parent / suffix[1:]
                if single or directory is not None:
                    if directory is not None and (
                        not directory.is_dir() or directory.is_symlink()
                    ):
                        self.errors.append(
                            f"{file.name}:{node.lineno}: unavailable resource directory"
                        )
                        continue
                    entries = {}
                    for asset in (
                        [file.parent / arg.value]
                        if single
                        else sorted(directory.iterdir())
                    ):
                        if asset.suffix not in (".txt", ".md"):
                            continue
                        if (
                            asset.name.startswith(".")
                            or asset.is_symlink()
                            or not asset.is_file()
                            or not asset.resolve().is_relative_to(self.root)
                        ):
                            self.errors.append(
                                f"{file.name}:{node.lineno}: unsafe text resource"
                            )
                            continue
                        label = asset.relative_to(self.root).as_posix()
                        if label not in self.assets:
                            self.assets.append(label)
                        entries[asset.name] = asset.read_text(encoding="utf-8")
                    expression = f"__livetxt_resource__({entries!r})"
                    if single:
                        expression += f".joinpath({arg.value!r})"
                    replacements.append((node, expression.encode()))
                    continue
            if not (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "read_text"
                and (
                    not node.args
                    or (
                        len(node.args) == 1
                        and not node.keywords
                        and isinstance(node.args[0], ast.Constant)
                        and node.args[0].value in ("utf8", "utf-8", "UTF-8")
                    )
                )
                and all(
                    k.arg == "encoding"
                    and isinstance(k.value, ast.Constant)
                    and k.value.value in ("utf-8", "utf8", "UTF-8")
                    for k in node.keywords
                )
            ):
                continue
            path = node.func.value
            parts = []
            while (
                isinstance(path, ast.BinOp)
                and isinstance(path.op, ast.Div)
                and isinstance(path.right, ast.Constant)
                and isinstance(path.right.value, str)
            ):
                parts.append(path.right.value)
                path = path.left
            if not parts or ast.unparse(path) not in (
                "Path(__file__).parent",
                "pathlib.Path(__file__).parent",
                "Path(__file__).resolve().parent",
                "pathlib.Path(__file__).resolve().parent",
            ):
                continue
            relative = Path(*reversed(parts))
            asset = file.parent / relative
            if (
                not asset.resolve().is_relative_to(self.root)
                or relative.is_absolute()
                or any(p.startswith(".") for p in relative.parts)
                or relative.suffix not in (".md", ".txt")
                or not asset.is_file()
            ):
                self.errors.append(
                    f"{file.name}:{node.lineno}: unsafe or missing text asset {relative}"
                )
                continue
            label = asset.relative_to(self.root).as_posix()
            if label not in self.assets:
                self.assets.append(label)
            replacements.append((node, repr(asset.read_text()).encode()))
        return replace_expressions(source, replacements)

    def check_import(self, where, path):
        if path in (
            "mcp.client.stdio",
            "mcp.client.stdio.stdio_client",
            "mcp.stdio_client",
        ):
            self.stdio_import = True
        if path == "livekit.agents.beta.workflows" or path.startswith(
            "livekit.agents.beta.workflows."
        ):
            self.workflows = True
        if (
            self.engine == "portable"
            and path.startswith("livekit.")
            and path not in portable_exports()
        ):
            self.errors.append(
                f"{where}: unsupported portable import {path}. Check the SDK engine on CPython."
            )

    def text_model_changes(self, tree, name, canonical):
        """Substitute only literal model configuration on known LiveKit constructors."""
        changes = []
        agent_initializers = {
            call
            for cls in ast.walk(tree)
            if isinstance(cls, ast.ClassDef)
            and any(
                canonical(base).split("[")[0]
                in {
                    "livekit.agents.Agent",
                    "livekit.agents.AgentTask",
                    "livekit.agents.voice.Agent",
                    "livekit.agents.voice.AgentTask",
                }
                for base in cls.bases
            )
            for method in cls.body
            if isinstance(method, ast.FunctionDef) and method.name == "__init__"
            for call in ast.walk(method)
            if isinstance(call, ast.Call)
            and ast.unparse(call.func) == "super().__init__"
        }
        for call in ast.walk(tree):
            if not isinstance(call, ast.Call):
                continue
            target = canonical(call.func).split("[")[0]
            if not (
                call in agent_initializers
                or (
                    target.startswith("livekit.")
                    and target.rsplit(".", 1)[-1]
                    in {"Agent", "AgentSession", "AgentTask"}
                )
            ):
                continue
            for kw in call.keywords:
                model = kw.value
                if kw.arg != "llm":
                    continue
                if isinstance(model, ast.Call):
                    factory = canonical(model.func)
                    if not factory.startswith("livekit.") or factory.rsplit(".", 1)[
                        -1
                    ] not in {"RealtimeModel", "MultimodalLiveModel"}:
                        continue
                    # Never drop calls, variable lookups or tool configuration.
                    if model.args or any(
                        k.arg not in {"model", "voice", "temperature", "modalities"}
                        for k in model.keywords
                    ):
                        continue
                    try:
                        for config in model.keywords:
                            ast.literal_eval(config.value)
                    except (ValueError, TypeError):
                        continue
                elif not (
                    isinstance(model, ast.Constant)
                    and isinstance(model.value, str)
                    and re.search(REALTIME_ID, model.value, re.I)
                    and "gpt-live" not in model.value.lower()
                ):
                    continue
                changes.append(
                    (
                        model,
                        (
                            "("
                            + repr(self.text_model)
                            + "\n" * (model.end_lineno - model.lineno)
                            + ")"
                        ).encode(),
                    )
                )
                self.replacements.append(
                    f"{self.files[name]}:{model.lineno} using text model {self.text_model} in the generated bundle"
                )
        if any(
            isinstance(n, ast.Attribute)
            and n.attr in {"duplex_session", "realtime_session", "realtime_llm_session"}
            for n in ast.walk(tree)
        ):
            self.errors.append(
                f"{self.files[name]}: live session callbacks cannot use --text-model"
            )

        return changes

    def check_global_writes(self, tree, package, label, source_name):
        """Flag likely shared collections without importing application code."""

        def collections(body):
            return {
                target.id: stmt.value
                for stmt in body
                if isinstance(stmt, (ast.Assign, ast.AnnAssign))
                and isinstance(stmt.value, (ast.List, ast.Dict, ast.Set))
                for target in (
                    stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
                )
                if isinstance(target, ast.Name)
            }

        shared = set(collections(tree.body))
        imported_empty_lists = set()
        bindings = {name: f"{source_name}.{name}" for name in shared}
        for stmt in tree.body:
            if not isinstance(stmt, ast.ImportFrom) or not stmt.module:
                continue
            try:
                module = importlib.util.resolve_name(
                    "." * stmt.level + stmt.module, package
                )
            except ImportError:
                continue
            file = self.location(module)
            if file:
                names = collections(ast.parse(file.read_text()).body)
                for alias in stmt.names:
                    if alias.name in names:
                        local_name = alias.asname or alias.name
                        shared.add(local_name)
                        value = names[alias.name]
                        if isinstance(value, ast.List) and not value.elts:
                            imported_empty_lists.add(local_name)
                        bindings[local_name] = f"{module}.{alias.name}"
        if not shared:
            return

        for fn in ast.walk(tree):
            if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            nodes = list(ast.walk(fn))
            local = {n.arg for n in nodes if isinstance(n, ast.arg)}
            local.update(
                n.id
                for n in nodes
                if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)
            )
            for node in nodes:
                if not isinstance(node, ast.Call) or not isinstance(
                    node.func, ast.Attribute
                ):
                    continue
                obj = node.func.value
                if not isinstance(obj, ast.Name) or obj.id not in shared - local:
                    continue
                if node.func.attr not in {
                    "append",
                    "extend",
                    "add",
                    "update",
                    "clear",
                    "pop",
                    "remove",
                    "insert",
                    "setdefault",
                }:
                    continue
                warning = (
                    f"{label}:{node.lineno}: mutation of module collection {obj.id}. "
                    "LiveTxt isolates conversations. Shared writes need a caller-owned store and idempotency keys."
                )
                if node.func.attr == "append":
                    if obj.id in imported_empty_lists:
                        self.imported_appends.add(bindings[obj.id])
                    warning += (
                        f" For a write-only list, consider --shared-append {bindings[obj.id]} "
                        "and commit collection_append events in the caller."
                    )
                if warning not in self.state_warnings:
                    self.state_warnings.append(warning)
                    self.warnings.append(warning)

    def visit(self, name, file, package):
        if name in self.sources:
            return
        source = file.read_text()
        self.files[name] = file.relative_to(self.root).as_posix()
        self.sources[name], self.packages[name] = source, package
        tree = ast.parse(source, filename=str(file))
        self.sources[name] = self.bundle_text(file, source, tree)
        if source != self.sources[name]:
            tree = ast.parse(self.sources[name], filename=str(file))
        self.check_global_writes(tree, package, self.files[name], name)
        local_open = {
            c.name
            for c in tree.body
            if isinstance(c, ast.ClassDef)
            and any(
                isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef))
                and m.name == "open"
                for m in c.body
            )
        }
        if name == "__main__" and package:
            self.include(package, str(file))
        aliases = {}
        for statement in ast.walk(tree):
            if isinstance(statement, ast.ImportFrom) and statement.module:
                for alias in statement.names:
                    aliases[alias.asname or alias.name] = (
                        statement.module + "." + alias.name
                    )
            if isinstance(statement, ast.Import):
                for alias in statement.names:
                    if alias.asname:
                        aliases[alias.asname] = alias.name

        def canonical(expr):
            raw = ast.unparse(expr)
            root = raw.split(".")[0].split("[")[0]
            return aliases.get(root, root) + raw[len(root) :]

        if self.text_model:
            changes = self.text_model_changes(tree, name, canonical)
            if changes:
                self.sources[name] = replace_expressions(self.sources[name], changes)
                tree = ast.parse(self.sources[name], filename=str(file))
        if self.engine == "sdk":
            # Reject these paths before evaluating their arguments. Revisit the
            # generated AST so diagnostics and line numbers stay aligned.
            guards = []
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                fn = canonical(node.func)
                sip = fn.endswith(
                    (".sip.create_sip_participant", ".sip.transfer_sip_participant")
                )
                if self.session_sqlite and (
                    fn == "os.makedirs"
                    or (
                        fn.endswith(".mkdir")
                        and fn != "os.mkdir"
                        and isinstance(node.func, ast.Attribute)
                    )
                ):
                    helper = "__livetxt_sqlite_mkdir__"
                    if fn == "os.makedirs":
                        helper = "__livetxt_sqlite_makedirs__"
                        arguments = node.args
                    else:
                        arguments = [node.func.value, *node.args]
                    replacement = ast.Call(
                        func=ast.Name(id=helper, ctx=ast.Load()),
                        args=arguments,
                        keywords=node.keywords,
                    )
                    guards.append((node, ast.unparse(replacement).encode()))
                    continue
                if not (
                    sip
                    or self.session_sqlite
                    and fn.endswith(".unlink")
                    or fn == "os.open"
                    or fn.endswith((".write_text", ".write_bytes", ".mkdir"))
                    or (
                        fn.endswith(".open")
                        and len(node.args) == 1
                        and isinstance(node.args[0], ast.Constant)
                        and node.args[0].value in ("x", "xb")
                    )
                ):
                    continue
                if fn == "os.mkdir" and not self.session_sqlite:
                    continue
                warning = f"{self.files[name]}:{node.lineno}: {fn} will reject the turn with HTTP 409 in text mode"
                self.runtime_guards.append(warning)
                self.warnings.append(warning)
                if not any(node in ast.walk(existing) for existing, _ in guards):
                    padding = b"\n" * (node.end_lineno - node.lineno)
                    helper = (
                        b"__livetxt_deny_sip__" if sip else b"__livetxt_deny_file__"
                    )
                    guards.append((node, helper + b"(" + padding + b")"))
            if guards:
                self.sources[name] = replace_expressions(self.sources[name], guards)
                tree = ast.parse(self.sources[name], filename=str(file))
        adapted = bind_close_waits(tree, self.sources[name])
        if self.engine == "sdk":
            if self.guard_realtime and self.sources[name] != adapted:
                tree = ast.parse(adapted, filename=str(file))
            self.sources[name] = adapted
        elif adapted != self.sources[name]:
            self.errors.append(
                f"{self.files[name]}: waiting on the session close event requires the SDK engine"
            )
        # A handoff target may have its own model. Keep other paths usable,
        # but surface the finding even if the constructor is never reached.
        initial_agents = {
            ast.unparse(kw.value.func)
            for call_node in ast.walk(tree)
            if isinstance(call_node, ast.Call)
            and ast.unparse(call_node.func).endswith(".start")
            for kw in call_node.keywords
            if kw.arg == "agent" and isinstance(kw.value, ast.Call)
        }
        parents = {
            child: parent
            for parent in ast.walk(tree)
            for child in ast.iter_child_nodes(parent)
        }

        realtime_guards = []

        def include_import(module, statement, where):
            # A project may supply its own fallback for generated modules
            # that only exist in a distribution built by CI. Never suppress
            # checks for an installed dependency or an existing source file.
            parent = parents.get(statement)
            root, dot, _ = module.partition(".")
            if (
                dot
                and isinstance(parent, ast.Try)
                and statement in parent.body
                and (self.root / root / "__init__.py").is_file()
                and not self.location(module)
                and not self.root.joinpath(*module.split(".")).is_dir()
            ):
                for handler in parent.handlers:
                    caught = handler.type
                    types = caught.elts if isinstance(caught, ast.Tuple) else [caught]
                    if any(
                        isinstance(t, ast.Name)
                        and t.id in ("ImportError", "ModuleNotFoundError")
                        for t in types
                    ):
                        self.include(root, where)
                        self.warnings.append(
                            f"{where}: missing optional local module {module}. The application's import handler will run."
                        )
                        return
            # Keep replay checks and local source discovery even for fallbacks.
            # Only omit a newly discovered optional external requirement.
            fallback = (
                self.engine == "sdk"
                and (
                    statement in type_only
                    or (
                        isinstance(parent, ast.Try)
                        and statement in parent.body
                        and any(
                            isinstance(h.type, ast.Name)
                            and h.type.id in ("ImportError", "ModuleNotFoundError")
                            and not any(
                                isinstance(child, ast.Raise) for child in ast.walk(h)
                            )
                            for h in parent.handlers
                        )
                    )
                )
                and root not in self.external
                and not self.location(module)
                and not self.location(root)
            )
            self.include(module, where)
            if fallback and root in self.external:
                self.external.remove(root)
                self.warnings.append(
                    f"{where}: optional or type-only dependency {module}"
                )

        # Exclude type-only names from dependency inference. Keep the source
        # intact and never suppress a replay risk or a required runtime import.
        type_only = {
            statement
            for branch in tree.body
            if isinstance(branch, ast.If)
            and canonical(branch.test) == "typing.TYPE_CHECKING"
            for statement in branch.body
            if isinstance(statement, (ast.Import, ast.ImportFrom))
        }
        for node in ast.walk(tree):
            where = (
                f"{self.files[name]}:{node.lineno}" if hasattr(node, "lineno") else name
            )
            key = None
            if isinstance(node, ast.Call) and canonical(node.func) in (
                "os.getenv",
                "os.environ.get",
            ):
                key = (
                    node.args[0]
                    if node.args
                    else next(
                        (arg.value for arg in node.keywords if arg.arg == "key"), None
                    )
                )
            elif (
                isinstance(node, ast.Compare)
                and isinstance(node.ops[0], (ast.In, ast.NotIn))
                and canonical(node.comparators[0]) == "os.environ"
            ):
                key = node.left
            elif (
                isinstance(node, ast.Subscript)
                and canonical(node.value) == "os.environ"
            ):
                key = node.slice
            if (
                isinstance(key, ast.Constant)
                and isinstance(key.value, str)
                and key.value.isascii()
                and key.value.isidentifier()
                and not key.value.startswith(("LIVETXT_", "__"))
            ):
                self.environment.add(key.value)
            if isinstance(node, ast.Import):
                for a in node.names:
                    self.check_import(where, a.name)
                    include_import(a.name, node, where)
            elif isinstance(node, ast.ImportFrom):
                try:
                    module = importlib.util.resolve_name(
                        "." * node.level + (node.module or ""), package
                    )
                except ImportError as e:
                    self.errors.append(f"{where}: {e}")
                    continue
                if (
                    self.engine != "sdk"
                    and module == "asyncio"
                    and any(a.name == "gather" for a in node.names)
                ):
                    self.replay_risks.append(f"{where}: unrecorded asyncio task")
                include_import(module, node, where)
                for a in node.names:
                    self.check_import(where, module + "." + a.name)
                    self.include(module + "." + a.name, where, True)
            elif (
                isinstance(node, ast.Try)
                and node.finalbody
                and any(isinstance(n, ast.Await) for n in ast.walk(node))
            ):
                # The SDK child exits at the boundary without unwinding the
                # suspended job. Portable suspension unwinds the coroutine.
                if self.engine == "sdk":
                    self.warnings.append(
                        f"{where}: SDK finally blocks can run again during replay"
                    )
                else:
                    self.replay_risks.append(
                        f"{where}: finally spanning await may run on suspension"
                    )
            elif isinstance(node, ast.ClassDef):
                if any("AgentTask" in canonical(b) for b in node.bases):
                    self.tasks.append(name + "." + node.name)
                if any(ast.unparse(b).split(".")[-1] == "Agent" for b in node.bases):
                    self.agents.append(name + "." + node.name)
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if any(
                    ast.unparse(d).split("(")[0].split(".")[-1] == "function_tool"
                    for d in node.decorator_list
                ):
                    self.tools.append(name + "." + node.name)
            elif isinstance(node, ast.Call):
                call = ast.unparse(node.func)
                resolved = canonical(node.func)
                if resolved in (
                    "mcp.StdioServerParameters",
                    "mcp.client.stdio.StdioServerParameters",
                ):
                    params = {kw.arg: kw.value for kw in node.keywords}
                    argv = params.get("args")
                    command = params.get("command")
                    if (
                        command
                        and canonical(command) == "sys.executable"
                        and isinstance(argv, (ast.List, ast.Tuple))
                        and len(argv.elts) == 2
                        and all(isinstance(a, ast.Constant) for a in argv.elts)
                        and argv.elts[0].value == "-m"
                        and isinstance(argv.elts[1].value, str)
                        and all(
                            part.isidentifier()
                            for part in argv.elts[1].value.split(".")
                        )
                        and self.location(argv.elts[1].value)
                    ):
                        self.local_stdio.add(argv.elts[1].value)
                        if "env" in params and ast.unparse(params["env"]) not in (
                            "None",
                            "{}",
                        ):
                            self.stdio_env = True
                        if (
                            None in params
                            or node.args
                            or (
                                "cwd" in params and ast.unparse(params["cwd"]) != "None"
                            )
                        ):
                            self.stdio_launch_override = True
                        self.mcp_client = True
                        self.warnings.append(
                            f"{where}: local MCP module requires isolated SDK simulation or an explicit --mcp-http binding"
                        )
                    elif self.engine == "sdk":
                        self.errors.append(
                            f"{where}: unsupported MCP launch. Use sys.executable and literal ['-m', 'package.module'] for a local module"
                        )
                if resolved.split(".")[-1] in (
                    "MCPToolset",
                    "MCPServerHTTP",
                    "MCPServerStdio",
                ):
                    self.mcp_client = True
                if self.engine == "portable" and resolved.split(".")[-1] in (
                    "MCPServerStdio",
                    "MCPServerHTTP",
                ):
                    if resolved.endswith("MCPServerStdio"):
                        self.errors.append(
                            f"{where}: MCP stdio requires the SDK engine and an installed server command"
                        )
                    else:
                        params = {k.arg: k.value for k in node.keywords}
                        if "tool_result_resolver" in params:
                            self.errors.append(
                                f"{where}: custom MCP result resolver requires the SDK engine"
                            )
                        url = params.get("url", node.args[0] if node.args else None)
                        transport = params.get(
                            "transport_type",
                            node.args[1] if len(node.args) > 1 else None,
                        )
                        if (
                            transport is None
                            and isinstance(url, ast.Constant)
                            and isinstance(url.value, str)
                        ):
                            from urllib.parse import urlsplit

                            if (
                                not urlsplit(url.value)
                                .path.lower()
                                .rstrip("/")
                                .endswith("/mcp")
                            ):
                                self.legacy_sse = True
                        if (
                            isinstance(transport, ast.Constant)
                            and transport.value == "sse"
                        ):
                            self.errors.append(
                                f"{where}: legacy MCP SSE requires the SDK engine"
                            )
                symbol = resolved.split(".")[-1]
                media = {
                    "GetDtmfTask": "telephone keypad input",
                    "BrowserSession": "browser media tracks",
                    "AvatarSession": "avatar video",
                    "AMD": "answering machine detection",
                    "get_session_stats": "RTC session statistics",
                }
                if symbol in media and ("livekit" in resolved or ".room." in resolved):
                    self.media_requirements.add(media[symbol])
                if ".AudioStream.from_" in resolved and resolved.startswith(
                    "livekit.rtc."
                ):
                    self.media_requirements.add("live audio stream")
                if resolved.endswith(".avatar.wait_for_join"):
                    self.media_requirements.add("avatar video")
                if symbol == "RoomOptions":
                    opts = {
                        k.arg: k.value.value
                        for k in node.keywords
                        if isinstance(k.value, ast.Constant)
                    }
                    if (
                        opts.get("text_input") is False
                        and opts.get("audio_input") is True
                        and "participant_identity" in {k.arg for k in node.keywords}
                    ):
                        self.media_requirements.add(
                            "per-participant audio transcription"
                        )
                if resolved in ("asyncio.create_task", "datetime.datetime.now"):
                    self.warnings.append(
                        f"{where}: {resolved} may diverge on replay. Avoid writes in background tasks."
                    )
                if resolved.startswith("livekit.agents.beta.workflows."):
                    call = resolved.removeprefix("livekit.agents.")
                if (
                    call in ("importlib.import_module", "import_module", "__import__")
                    and node.args
                ):
                    literal = node.args[0]
                    if (
                        isinstance(literal, ast.Constant)
                        and isinstance(literal.value, str)
                        and not literal.value.startswith(".")
                    ):
                        self.include(literal.value, where)
                if self.engine == "sdk" and resolved in (
                    "time.time",
                    "time.monotonic",
                    "uuid.uuid4",
                    "datetime.datetime.utcnow",
                ):
                    self.warnings.append(
                        f"{where}: {resolved} is saved in signed replay state"
                    )
                    continue
                if (
                    resolved.startswith(("random.", "secrets."))
                    and resolved
                    not in (
                        "random.choice",
                        "random.randint",
                        "random.random",
                        "random.randrange",
                        "random.uniform",
                    )
                ) or resolved in (
                    "uuid.uuid1",
                    "uuid.uuid4",
                    "time.monotonic",
                    "os.urandom",
                    "time.time",
                    "datetime.datetime.utcnow",
                ):
                    self.replay_risks.append(
                        f"{where}: unrecorded nondeterminism {resolved}"
                    )
                if call.split(".")[-1] == "function_tool":
                    self.warnings.append(f"{where}: runtime tool registration")
                if call in (
                    "__import__",
                    "importlib.import_module",
                    "exec",
                    "eval",
                    "open",
                ) or call.endswith((".read_text", ".read_bytes")):
                    self.warnings.append(
                        f"{where}: review dynamic code or resource {call}"
                    )
                if (
                    isinstance(node.func, ast.Attribute)
                    and node.func.attr == "open"
                    and isinstance(node.func.value, ast.Call)
                    and ast.unparse(node.func.value.func) in local_open
                ):
                    continue
                if (
                    self.append_event
                    and resolved == "aiofiles.open"
                    and len(node.args) == 2
                    and isinstance(node.args[1], ast.Constant)
                    and node.args[1].value == "a"
                ):
                    self.warnings.append(
                        f"{where}: append to {self.append_event} emits a file_append event for the caller"
                    )
                    continue
                if (self.sdk_assets or self.guard_io) and resolved == call == "open":
                    mode = (
                        node.args[1]
                        if len(node.args) > 1
                        else next(
                            (k.value for k in node.keywords if k.arg == "mode"),
                            ast.Constant(value="r"),
                        )
                    )
                    if (
                        isinstance(mode, ast.Constant)
                        and mode.value in ("r", "rt", "rb")
                        and all(k.arg not in (None, "opener") for k in node.keywords)
                        and len(node.args) < 8
                    ):
                        msg = f"{where}: open restricted to bundled SDK assets"
                        if self.guard_io:
                            msg += ". Undeclared files reject the turn with HTTP 409."
                            self.runtime_guards.append(msg)
                        self.warnings.append(msg)
                        continue
                if self.engine == "sdk" and resolved == "asyncio.gather":
                    msg = f"{where}: asyncio.gather supports existing tasks and cleanup only. Other calls reject the turn with HTTP 409"
                    self.runtime_guards.append(msg)
                    self.warnings.append(msg)
                    continue
                if resolved in (
                    "os.remove",
                    "os.rename",
                    "os.replace",
                    "os.unlink",
                    "os.rmdir",
                    "os.mkdir",
                    "os.write",
                    "os.popen",
                    "builtins.open",
                    "open",
                    "os.system",
                    "exec",
                    "eval",
                    "asyncio.gather",
                ) or call.endswith(
                    (
                        ".open",
                        ".write_text",
                        ".write_bytes",
                        ".unlink",
                        ".sendall",
                        ".connect_ex",
                    )
                ):
                    self.replay_risks.append(
                        f"{where}: unrecorded operation {resolved}"
                    )
                if any(
                    k.arg == "ivr_detection"
                    and isinstance(k.value, ast.Constant)
                    and k.value.value is True
                    for k in node.keywords
                ):
                    self.media_requirements.add("IVR keypad navigation")
                    self.errors.append(f"{where}: IVR and DTMF require a live call")
                factory = (
                    resolved.split(".")[-2]
                    if "." in resolved and symbol.startswith("with_")
                    else symbol
                )
                direct = factory in {
                    "RealtimeModel",
                    "DuplexModel",
                    "MultimodalLiveModel",
                } and (
                    resolved.startswith("livekit.")
                    or ".realtime." in resolved
                    or resolved == symbol
                )
                model_args = [
                    k.value
                    for k in node.keywords
                    if k.arg == "llm" or (symbol == "LLM" and k.arg == "model")
                ]
                if symbol == "LLM":
                    model_args.extend(node.args[:1])
                realtime_id = any(
                    isinstance(v, ast.Constant)
                    and isinstance(v.value, str)
                    and re.search(REALTIME_ID, v.value, re.I)
                    for v in model_args
                )
                if direct or realtime_id:
                    parent = parents.get(node)
                    owner = (
                        parents.get(parent)
                        if isinstance(parent, ast.keyword) and parent.arg == "llm"
                        else node
                    )
                    enclosing = owner
                    while enclosing and not isinstance(enclosing, ast.ClassDef):
                        enclosing = parents.get(enclosing)
                    optional = (
                        isinstance(owner, ast.Call)
                        and ast.unparse(owner.func) == "super().__init__"
                        and factory != "DuplexModel"
                        and enclosing
                        and enclosing.name not in initial_agents
                    )
                    msg = f"{where}: Realtime model ({factory}) requires a live session. Select a text LLM for this path, e.g. llm='openai/gpt-4o-mini'. The SDK container cannot supply live audio."
                    if factory == "DuplexModel":
                        msg += " Duplex decision callbacks also need a text classifier."
                    elif not self.text_model:
                        msg += " For simple inline models, try --text-model openai/gpt-4o-mini."
                    else:
                        msg += (
                            " Cannot safely replace this expression with --text-model."
                        )
                    # An explicitly guarded deployment still uses the app's
                    # own text branch. Never infer a replacement for a helper.
                    scope = node
                    while scope and not isinstance(
                        scope, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)
                    ):
                        scope = parents.get(scope)
                    helper = (
                        scope is not None
                        and direct
                        and factory != "DuplexModel"
                        and owner is node
                        and isinstance(parent, (ast.Return, ast.Assign, ast.AnnAssign))
                    )
                    if helper and self.guard_realtime:
                        msg = f"{where}: Realtime model helper guarded. Calling {factory} rejects this turn with HTTP 409."
                        self.runtime_guards.append(msg)
                        self.warnings.append(msg)
                        padding = b"\n" * (node.end_lineno - node.lineno)
                        realtime_guards.append(
                            (node, b"__livetxt_deny_realtime__(" + padding + b")")
                        )
                    elif helper and not self.text_model:
                        msg += " If the application already selects a text path, --guard-realtime can refuse this helper on activation."
                    if optional and not self.text_model:
                        msg += " This agent will refuse activation in text mode."
                        self.warnings.append(msg)
                    self.realtime.append(msg)
                if call.endswith("delete_room"):
                    self.warnings.append(
                        f"{where}: {call} cannot execute as a voice operation"
                    )
                if self.engine == "sdk" and resolved in (
                    "livekit.api.LiveKitAPI",
                    "livekit.api.livekit_api.LiveKitAPI",
                ):
                    if self.guard_io:
                        msg = f"{where}: {call} is inactive before session.start. Server operations reject the turn with HTTP 409"
                    else:
                        msg = f"{where}: {call} will reject the turn with HTTP 409 in text mode"
                    self.runtime_guards.append(msg)
                    self.warnings.append(msg)
                elif call.split(".")[-1] in {
                    "AvatarSession",
                    "GetDtmfTask",
                    "BrowserSession",
                    "AudioResampler",
                    "DuplexSession",
                    "publish_dtmf",
                    "create_sip_participant",
                    "get_session_stats",
                    "LiveKitAPI",
                    "AMD",
                }:
                    self.errors.append(f"{where}: unsupported text operation {call}")
                if call.split(".")[-1] in (
                    "WarmTransferTask",
                    "TwilioConnectorWarmTransferTask",
                ):
                    self.warnings.append(
                        f"{where}: {call} requires LIVETXT_WARM_TRANSFER=request for a text escalation, otherwise HTTP 409"
                    )
                    continue
                sdk_capture = call in {
                    "beta.workflows.TaskGroup",
                    "beta.workflows.GetNameTask",
                    "beta.workflows.GetEmailTask",
                    "beta.workflows.GetAddressTask",
                    "beta.workflows.GetPhoneNumberTask",
                    "beta.workflows.GetDOBTask",
                    "beta.workflows.GetCreditCardTask",
                }
                if sdk_capture:
                    self.workflows = True
                if not sdk_capture and call.startswith(
                    ("rtc.Audio", "beta.workflows.", "rtc.LocalAudio")
                ):
                    self.errors.append(f"{where}: unsupported text operation {call}")

        if realtime_guards:
            self.sources[name] = replace_expressions(
                self.sources[name], realtime_guards
            )

    def report(self):
        return dict(
            dependencies=sorted(self.dependencies),
            environment=sorted(self.environment),
            target=self.target,
            modules=self.files,
            assets=self.assets,
            agents=self.agents,
            tasks=self.tasks,
            state="automatic: snapshot or bounded replay",
            tools=self.tools,
            realtime_models=self.realtime,
            text_model_replacements=self.replacements,
            warnings=self.warnings,
            replay_risks=self.replay_risks,
            errors=self.errors,
            scope="static analysis only",
        )

    def validate(self):
        if self.errors:
            raise ValueError("\n".join(self.errors))
        return self


def collect(path):
    return Project(path).validate().sources


class CloseWaits(ast.NodeVisitor):
    """Recognize a session's explicit close latch, never arbitrary Event waits."""

    def __init__(self):
        self.changes = []
        self.scope = None

    def visit_AsyncFunctionDef(self, node):
        # Keep local names scoped to the current coroutine. Nested functions
        # are visited independently, even if they reuse the same event name.
        outer = self.scope
        self.scope = (set(), {})
        for stmt in node.body:
            self.visit(stmt)
        self.scope = outer

    def visit_FunctionDef(self, node):
        # A synchronous decorated room listener may set the latch after
        # logging. Do not infer closure from a conditional or nested set().
        if self.scope is not None and isinstance(node, ast.FunctionDef):
            events, listeners = self.scope
            for decorator in node.decorator_list:
                if (
                    not isinstance(decorator, ast.Call)
                    or not isinstance(decorator.func, ast.Attribute)
                    or decorator.func.attr != "on"
                    or not isinstance(decorator.func.value, ast.Attribute)
                    or decorator.func.value.attr != "room"
                    or not isinstance(decorator.func.value.value, ast.Name)
                    or len(decorator.args) != 1
                    or not isinstance(decorator.args[0], ast.Constant)
                    or decorator.args[0].value != "disconnected"
                ):
                    continue
                shadowed = {
                    a.arg
                    for a in (
                        *node.args.posonlyargs,
                        *node.args.args,
                        *node.args.kwonlyargs,
                        node.args.vararg,
                        node.args.kwarg,
                    )
                    if a is not None
                }
                shadowed.update(
                    n.id
                    for n in ast.walk(node)
                    if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)
                )
                for stmt in node.body:
                    if isinstance(stmt, (ast.Return, ast.Raise)):
                        break
                    if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call):
                        for event in events - shadowed:
                            if ast.unparse(stmt.value) == f"{event}.set()":
                                listeners[event] = ast.unparse(decorator.func.value)
        # An async callback can also be nested inside a synchronous factory.
        outer = self.scope
        self.scope = None
        self.generic_visit(node)
        self.scope = outer

    visit_ClassDef = visit_FunctionDef

    def visit_Assign(self, node):
        if self.scope is not None:
            events, listeners = self.scope
            for name in node.targets:
                if isinstance(name, ast.Name):
                    events.discard(name.id)
                    listeners.pop(name.id, None)
                    if (
                        isinstance(node.value, ast.Call)
                        and ast.unparse(node.value) == "asyncio.Event()"
                    ):
                        events.add(name.id)
        self.generic_visit(node)

    def visit_Call(self, node):
        if (
            self.scope is not None
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "on"
            and isinstance(node.func.value, ast.Name)
            and len(node.args) == 2
            and isinstance(node.args[0], ast.Constant)
            and node.args[0].value == "close"
            and isinstance(node.args[1], ast.Lambda)
        ):
            events, listeners = self.scope
            for event in events:
                if ast.unparse(node.args[1].body) == f"{event}.set()":
                    listeners[event] = node.func.value.id
        self.generic_visit(node)

    def visit_Await(self, node):
        if self.scope is None:
            return
        _, listeners = self.scope
        for event, session in listeners.items():
            if ast.unparse(node.value) == f"{event}.wait()":
                self.changes.append(
                    (node.value, f"__livetxt_close_wait__({session},{event})")
                )


def bind_close_waits(tree, source):
    visitor = CloseWaits()
    visitor.visit(tree)
    if not visitor.changes:
        return source
    raw = source.encode()
    lines = raw.splitlines(keepends=True)
    for node, text in sorted(
        visitor.changes,
        key=lambda item: (item[0].lineno, item[0].col_offset),
        reverse=True,
    ):
        start = sum(map(len, lines[: node.lineno - 1])) + node.col_offset
        end = sum(map(len, lines[: node.end_lineno - 1])) + node.end_col_offset
        raw = raw[:start] + text.encode() + raw[end:]
    return raw.decode()
