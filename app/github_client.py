"""GitHub App HTTP client: JWT auth, installation tokens, repo/tree/content APIs (spec §4.2)."""

import base64
import time
from urllib.parse import quote

import httpx
import jwt

from app.config import get_settings
from app.errors import ApiError, GitHubUnreachable
from app.http import shared_http

_GH_API = "https://api.github.com"
_GH_ACCEPT = "application/vnd.github.v3+json"


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"token {token}", "Accept": _GH_ACCEPT}


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}", "Accept": _GH_ACCEPT}


def _encode(segment: str) -> str:
    return quote(segment, safe="")


async def _send(method: str, url: str, **kw) -> httpx.Response:
    """A network failure is GitHub's fault for the caller too: 502, never a 500."""
    try:
        return await shared_http().request(method, url, **kw)
    except httpx.HTTPError:
        raise GitHubUnreachable() from None


async def refresh_user_token(refresh_token: str) -> dict | None:
    """GitHub's new token response, or None when the refresh token itself is no longer valid."""
    cfg = get_settings()
    r = await _send(
        "POST",
        "https://github.com/login/oauth/access_token",
        headers={"Accept": "application/json"},
        json={
            "client_id": cfg.github_client_id,
            "client_secret": cfg.github_client_secret,
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
        },
    )
    try:
        data = r.json()
    except ValueError:
        data = None
    if isinstance(data, dict):
        if data.get("access_token"):
            return data
        if data.get("error") == "bad_refresh_token":
            return None
    raise ApiError(502, "GITHUB_ERROR", "GitHub 로그인을 갱신하지 못했어요")


_MAX_PAGES = 10  # shortcut: 1000 items per list, raise if anyone really needs more


async def _paged(
    url: str, headers: dict, key: str | None, err: str, *, user_token: bool = False
) -> list:
    """GET every page (100 each) of a GitHub list; `key` names the wrapper field, if any."""
    items: list = []
    for page in range(1, _MAX_PAGES + 1):
        r = await _send("GET", url, headers=headers, params={"per_page": 100, "page": page})
        if (
            r.status_code == 401 and user_token
        ):  # expired/revoked login: the caller asks to re-login
            raise ApiError(401, "GITHUB_TOKEN_INVALID", err)
        if r.status_code != 200:
            raise ApiError(502, "GITHUB_ERROR", err)
        chunk = r.json()[key] if key else r.json()
        items.extend(chunk)
        if len(chunk) < 100:
            break
    return items


