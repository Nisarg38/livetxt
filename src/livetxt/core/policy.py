import ast
import warnings


def voice_model(model):
    from livekit.agents import inference

    return (
        inference.is_realtime_model(model)
        or inference.is_duplex_model(model)
        or getattr(inference, "is_translation_model", lambda _: False)(model)
    )


def mixed_models(tree):
    """Only defer direct OpenAI realtime declarations on secondary agents."""
    if not any(
        isinstance(n, ast.ImportFrom)
        and not n.level
        and n.module == "livekit.plugins"
        and any(a.name == "openai" and not a.asname for a in n.names)
        for n in tree.body
    ):
        return {}
    agents = {
        n.name: n
        for n in tree.body
        if isinstance(n, ast.ClassDef)
        and any(ast.unparse(b) in ("Agent", "agents.Agent") for b in n.bases)
    }
    # Ambiguous starts keep the ordinary build-time refusal.
    initial = set()
    for call in ast.walk(tree):
        if not (
            isinstance(call, ast.Call)
            and isinstance(call.func, ast.Attribute)
            and call.func.attr == "start"
        ):
            continue
        target = next((kw.value for kw in call.keywords if kw.arg == "agent"), None)
        if not isinstance(target, ast.Call) or ast.unparse(target.func) not in agents:
            return {}
        initial.add(ast.unparse(target.func))
    if not initial:
        return {}

    optional = {}
    for name in agents.keys() - initial:
        for fn in agents[name].body:
            if not isinstance(fn, ast.FunctionDef) or fn.name != "__init__":
                continue
            for stmt in fn.body:
                if not (
                    isinstance(stmt, ast.Expr)
                    and isinstance(stmt.value, ast.Call)
                    and ast.unparse(stmt.value.func) == "super().__init__"
                ):
                    continue
                for kw in stmt.value.keywords:
                    if (
                        kw.arg == "llm"
                        and isinstance(kw.value, ast.Call)
                        and ast.unparse(kw.value.func)
                        == "openai.realtime.RealtimeModel"
                    ):
                        optional[kw.value] = name
    return optional


def preflight(worker, *, check_models=True):
    tree = ast.parse(worker.read_bytes())
    optional = mixed_models(tree)
    if optional and check_models:
        warnings.warn(
            f"Realtime model on {', '.join(sorted(set(optional.values())))}. "
            "Handoffs to this agent will fail in text mode. Choose a text LLM.",
            stacklevel=2,
        )
    for node in ast.walk(tree):
        if node in optional:
            continue
        if not isinstance(node, ast.Call):
            continue
        operation = ast.unparse(node.func).split(".")[-1]
        if operation in {
            "transfer_sip_participant",
            "create_sip_participant",
            "start_room_composite_egress",
            "start_track_egress",
            "WarmTransferTask",
            "TwilioConnectorWarmTransferTask",
            "AudioStream",
            "AudioSource",
            "publish_track",
        }:
            raise ValueError(
                f"{operation} needs a live room. SIP, audio and recording are unsupported."
            )
        if operation == "start" and any(
            kw.arg == "record"
            and isinstance(kw.value, ast.Constant)
            and kw.value.value is True
            for kw in node.keywords
        ):
            raise ValueError("Recording requires a live room")
        if check_models and any(
            kw.arg == "llm"
            and isinstance(kw.value, ast.Constant)
            and isinstance(kw.value.value, str)
            and voice_model(kw.value.value)
            for kw in node.keywords
        ):
            raise ValueError(
                "Realtime, duplex or translation model detected. Select a text LLM."
            )
        if operation in {
            "DuplexModel",
            "RealtimeModel",
            "MultimodalLiveModel",
        }:
            raise ValueError(
                "Realtime model detected. Select a text LLM before running roomless."
            )
