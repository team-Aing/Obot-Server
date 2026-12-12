import json

import httpx
import numpy as np
import pytest

from app.config import get_settings
from app.pipeline import embed, retry


@pytest.fixture(autouse=True)
def settings(monkeypatch):
    monkeypatch.setenv("OBOT_EMBED_SERVER_URL", "http://embed.test/v1/")
    monkeypatch.delenv("OBOT_EMBED_SERVER_KEY", raising=False)
    get_settings.cache_clear()

    async def no_sleep(_):
        return None

    monkeypatch.setattr(retry, "_sleep", no_sleep)
    yield
    get_settings.cache_clear()


def _vec(seed: int, dim: int) -> list[float]:
    return np.random.default_rng(seed).random(dim).tolist()


def _server(dim=2560, reverse=False, drop=False):
    def handler(request: httpx.Request):
        texts = json.loads(request.content)["input"]
        data = [{"index": i, "embedding": _vec(int(t), dim)} for i, t in enumerate(texts)]
        if reverse:
            data.reverse()
        if drop:
            data = data[1:]
        return httpx.Response(200, json={"data": data})

    return handler


async def _embed(handler, texts, calls=None):
    def recorder(request):
        if calls is not None:
            calls.append(request)
        return handler(request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(recorder)) as c:
        return await embed.embed_chunks(texts, c)


async def test_batches_and_orders():
    calls: list = []
    texts = [str(i) for i in range(130)]
    v = await _embed(_server(reverse=True), texts, calls)
    assert [len(json.loads(c.content)["input"]) for c in calls] == [64, 64, 2]
    assert str(calls[0].url) == "http://embed.test/v1/embeddings"
    assert json.loads(calls[0].content)["model"] == "obot-embed-v1"
    expected = np.asarray(_vec(129, 2560)[:1024], dtype=np.float32)
    np.testing.assert_allclose(v[129], expected / np.linalg.norm(expected), rtol=1e-5)


async def test_truncates_2560_to_1024():
    v = await _embed(_server(dim=2560), ["1", "2"])
    assert v.shape == (2, 1024) and v.dtype == np.float32
    np.testing.assert_allclose(np.linalg.norm(v, axis=1), 1.0, rtol=1e-5)


@pytest.mark.parametrize("handler", [_server(dim=512), _server(drop=True)])
async def test_wrong_dim_or_count_is_error(handler):
    with pytest.raises(embed.EmbedError):
        await _embed(handler, ["1", "2"])


async def test_5xx_retried():
    responses = iter([httpx.Response(503), None])
    ok = _server()

    def flaky(request):
        r = next(responses)
        return r if r is not None else ok(request)

    calls: list = []
    v = await _embed(flaky, ["1"], calls)
    assert v.shape == (1, 1024) and len(calls) == 2

    calls.clear()
    with pytest.raises(embed.EmbedError):
        await _embed(lambda r: httpx.Response(503), ["1"], calls)
    assert len(calls) == 1 + retry.RETRIES


async def test_key_header_only_when_set(monkeypatch):
    calls: list = []
    await _embed(_server(), ["1"], calls)
    assert "authorization" not in calls[0].headers
    monkeypatch.setenv("OBOT_EMBED_SERVER_KEY", "internal-test-key")
    get_settings.cache_clear()
    calls.clear()
    await _embed(_server(), ["1"], calls)
    assert calls[0].headers["authorization"] == "Bearer internal-test-key"


async def test_empty_input_makes_no_request():
    v = await _embed(lambda r: pytest.fail("no request"), [])
    assert v.shape == (0, 1024)
