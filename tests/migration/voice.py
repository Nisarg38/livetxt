"""Compare original and migrated voice sessions with actual SDK PCM I/O."""

import asyncio
import json
import os
import runpy
import sys
from pathlib import Path
from types import SimpleNamespace as NS
from typing import TypeVar
from unittest.mock import patch

from scenario import scenario, script
from voice_loop import VAD, Sink, Source, Synth, Vocabulary, agents, inference, speech


async def main(file):
    sys.path.insert(0, str(file.parent))
    desk = (file.parent / "calendar_api.py").exists()
    turns = scenario(desk)
    clips = {t: speech(t) for t, _ in turns}
    model = script()
    model.frames = ["Hello"] + [f for _, fs in turns for f in fs]
    source, sink, synth = Source(), Sink(), Synth()
    sessions = []
    replies = asyncio.Queue()

    class AudioSession(agents.AgentSession[TypeVar("T")]):
        def __init__(self, **kw):
            super().__init__(**kw, vad=VAD.load())

        async def start(self, *, agent, room):
            sessions.append(self)

            @self.on("conversation_item_added")
            def hear(e):
                if e.item.type == "message" and e.item.role == "assistant":
                    replies.put_nowait(e.item.text_content)

            self.input.audio = source
            self.output.audio = sink
            await super().start(agent=agent, record=False)

    async def noop(*a, **k):
        pass

    ctx = NS(
        connect=noop,
        simulation_context=lambda: None,
        room=NS(
            name="test", local_participant=NS(perform_rpc=noop), remote_participants={}
        ),
        tagger=NS(add=lambda *a, **k: None),
    )
    with (
        patch.object(agents, "AgentSession", AudioSession),
        patch.object(inference, "LLM", lambda *a, **k: model),
        patch.object(inference, "STT", lambda *a, **k: Vocabulary(clips)),
        patch.object(inference, "TTS", lambda *a, **k: synth),
    ):
        app = runpy.run_path(str(file))
        await app["frontdesk_agent" if desk else "entrypoint"](ctx)
        (session,) = sessions
        messages = []
        total = 0
        active = []
        for i in range(len(turns) + 1):
            if i:
                await source.speak(clips[turns[i - 1][0]])
            audio = await asyncio.wait_for(sink.played.get(), 14)
            assert any(audio)
            total += len(audio) // 640
            text = await asyncio.wait_for(replies.get(), 5)
            print(i, text, file=sys.stderr, flush=True)
            messages.append(text)
            if i:
                active.append(type(session.current_agent).__name__)
        assert not model.frames and not model.missing
        outputs = [e for e in session.history.items if e.type == "function_call_output"]
        assert outputs and not any(e.is_error for e in outputs), outputs
        if desk:
            (booked,) = (
                session.calendar
                if hasattr(session, "calendar")
                else session.userdata.cal
            ).scheduled_appointments
            outcome = [booked.slot.unique_hash, booked.attendee_email]
        elif not any(
            e.name == "collect_name" and "Name captured:" in (e.output or "")
            for e in outputs
        ):
            outcome = session.userdata.captured["name"].split()
        else:
            (output,) = [e.output for e in outputs if e.name == "collect_name"]
            assert "Name captured: Ada Example" in output, output
            outcome = output.split(": ")[1].split(".")[0].split()
        await session.aclose()
        print(
            json.dumps(
                dict(
                    audio_frames=total,
                    agents=active,
                    messages=messages,
                    outcome=outcome,
                    tools=[e.name for e in outputs],
                )
            )
        )


if __name__ == "__main__":
    for key in list(os.environ):
        if key.startswith(("LIVEKIT_", "OPENAI_", "CAL_API", "LIVETXT_")):
            os.environ.pop(key)
    asyncio.run(main(Path(sys.argv[1])))