class GitHubAppClient:
    """Stateless helper: uses the process-wide HTTP pool (app/http.py); safe for concurrent use."""

    def _make_jwt(self) -> str:
        cfg = get_settings()
        now = int(time.time())
        return jwt.encode(
            {"iat": now - 60, "exp": now + 600, "iss": cfg.github_app_id},
            cfg.github_private_key,
            algorithm="RS256",
        )

    async def get_installation_token(self, installation_id: int) -> str:
        app_jwt = self._make_jwt()
        r = await _send(
            "POST",
            f"{_GH_API}/app/installations/{installation_id}/access_tokens",
            headers=_bearer(app_jwt),
        )
        if r.status_code != 201:
            raise ApiError(502, "GITHUB_ERROR", "GitHub 설치 토큰을 가져오지 못했어요")
        return r.json()["token"]

    async def get_repo_installation_token(self, full_name: str) -> str:
        """App-only token for one repo (PR job, Task 1): found through the repo's installation and
        scoped to that repo with only the permissions the job needs."""
        owner, repo = full_name.split("/", 1)
        headers = _bearer(self._make_jwt())
        r = await _send(
            "GET", f"{_GH_API}/repos/{_encode(owner)}/{_encode(repo)}/installation", headers=headers
        )
        if r.status_code != 200:
            raise ApiError(502, "GITHUB_ERROR", "GitHub App이 이 레포에 설치되어 있지 않아요")
        r = await _send(
            "POST",
            f"{_GH_API}/app/installations/{r.json()['id']}/access_tokens",
            headers=headers,
            json={
                "repositories": [repo],
                "permissions": {"contents": "write", "pull_requests": "write"},
            },
        )
        if r.status_code != 201:
            raise ApiError(502, "GITHUB_ERROR", "GitHub 설치 토큰을 가져오지 못했어요")
        return r.json()["token"]

    async def get_user_installations(self, user_token: str) -> list[dict]:
        r = await _send(
            "GET",
            f"{_GH_API}/user/installations",
            headers=_auth(user_token),
            params={"per_page": 100},
        )
        if r.status_code != 200:
            raise ApiError(502, "GITHUB_ERROR", "GitHub 설치 목록을 가져오지 못했어요")
        return r.json().get("installations", [])

    async def get_installation_repos(self, installation_id: int, user_token: str) -> list[dict]:
        return await _paged(
            f"{_GH_API}/user/installations/{installation_id}/repositories",
            _auth(user_token),
            "repositories",
            "GitHub 저장소 목록을 가져오지 못했어요",
            user_token=True,
        )

    async def get_repo(self, full_name: str, token: str) -> dict | None:
        owner, repo = full_name.split("/", 1)
        r = await _send(
            "GET",
            f"{_GH_API}/repos/{_encode(owner)}/{_encode(repo)}",
            headers=_auth(token),
        )
        if r.status_code == 404:
            return None
        if r.status_code != 200:
            raise ApiError(502, "GITHUB_ERROR", "GitHub 저장소 정보를 가져오지 못했어요")
        return r.json()

    async def branch_exists(self, full_name: str, branch: str, token: str) -> bool:
        owner, repo = full_name.split("/", 1)
        r = await _send(
            "GET",
            f"{_GH_API}/repos/{_encode(owner)}/{_encode(repo)}/branches/{_encode(branch)}",
            headers=_auth(token),
        )
        if r.status_code == 404:
            return False
        if r.status_code != 200:
            raise ApiError(502, "GITHUB_ERROR", "GitHub 브랜치 정보를 가져오지 못했어요")
        return True

    async def get_tree(self, full_name: str, ref: str, token: str) -> list[dict]:
        owner, repo = full_name.split("/", 1)
        r = await _send(
            "GET",
            f"{_GH_API}/repos/{_encode(owner)}/{_encode(repo)}/git/trees/{_encode(ref)}",
            headers=_auth(token),
            params={"recursive": "1"},
        )
        if r.status_code != 200:
            raise ApiError(502, "GITHUB_ERROR", "GitHub 파일 트리를 가져오지 못했어요")
        return r.json().get("tree", [])

    async def get_file_content(self, full_name: str, path: str, ref: str, token: str) -> str | None:
        owner, repo = full_name.split("/", 1)
        r = await _send(
            "GET",
            f"{_GH_API}/repos/{_encode(owner)}/{_encode(repo)}/contents/{path}",
            headers=_auth(token),
            params={"ref": ref},
        )
        if r.status_code == 404:
            return None
        if r.status_code != 200:
            raise ApiError(502, "GITHUB_ERROR", "GitHub 파일 내용을 가져오지 못했어요")
        data = r.json()
        if isinstance(data, list):
            return None
        if data.get("encoding") == "base64":
            return base64.b64decode(data["content"]).decode("utf-8", errors="replace")
        return data.get("content", "")

    async def list_branches(self, full_name: str, token: str) -> list[str]:
        owner, repo = full_name.split("/", 1)
        items = await _paged(
            f"{_GH_API}/repos/{_encode(owner)}/{_encode(repo)}/branches",
            _auth(token),
            None,
            "GitHub 브랜치 목록을 가져오지 못했어요",
        )
        return [b["name"] for b in items]

    async def get_contents(self, full_name: str, path: str, ref: str, token: str) -> list[dict]:
        owner, repo = full_name.split("/", 1)
        r = await _send(
            "GET",
            f"{_GH_API}/repos/{_encode(owner)}/{_encode(repo)}/contents/{path}",
            headers=_auth(token),
            params={"ref": ref},
        )
        if r.status_code == 404:
            return []
        if r.status_code != 200:
            raise ApiError(502, "GITHUB_ERROR", "GitHub 디렉토리 목록을 가져오지 못했어요")
        result = r.json()
        return result if isinstance(result, list) else [result]
