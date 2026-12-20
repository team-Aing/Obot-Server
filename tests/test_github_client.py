"""GitHubAppClient turns network failures into 502 GITHUB_ERROR, never a 500."""

import httpx
import pytest

from app import github_client
from app.errors import ApiError


@pytest.fixture
def unreachable(monkeypatch):
    def down(request):
        raise httpx.ConnectError("down", request=request)

    client = httpx.AsyncClient(transport=httpx.MockTransport(down))
    monkeypatch.setattr(github_client, "shared_http", lambda: client)
    return client


@pytest.mark.parametrize(
    "call",
    [
        lambda c: c.list_branches("acme/shop", "tok"),
        lambda c: c.get_contents("acme/shop", "app", "main", "tok"),
        lambda c: c.get_file_content("acme/shop", "app/main.py", "main", "tok"),
    ],
)
async def test_network_failure_is_502(unreachable, call):
    with pytest.raises(ApiError) as e:
        await call(github_client.GitHubAppClient())
    assert e.value.status == 502 and e.value.code == "GITHUB_ERROR"
