"""Play the Docker demo vocabulary through the same worker and SDK audio pipeline."""

import asyncio
import os
import runpy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from voice_loop import VAD, Sink, Source, Synth, Vocabulary, agents, demo, speech

WORKER = Path(__file__).resolve().parents[2] / "worker.py"


async def main(worker=WORKER, *, add_reply="Result 3", count=3):
    words = ["hello", "add 3", "account", "balance"]
    clips = {word: speech(word + " please thank you") for word in words}
    source, sink = Source(), Sink()
    heard = asyncio.Queue()
    sessions = []

    class LocalAudio(agents.AgentSession):
        @classmethod
        def __class_getitem__(cls, _):
            return cls

        def __init__(self, *, userdata, llm):
            super().__init__(
                userdata=userdata,
                llm=demo["script"](),
                stt=Vocabulary(clips),
                tts=Synth(),
                vad=VAD.load(),
            )

            @self.on("conversation_item_added")
            def message(event):
                if event.item.type == "message" and event.item.role == "assistant":
                    heard.put_nowait(event.item.text_content)

        async def start(self, *, agent, room):
            self.input.audio = source
            self.output.audio = sink
            sessions.append(self)
            return await super().start(agent=agent, record=False)

    participant = SimpleNamespace(identity="Ada", attributes={})
    ctx = SimpleNamespace(
        connect=AsyncMock(),
        wait_for_participant=AsyncMock(return_value=participant),
        proc=SimpleNamespace(userdata={}),
        room=SimpleNamespace(metadata=""),
    )
    with patch.object(agents, "AgentSession", LocalAudio):
        app = runpy.run_path(str(worker))
        app["prewarm"](ctx.proc)
        await app["entrypoint"](ctx)
        (session,) = sessions
        try:
            for word, expected in zip(
                [None, *words],
                [
                    "Welcome to the shop",
                    "Ada said hello",
                    add_reply,
                    "Specialist joined",
                    "Account for Ada",
                ],
                strict=True,
            ):
                if word:
                    print("Caller>", word, flush=True)
                    await source.speak(clips[word])
                pcm = await asyncio.wait_for(sink.played.get(), 20)
                text = await asyncio.wait_for(heard.get(), 5)
                if not any(pcm) or text != expected:
                    raise RuntimeError(f"Unexpected audio reply {text!r}")
                print("Voice>", text, len(pcm), "PCM bytes", flush=True)
            if (
                session.userdata.count != count
                or session.current_agent.id != "specialist"
            ):
                raise RuntimeError("Voice tool or handoff failed")
        finally:
            await session.aclose()


if __name__ == "__main__":
    os.environ.pop("LIVETXT_CHANNEL", None)
    asyncio.run(main())
