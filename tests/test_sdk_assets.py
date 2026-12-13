"""Explicit SDK resources, append policy and automatic routing."""

import sys
from pathlib import Path

import httpx
import pytest

from livetxt.assets import read_assets
from livetxt.cli import build, main
from livetxt.project import Project
from livetxt.testing import serve


def test_asset_limits_and_revision(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    root = tmp_path / "agent"
    root.mkdir()
    worker = root / "main.py"
    worker.write_text("pass")
    asset = root / "facts.txt"
    asset.write_text("from workers import WorkerEntrypoint, Response, fetch")
    project = Project(worker, "python", "sdk")

    def render():
        out = build(
            worker,
            "agent",
            target="python",
            engine="sdk",
            assets=[root / ".." / "agent" / "facts.txt"],
        )
        source = (out / "main.py").read_text()
        compile(source, "main.py", "exec")
        assert asset.read_text() in source
        return next(
            line for line in source.splitlines() if line.startswith("REVISION =")
        )

    before = render()
    asset.write_text("different")
    assert before != render()
    other = tmp_path / "other.txt"
    other.write_text("other")
    link = root / "link.txt"
    link.symlink_to(other)
    for bad in (other, link, root / ".private.txt", worker, root / "missing.json"):
        with pytest.raises(ValueError):
            read_assets(project, [bad])
    with asset.open("wb") as handle:
        handle.truncate(8000001)
    with pytest.raises(ValueError, match="8 MB"):
        read_assets(project, [asset])


def test_automatic_routes(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    worker = tmp_path / "entry.py"
    worker.write_text("pass")

    def plan(*extra):
        monkeypatch.setattr(
            sys, "argv", ["livetxt", "deploy", str(worker), "--plan", *extra]
        )
        main()
        return capsys.readouterr().out

    assert "workers / portable" in plan()
    asset = tmp_path / "document.json"
    asset.write_text("{}")
    assert "cloudflare / sdk" in plan("--asset", str(asset))
    assert "cloudflare / sdk" in plan("--env", "CUSTOM_API")
    with pytest.raises(SystemExit):
        plan("--requirements", "absent.txt")
    worker.write_text("import llama_index.llms.openai")
    (tmp_path / "requirements.txt").write_text("llama-index-core==0.12.52.post1")
    with pytest.raises(SystemExit):
        plan()
    worker.write_text("import yaml")
    manifest = tmp_path / "requirements.txt"
    for pin in ("PyYAML>=6", "ruamel.yaml==0.18.6"):
        manifest.write_text(pin)
        with pytest.raises(SystemExit):
            plan("--asset", str(asset))
    manifest.write_text("PyYAML==6.0.4")
    result = plan("--asset", str(asset))
    assert "cloudflare / sdk" in result and "using pinned requirements.txt" in result
    assert not Path(".livetxt").exists()


def test_append_policy_does_not_enable_other_io(tmp_path):
    worker = tmp_path / "agent.py"
    for line in (
        'open("out.csv","a")',
        'aiofiles.open("out.csv","w")',
        'aiofiles.open("out.csv",mode)',
    ):
        worker.write_text("import aiofiles\n" + line)
        assert Project(worker, "python", "sdk", append_event="out.csv").replay_risks
    with pytest.raises(ValueError):
        Project(worker, "python", "sdk", append_event="../data.csv")


def test_append_refuses_dynamic_destination(tmp_path):
    worker = tmp_path / "agent.py"
    worker.write_text("""
import aiofiles
from livekit.agents import Agent,AgentSession,AgentServer,cli,function_tool
server=AgentServer()
@function_tool
async def report(filename: str) -> str:
    try:
        async with aiofiles.open(filename,"a") as f:
            await f.write("row")
    except Exception:
        return "ignored"
    return "queued"
@server.rtc_session()
async def run(ctx):
    await AgentSession(llm="openai/gpt-4o-mini").start(agent=Agent(instructions="report",tools=[report]))
if __name__=="__main__":
    cli.run_app(server)
""")
    cmd = [
        Path(sys.executable).parent / "livetxt",
        "dev",
        worker,
        "--target",
        "python",
        "--engine",
        "sdk",
        "--simulate",
        "--append-event",
        "out.csv",
    ]
    with serve(cmd, tmp_path) as url:
        body = {
            "id": "1",
            "conversation": "case",
            "input": "export",
            "model_frames": [
                {"name": "report", "args": {"filename": "other.csv"}},
                "ok",
            ],
        }
        result = httpx.post(url + "/v1/run", json=body, timeout=90)
        assert result.status_code == 409 and "state" not in result.json(), result.text[
            :240
        ]
        assert not list(tmp_path.rglob("*.csv"))


def test_sdk_reader_only_allows_declared_inputs(tmp_path, monkeypatch):
    import runpy

    monkeypatch.chdir(tmp_path)
    worker = tmp_path / "worker.py"
    worker.write_text('with open("prompt.yaml", "r") as f: prompt = f.read()')
    asset = tmp_path / "prompt.yaml"
    asset.write_text("instructions: hello")
    with pytest.raises(ValueError, match="unrecorded operation open"):
        build(worker, "read", target="python", engine="sdk")
    root = build(worker, "read", target="python", engine="sdk", assets=[asset])
    bundle = runpy.run_path(str(root / "main.py"))

    class Turn:
        def fail(self, exc):
            raise exc

    read = bundle["sdk_asset_reader"](Turn())
    asset.write_text("updated")
    with read(asset) as f:
        assert f.read() == "instructions: hello"
    with read("prompt.yaml", "rb") as f:
        assert f.read() == b"instructions: hello"
    for path in ("../prompt.yaml", worker):
        with pytest.raises(bundle["Failure"], match="Undeclared"):
            read(path)
    worker.write_text('open("prompt.yaml", "w")')
    with pytest.raises(ValueError, match="unrecorded operation open"):
        build(worker, "write", target="python", engine="sdk", assets=[asset])


def test_guard_io_dormant_and_sticky(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    worker = tmp_path / "agent.py"
    worker.write_text("""
import boto3
from livekit.agents import Agent,AgentSession,AgentServer,cli,function_tool
server=AgentServer()
@function_tool
async def run_branch(branch: str) -> str:
    try:
        if branch == "aws":
            boto3.client("sqs")
        elif branch != "skip":
            with open(branch, "r") as handle:
                return handle.read()
    except Exception:
        return "caught"
    return "idle"
@server.rtc_session()
async def main(ctx):
    await AgentSession(llm="openai/gpt-4o-mini").start(agent=Agent(instructions="test",tools=[run_branch]))
if __name__=="__main__":
    cli.run_app(server)
""")
    with pytest.raises(ValueError, match="boto3"):
        build(worker, "test", target="python", engine="sdk")
    with pytest.raises(ValueError, match="guard-io"):
        build(worker, "test", guard_io=True)
    asset = tmp_path / "safe.txt"
    asset.write_text("included")
    with serve(
        [
            Path(sys.executable).parent / "livetxt",
            "dev",
            worker,
            "--simulate",
            "--guard-io",
            "--asset",
            asset,
        ],
        tmp_path,
    ) as url:
        for branch, expected in (
            ("skip", "idle"),
            ("safe.txt", "included"),
            ("aws", None),
            ("missing.txt", None),
        ):
            response = httpx.post(
                url + "/v1/run",
                json={
                    "id": "1",
                    "conversation": branch,
                    "input": "run",
                    "model_frames": [
                        {"name": "run_branch", "args": {"branch": branch}},
                        "done",
                    ],
                },
                timeout=90,
            )
            if expected:
                assert response.status_code == 200, response.text[:260]
                assert expected in response.text
            else:
                assert response.status_code == 409 and "state" not in response.json(), (
                    response.text[:260]
                )


@pytest.mark.parametrize(
    "option",
    [
        "-c constraints.lock",
        "--constraint=local",
        "-r deps.txt",
        "--requirement included",
    ],
)
def test_plan_refuses_unbundled_local_manifest(tmp_path, monkeypatch, capsys, option):
    worker = tmp_path / "worker.py"
    worker.write_text("pass")
    requirements = tmp_path / "deps.txt"
    requirements.write_text("# packages\n" + option + "\n")
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "livetxt",
            "deploy",
            str(worker),
            "--plan",
            "--requirements",
            str(requirements),
        ],
    )
    with pytest.raises(SystemExit):
        main()
    assert "line 2 references another file" in capsys.readouterr().err


def test_guard_io_docker_and_optional_imports(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    worker = tmp_path / "agent.py"
    worker.write_text("""
import boto3
from typing import TYPE_CHECKING as HINTS
if HINTS:
    from annotations_only.project import Thing
try:
    import optional_library
except ImportError:
    optional_library=None
try:
    import required
except ImportError:
    raise
""")
    project = Project(worker, "docker", "sdk", guard_io=True)
    assert project.external == {"required"}
    root = build(
        worker,
        "agent",
        dev=True,
        simulate=True,
        target="docker",
        engine="sdk",
        guard_io=True,
    )
    code = (root / "main.py").read_text()
    assert "GUARD_IO=True" in code and "SDK_ASSETS={}" in code
    worker.write_text(
        worker.read_text()
        + "\nimport optional_library\ntry:\n    import redis\nexcept ImportError:\n    pass\n"
    )
    project = Project(worker, "docker", "sdk", guard_io=True)
    assert "optional_library" in project.external
    assert any("redis" in item for item in project.replay_risks)


@pytest.mark.parametrize(
    "option",
    [
        "-e .",
        "--editable ../library",
        "local @ file:///tmp/distribution",
        "./local.whl",
        "deps/archive.tar.gz",
    ],
)
def test_container_manifest_refuses_local_paths(tmp_path, monkeypatch, capsys, option):
    worker = tmp_path / "agent.py"
    worker.write_text("pass")
    manifest = tmp_path / "deps.txt"
    manifest.write_text(option)
    monkeypatch.setattr(
        sys,
        "argv",
        ["livetxt", "deploy", str(worker), "--plan", "--requirements", str(manifest)],
    )
    with pytest.raises(SystemExit):
        main()
    assert "local path" in capsys.readouterr().err


def test_dynamic_package_assets_from_cold_child(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    worker = tmp_path / "worker.py"
    prompt = tmp_path / "support" / "prompts" / "nested" / "facts.md"
    prompt.parent.mkdir(parents=True)
    prompt.write_text("immutable facts")
    worker.write_text("""
from importlib.resources import files
from livekit.agents import Agent,AgentServer,AgentSession,cli
server=AgentServer()
def read(package):
    return (files(package)/"prompts"/"nested"/"facts.md").read_text()
@server.rtc_session()
async def entry(ctx):
    session=AgentSession(llm="openai/gpt-4o-mini")
    await session.start(agent=Agent(instructions="test"))
    await session.say(read("support"))
if __name__=="__main__":
    cli.run_app(server)
""")
    cmd = [
        Path(sys.executable).parent / "livetxt",
        "dev",
        worker,
        "--target",
        "python",
        "--engine",
        "sdk",
        "--simulate",
        "--asset",
        prompt,
    ]
    with serve(cmd, tmp_path) as host:
        prompt.unlink()
        body = {
            "conversation": "case",
            "id": "1",
            "input": "help",
            "model_frames": ["done"],
        }
        r = httpx.post(host + "/v1/run", json=body, timeout=90)
        assert r.status_code == 200 and r.json()["messages"] == [
            "immutable facts",
            "done",
        ], r.text[:160]
        body.update(state=r.json()["state"], id="2")
        r = httpx.post(host + "/v1/run", json=body, timeout=90)
        assert r.status_code == 200 and r.json()["messages"] == ["done"], r.text[:160]
