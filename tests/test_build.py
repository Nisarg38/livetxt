import json
from pathlib import Path

import pytest

from livetxt.cli import build, collect


def test_build_is_static(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    worker = Path("voice.py").resolve()
    worker.write_text("import helper\nraise AssertionError('build executed project')\n")
    Path("helper.py").write_text("VALUE = 21 * 2\n")
    Path(".env").write_text("UNUSED=absent")
    Path("other.py").write_text("UNUSED=absent")
    assert set(collect(worker)) == {"__main__", "helper"}
    dev = build(worker, "test", dev=True, simulate=True)
    release = build(worker, "test")
    assert dev != release
    bundle = (release / "main.py").read_text()
    assert "VALUE = 21 * 2" in bundle and "UNUSED=absent" not in bundle
    assert "vars" not in json.loads((release / "wrangler.json").read_text())
    assert (dev / ".dev.vars").read_text().split("=")[1].strip() not in bundle
    assert not (release / ".dev.vars").exists()


def test_known_native_dependency(tmp_path):
    worker = tmp_path / "voice.py"
    worker.write_text("import torch\n")
    with pytest.raises(ValueError, match="voice.py:1: unsupported dependency torch"):
        collect(worker)


def test_upstream_sources():
    import hashlib

    for line in Path("tests/upstream.sha256").read_text().splitlines():
        expected, file = line.split()
        assert hashlib.sha256(Path(file).read_bytes()).hexdigest() == expected


def test_check_project():
    from livetxt.project import Project

    shop = Project("examples/shop/worker.py").validate()
    assert len(shop.sources) == 6
    assert len(shop.tools) == 3
    assert len(shop.agents) == 2
    echo = Project("examples/upstream/primitives_echo-agent.py")
    assert any("rtc.AudioStream" in e for e in echo.errors)


@pytest.mark.parametrize("engine", ["portable", "sdk"])
def test_lambda(tmp_path, monkeypatch, engine):
    import os
    import subprocess
    import sys
    import zipfile

    source = Path("worker.py").resolve()
    cli = Path(sys.executable).parent / "livetxt"
    subprocess.run(
        [cli, "deploy", source, "--target", "aws", "--engine", engine, "--dry-run"],
        cwd=tmp_path,
        check=True,
    )
    suffix = "-sdk" if engine == "sdk" else ""
    artifact = tmp_path / f".livetxt/livetxt-worker-python{suffix}-release/function.zip"
    with zipfile.ZipFile(artifact) as z:
        assert z.namelist() == ["main.py"]
    script = """
import main,json
event=dict(rawPath="/v1/run",requestContext={"http":{"method":"POST"}},body=json.dumps(dict(id="1",input="add 3",conversation="alice")))
assert main.handler(event,None)["statusCode"]==401
event["headers"]={"authorization":"Bearer test"}
result=main.handler(event,None)
assert result["statusCode"]==200,result
first=json.loads(result["body"])
assert first["messages"][-1]=="Result 3",first["messages"]
event["body"]=json.dumps(dict(id="2",input="add 4",conversation="alice",state=first["state"]))
second=main.handler(event,None)
assert second["statusCode"]==200,second
assert json.loads(second["body"])["messages"]==["Result 7"],second
"""
    subprocess.run(
        [sys.executable, "-c", script],
        cwd=tmp_path,
        check=True,
        env={
            **os.environ,
            "LIVETXT_KEY": "test-key",
            "LIVETXT_TOKEN": "test",
            "PYTHONPATH": str(artifact),
        },
    )


def test_namespace_and_dynamic_import(tmp_path):
    from livetxt.project import Project

    (tmp_path / "routes").mkdir()
    (tmp_path / "routes/book.py").write_text('NAME="booking"')
    entry = tmp_path / "worker.py"
    entry.write_text('import importlib\nroute=importlib.import_module("routes.book")')
    project = Project(entry).validate()
    assert project.packages["routes.book"] == "routes"
    assert set(project.sources) == {"__main__", "routes", "routes.book"}


def test_private_file_not_inlined(tmp_path):
    from livetxt.project import Project

    entry = tmp_path / "worker.py"
    (tmp_path / ".env").write_text("sensitive")
    entry.write_text(
        'from pathlib import Path\nx=(Path(__file__).parent / ".env").read_text()'
    )
    project = Project(entry)
    assert project.errors and not project.assets
    assert "sensitive" not in project.sources["__main__"]


def test_missing_submodule_of_local_package(tmp_path):
    from livetxt.project import Project

    pkg = tmp_path / "support"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("version = 1")
    worker = pkg / "worker.py"
    worker.write_text("from support import version\nfrom support.reports import save")
    for engine in ("portable", "sdk"):
        project = Project(worker, "python", engine)
        assert any("missing local module support.reports" in e for e in project.errors)
        assert "support" not in project.external


def test_shared_collection_diagnostic(tmp_path):
    from livetxt.project import Project

    (tmp_path / "store.py").write_text("orders: list[str] = []")
    worker = tmp_path / "worker.py"
    worker.write_text("""
from store import orders as queue
events = {}
async def submit(order):
    queue.append(order)
    events.update(last=order)
def local(queue):
    queue.append("local")
""")
    for engine in ("sdk", "portable"):
        project = Project(worker, "python", engine)
        assert len(project.state_warnings) == 2
        assert all("isolates conversations" in w for w in project.state_warnings)


@pytest.mark.parametrize("engine", ["portable", "sdk"])
def test_generated_import_fallback(engine):
    from agent_harness import run_agent

    source = """
from livekit.agents import Agent, AgentServer, AgentSession, cli
from stamp import tag
server = AgentServer()
@server.rtc_session()
async def entry(ctx):
    session = AgentSession(llm="openai/gpt-4o-mini")
    await session.start(agent=Agent(instructions="hello"))
    await session.say(tag)
if __name__ == "__main__":
    cli.run_app(server)
"""
    files = {
        "stamp/__init__.py": """
try:
    from .generated import tag
except (ImportError, ValueError):
    tag = "local"
"""
    }
    for expected in ("local", "published"):
        [(status, body)] = run_agent(
            source,
            engine=engine,
            extra_files=files,
            turns=[{"input": "hello", "model_frames": ["ok"]}],
        )
        assert status == 200 and body["messages"] == [expected, "ok"], body
        files["stamp/generated.py"] = "tag='published'"


def test_unhandled_generated_import_remains_a_build_error(tmp_path):
    worker = tmp_path / "agent.py"
    worker.write_text("import stamp")
    module = tmp_path / "stamp"
    module.mkdir()
    (module / "__init__.py").write_text(
        "try:\n    from .generated import tag\nexcept ValueError:\n    pass"
    )
    with pytest.raises(ValueError, match="missing local module stamp.generated"):
        collect(worker)


@pytest.mark.parametrize("engine", ["portable", "sdk"])
def test_optional_annotations_and_voice_config(engine):
    from agent_harness import run_agent

    source = """
from __future__ import annotations
from dataclasses import dataclass, fields
from typing import TYPE_CHECKING, Optional
from livekit.agents import Agent, AgentServer, AgentSession, cli
from livekit.plugins import hume, assemblyai, minimax, openai
from livekit.plugins.elevenlabs.tts import PronunciationDictionaryLocator
from livekit.plugins.elevenlabs.models import is_dialogue_model
from weakref import WeakSet
if TYPE_CHECKING:
    from unavailable import Registry

@dataclass
class Settings:
    registry: Optional[Registry] = None
    plan: Plan | None = None

@dataclass
class Plan:
    name: str

server = AgentServer()
@server.rtc_session()
async def entry(ctx):
    assert fields(Settings)[1].type == Plan | None
    voice = hume.VoiceById(id="demo")
    assert is_dialogue_model("eleven_v3") and is_dialogue_model("eleven_v4_test")
    assert not is_dialogue_model("eleven_multilingual_v2")
    a, b = assemblyai.STT(), assemblyai.STT()
    active = WeakSet([a,b])
    assert a != b and len(active) == 2
    locator = PronunciationDictionaryLocator(id="one",version_id="two")
    session = AgentSession(llm=openai.LLM(model="gpt-4o-mini"), stt=assemblyai.STT(),tts=hume.TTS(voice=voice))
    await session.start(agent=Agent(instructions="test",tts=minimax.TTS()))
    await session.say(Settings(plan=Plan("ready")).plan.name)
if __name__ == "__main__":
    cli.run_app(server)
"""
    [(status, body)] = run_agent(
        source, engine=engine, turns=[{"input": "go", "model_frames": ["ok"]}]
    )
    assert status == 200 and body["messages"] == ["ready", "ok"], body


def test_missing_sdk_dependency_is_actionable():
    from agent_harness import run_agent

    [(status, body)] = run_agent(
        "import uninstalled_example_dependency",
        engine="sdk",
        turns=[{"input": "go", "model_frames": ["ok"]}],
    )
    assert status == 503 and "state" not in body, body
    assert "uninstalled_example_dependency" in body["detail"]


def test_audio_import_preserves_installed_model():
    from agent_harness import run_agent

    pytest.importorskip("livekit.plugins.openai")
    source = """
from livekit.plugins import hume, openai
from livekit.plugins.elevenlabs.tts import PronunciationDictionaryLocator
from livekit.plugins.turn_detector.multilingual import MultilingualModel
from livekit.agents import Agent, AgentServer, AgentSession, cli
server = AgentServer()
class Local(Agent):
    async def llm_node(self, chat_ctx, tools, model_settings):
        yield openai.LLM.__module__

@server.rtc_session()
async def entry(ctx):
    session = AgentSession(tts=hume.TTS(voice=hume.VoiceById(id="fixture")))
    await session.start(agent=Local(instructions="test"))
if __name__ == "__main__":
    cli.run_app(server)
"""
    [(status, body)] = run_agent(
        source,
        engine="sdk",
        simulate=False,
        env_extra={
            "LIVETXT_BASE_URL": None,
            "LIVETXT_MODEL": None,
            "OPENAI_API_KEY": None,
        },
        turns=[{"input": "test"}],
    )
    assert status == 200 and body["messages"][0].startswith(
        "livekit.plugins.openai."
    ), body
