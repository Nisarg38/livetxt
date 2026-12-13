"""Offline SDK audio path for the pinned demos. Requires FFmpeg with Flite."""

import asyncio
import hashlib
import json
import os
import runpy
import secrets
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import TypeVar
from unittest.mock import patch

from livekit import agents, rtc
from livekit.agents import inference, stt, tts
from livekit.agents.voice import io
from livekit.plugins.silero import VAD

from livetxt.core import run_turn

DEMO = Path(__file__).resolve().parents[2] / "demo.py"
demo = runpy.run_path(str(DEMO))


def speech(text):
    # Only the fixed demo vocabulary. Never interpolate model text into a filter.
    text = "".join(c if c.isascii() and c.isalnum() else " " for c in text)
    return subprocess.check_output(
        [
            "ffmpeg",
            "-v",
            "error",
            "-nostdin",
            "-f",
            "lavfi",
            "-i",
            f"flite=text={text}:voice=slt",
            "-ar",
            "16000",
            "-ac",
            "1",
            "-f",
            "s16le",
            "-",
        ]
    )


class Source(io.AudioInput):
    def __init__(self):
        super().__init__(label="fixture")
        self.frames = asyncio.Queue()

    async def __anext__(self):
        return await self.frames.get()

    async def speak(self, pcm):
        pcm = bytes(9600) + pcm + bytes(32000)
        for i in range(0, len(pcm), 640):
            frame = pcm[i : i + 640].ljust(640, b"\0")
            await self.frames.put(rtc.AudioFrame(frame, 16000, 1, 320))
            await asyncio.sleep(0.02)


class Sink(io.AudioOutput):
    def __init__(self):
        super().__init__(
            label="capture", capabilities=io.AudioOutputCapabilities(pause=False)
        )
        self.pcm = bytearray()
        self.played = asyncio.Queue()

    async def capture_frame(self, frame):
        await super().capture_frame(frame)
        assert frame.sample_rate == 16000 and frame.num_channels == 1
        self.pcm.extend(frame.data.cast("B"))

    def flush(self):
        super().flush()
        if self.pcm:
            self.played.put_nowait(bytes(self.pcm))
            self.on_playback_finished(
                playback_position=len(self.pcm) / 32000, interrupted=False
            )
            self.pcm.clear()

    def clear_buffer(self):
        if self.pcm:
            self.pcm.clear()
            self.on_playback_finished(playback_position=0, interrupted=True)


