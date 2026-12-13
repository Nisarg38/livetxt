# LiveKit SDK integration points

[compat.py](../src/livetxt/core/compat.py) contains the runtime's SDK workarounds. They are process-local and apply to trusted Python workers. The outer function validates the request, starts a disposable interpreter, and signs a result. It never imports an application into the HTTP process.

| Integration point | Why it exists | SDK change that would remove it |
| --- | --- | --- |
| Capture `cli.run_app`, read `AgentServer._entrypoint_fnc` (private) or `WorkerOptions.entrypoint_fnc` | Find the callable from a normal script using its main guard. | Public offline registration context exposing entrypoint and process initializer. |
| Execute the entry file as `__main__` and retain it through the turn | Keep dataclasses, imports and handoff classes resolvable without worker source edits. | Public loader for an importable agent application with stable class IDs. |
| Lightweight process, job, room and participant objects, replacement `get_job_context` | Supply prewarm userdata, metadata, request ID, conversation and sender, without connecting to RTC. Connect, subscription registration and shutdown registration cover startup only. No live callbacks or network room exist. | SDK text JobContext factory with a capability map, a supported current-context binding and lifecycle ownership. |
| Bind the captured `AgentSession` class at SDK import sites, subclass it, intercept start and track speech handles | Start the real SDK roomless, skip duplicate boot speech, and wait for speech before returning. | Session factory injection and a public start/resume API with turn quiescence. |
| Override `_update_activity` and clear `Agent._stt`, `_tts`, `_vad` (private) | Prevent per-agent audio pipelines on handoff. | A public text-only mode inherited by each new agent activity. |
| Ignore speech-only constructor options and supply construction-only media objects for unused voice plugins | Existing workers eagerly build STT, TTS, VAD or noise cancellation even for a text run. Active background audio is refused. Installed plugins may still initialize resources. | Lazy media factories and optional media dependencies in text sessions. |
| Temporarily suppress `on_enter`, restore via public `update_chat_ctx` and `update_instructions`, reconstruct the active class from userdata | Cold start would otherwise greet again. Application constructors and post-start code still run. | SDK session export/import with agent factory, initialization phase and userdata codec. |
| Credential guard for string model IDs and demo-only inference factory binding | Custom nodes may not need a provider. Missing credentials never produce a fabricated reply. The demo explicitly selects its model. | Injectable public offline text model resolver independent of voice credentials. |

Outside this adapter, the release uses public SDK operations, including `AgentSession.run`, `session.current_agent`, `session.userdata`, `session.history`, `agent.chat_ctx` and `ChatContext.to_dict`. The comparison harness has its own reference host and scripted LLM stream for testing only. It is excluded from the image. No core HTTP client, MCP client or tool executor is replaced.
