import ast


def voice_model(model):
    from livekit.agents import inference

    return (
        inference.is_realtime_model(model)
        or inference.is_duplex_model(model)
        or getattr(inference, "is_translation_model", lambda _: False)(model)
    )


def preflight(worker, *, check_models=True):
    for node in ast.walk(ast.parse(worker.read_bytes())):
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