class Vocabulary(stt.STT):
    """Identify an exact PCM excerpt after Silero segments each utterance."""

    def __init__(self, clips):
        super().__init__(
            capabilities=stt.STTCapabilities(streaming=False, interim_results=False)
        )
        self.clips = clips

    async def _recognize_impl(self, buffer, **kwargs):
        raw = bytes(rtc.combine_audio_frames(buffer).data)
        (text,) = [
            text
            for text, pcm in self.clips.items()
            if pcm[len(pcm) // 2 : len(pcm) // 2 + 3200] in raw
        ]
        return stt.SpeechEvent(
            type=stt.SpeechEventType.FINAL_TRANSCRIPT,
            alternatives=[stt.SpeechData(language="en", text=text)],
        )


class Synth(tts.TTS):
    def __init__(self):
        super().__init__(
            capabilities=tts.TTSCapabilities(streaming=False),
            sample_rate=16000,
            num_channels=1,
        )

        self.generated = bytearray()

    def synthesize(self, text, *, conn_options=None):
        return Speech(self, text, conn_options or agents.APIConnectOptions())


class Speech(tts.ChunkedStream):
    def __init__(self, synth, text, options):
        self.generated = synth.generated
        super().__init__(tts=synth, input_text=text, conn_options=options)

    async def _run(self, output_emitter):
        output_emitter.initialize(
            request_id=secrets.token_hex(8),
            sample_rate=16000,
            num_channels=1,
            mime_type="audio/pcm",
        )
        audio = await asyncio.to_thread(speech, self.input_text)
        self.generated.extend(audio)
        output_emitter.push(audio)


def check_history(session, memory):
    def project(items):
        for item in items:
            kind = item["type"]
            if kind == "message":
                yield (kind, item["role"], item["content"])
            elif kind == "function_call":
                yield (kind, item["name"], json.loads(item["arguments"]))
            elif kind == "function_call_output":
                yield (kind, item["name"], item["output"], item["is_error"])
            elif kind == "agent_handoff":
                yield (kind, item.get("old_agent_id"), item["new_agent_id"])

    chat = memory["chat_ctx"]
    rows = [chat["items"][i] if type(i) is int else i for i in chat["session_items"]]
    spoken = list(project(session.history.to_dict()["items"]))
    typed = list(project(rows))
    assert spoken == typed, (spoken, typed)


async def main(worker):
    digest = hashlib.sha256(worker.read_bytes()).hexdigest()
    assert digest in (demo["SHA"], demo["TRANSFER_SHA"])
    transfer = digest == demo["TRANSFER_SHA"]
    turns = demo["TRANSFER_TURNS" if transfer else "TURNS"]
    clips = {text: speech(text) for text, _ in turns}
    model = demo["script"]()
    model.frames = [frame for _, frames in turns for frame in frames]
    source, sink, synth = Source(), Sink(), Synth()
    sessions = []
    replies = asyncio.Queue()
    expected = []
    key, state = secrets.token_bytes(32), None
    for i, (text, _) in enumerate(turns):
        request = {
            "id": f"transfer/{i}" if transfer else str(i),
            "conversation": "demo",
            "input": text,
            "state": state,
        }
        result = await asyncio.to_thread(
            run_turn, worker, request, key=key, model_factory=DEMO
        )
        state = result["state"]
        expected.append(result)
    answers = [m for result in expected for m in result["messages"]]
    assert len(answers) == len(turns) + 1
    assert sum(e["type"] == "tool_call" for r in expected for e in r["events"]) == 2
    assert sum(e["type"] == "handoff" for r in expected for e in r["events"]) == (
        3 if transfer else 2
    )
    if not transfer:
        assert state["memory"]["userdata"]["rapport"] == 12

    class AudioSession(agents.AgentSession[TypeVar("T")]):
        async def start(self, *, agent, room):
            sessions.append(self)

            @self.on("conversation_item_added")
            def conversation_item(event):
                if event.item.type == "message" and event.item.role == "assistant":
                    replies.put_nowait(event.item.text_content)

            self.input.audio = source
            self.output.audio = sink
            await super().start(agent=agent, record=False)

    async def connect():
        pass

    proc = agents.JobProcess(
        executor_type=agents.JobExecutorType.PROCESS,
        user_arguments=None,
        http_proxy=None,
    )
    ctx = SimpleNamespace(
        room=SimpleNamespace(name="voice-loop"), proc=proc, connect=connect
    )
    # The offline test host injects audio devices and providers, not a text adapter.
    with (
        patch.object(agents, "AgentSession", AudioSession),
        patch.object(inference, "STT", lambda **kw: Vocabulary(clips)),
        patch.object(inference, "TTS", lambda **kw: synth),
        patch.object(inference, "LLM", lambda **kw: model),
    ):
        app = runpy.run_path(str(worker))
        app["prewarm"](proc)
        assert isinstance(proc.userdata["vad"], VAD)
        await app["entrypoint"](ctx)
        (session,) = sessions
        try:
            for i in range(len(turns) + 1):
                if i:
                    await source.speak(clips[turns[i - 1][0]])
                audio = await asyncio.wait_for(sink.played.get(), 10)
                # The SDK can append a 10 ms silent end-of-segment marker
                # after the emitter has already flushed its last frame.
                assert any(audio) and audio in (
                    synth.generated,
                    synth.generated + bytes(320),
                )
                synth.generated.clear()
                reply = await asyncio.wait_for(replies.get(), 5)
                assert reply == answers[i], (reply, answers[i])
                agent = type(session.current_agent).__name__
                if i:
                    memory = expected[i - 1]["state"]["memory"]
                    assert memory["agent"].endswith(":" + agent)
                    if not transfer:
                        assert session.userdata.rapport == memory["userdata"]["rapport"]
                    check_history(session, memory)
                print(i, len(audio), agent, reply, flush=True)
            assert not model.frames and not model.missing
            assert sink.played.empty() and replies.empty()
        finally:
            await session.aclose()
    assert hashlib.sha256(worker.read_bytes()).hexdigest() == digest


if __name__ == "__main__":
    if not __debug__:
        raise SystemExit("Run without -O to check assertions")
    for k in list(os.environ):
        if k.startswith(("OPENAI_", "LIVEKIT_", "DEMO_PROVIDER")):
            os.environ.pop(k)
    os.environ["PYTHON_DOTENV_DISABLED"] = "1"
    asyncio.run(main(Path(sys.argv[1]).resolve()))
