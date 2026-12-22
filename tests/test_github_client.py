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


async def test_outage_is_502_through_the_port_not_403(unreachable, monkeypatch):
    from app import keys
    from app.github_port import _RealGitHubPort

    monkeypatch.setattr(github_client.GitHubAppClient, "_make_jwt", lambda self: "jwt")
    port = _RealGitHubPort(keys.encrypt_value("tok"), [1, 2], github_client.GitHubAppClient())
    with pytest.raises(ApiError) as e:
        await port.get_repo("acme/shop")  # before: None, which callers turn into 403
    assert e.value.status == 502 and e.value.message == "GitHub에 연결하지 못했어요"


async def test_401_is_a_login_problem_only_for_the_user_token(monkeypatch):
    import httpx
    import pytest

    from app import github_client
    from app.errors import ApiError

    async def _send_401(*_a, **_k):
        return httpx.Response(401, json={"message": "Bad credentials"})

    monkeypatch.setattr(github_client, "_send", _send_401)
    client = github_client.GitHubAppClient()
    with pytest.raises(ApiError) as repos:
        await client.get_installation_repos(1, "user-tok")
    assert repos.value.code == "GITHUB_TOKEN_INVALID"
    with pytest.raises(ApiError) as branches:
        await client.list_branches("acme/shop", "inst-tok")
    assert (branches.value.status, branches.value.code) == (502, "GITHUB_ERROR")
