import asyncio

import pytest

from test_replay import APPROVAL, bundle


def test_custom_endpoint_isolated_from_default_secret(tmp_path, monkeypatch):
    mod = bundle(tmp_path, monkeypatch, APPROVAL.read_text())
    env = mod.NS(
        OPENAI_API_KEY="unrelated",
        LIVETXT_MODEL="local",
        LIVETXT_BASE_URL="http://127.0.0.1:1234/v1/",
    )
    assert mod.provider_config(env) == ("http://127.0.0.1:1234/v1", "local", "local")
    for url in [
        "http://example.org/v1",
        "https://example.org/v1",
        "http://localhost@example.org",
        "https://key@host/v1",
        "http://localhost:80/v1?x=1",
    ]:
        env.LIVETXT_BASE_URL = url
        with pytest.raises(mod.Failure):
            mod.provider_config(env)


@pytest.mark.parametrize(
    "reply",
    [
        "{}",
        '{"choices":[{"message":{"content":null}}]}',
        '{"choices":[{"finish_reason":"length","message":{"content":"partial"}}]}',
    ],
)
def test_bad_model_result_fails_before_commit(tmp_path, monkeypatch, reply):
    mod = bundle(tmp_path, monkeypatch, APPROVAL.read_text())

    async def broken(*a, **kw):
        return mod.Response(reply)

    mod.fetch = broken
    env = mod.NS(LIVETXT_MODEL="local", LIVETXT_BASE_URL="http://127.0.0.1/v1")
    data = mod.normalize(dict(input="test", id="t", conversation="c"), "run")
    with pytest.raises(mod.Failure) as exc:
        asyncio.run(mod.process(data, env, "test"))
    assert exc.value.status == 502
