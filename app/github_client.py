"""GitHub App HTTP client: JWT auth, installation tokens, repo/tree/content APIs (spec §4.2)."""

import base64
import time
from urllib.parse import quote

import httpx
import jwt

from app.config import get_settings
from app.errors import ApiError

_GH_API = "https://api.github.com"
_GH_ACCEPT = "application/vnd.github.v3+json"


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"token {token}", "Accept": _GH_ACCEPT}


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}", "Accept": _GH_ACCEPT}


def _encode(segment: str) -> str:
    return quote(segment, safe="")


class GitHubAppClient:
    """Stateless helper: one instance per request is fine (no connection pool state)."""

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
        async with httpx.AsyncClient() as client:
            r = await client.post(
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
        async with httpx.AsyncClient() as client:
            r = await client.get(
                f"{_GH_API}/repos/{_encode(owner)}/{_encode(repo)}/installation", headers=headers
            )
            if r.status_code != 200:
                raise ApiError(502, "GITHUB_ERROR", "GitHub App이 이 레포에 설치되어 있지 않아요")
            r = await client.post(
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
        async with httpx.AsyncClient() as client:
            r = await client.get(
                f"{_GH_API}/user/installations",
                headers=_auth(user_token),
                params={"per_page": 100},
            )
        if r.status_code != 200:
            raise ApiError(502, "GITHUB_ERROR", "GitHub 설치 목록을 가져오지 못했어요")
        return r.json().get("installations", [])

    async def get_installation_repos(self, installation_id: int, user_token: str) -> list[dict]:
        async with httpx.AsyncClient() as client:
            r = await client.get(
                f"{_GH_API}/user/installations/{installation_id}/repositories",
                headers=_auth(user_token),
                params={"per_page": 100},
            )
        if r.status_code != 200:
            raise ApiError(502, "GITHUB_ERROR", "GitHub 저장소 목록을 가져오지 못했어요")
        return r.json().get("repositories", [])

    async def get_repo(self, full_name: str, token: str) -> dict | None:
        owner, repo = full_name.split("/", 1)
        async with httpx.AsyncClient() as client:
            r = await client.get(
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
        async with httpx.AsyncClient() as client:
            r = await client.get(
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
        async with httpx.AsyncClient() as client:
            r = await client.get(
                f"{_GH_API}/repos/{_encode(owner)}/{_encode(repo)}/git/trees/{_encode(ref)}",
                headers=_auth(token),
                params={"recursive": "1"},
            )
        if r.status_code != 200:
            raise ApiError(502, "GITHUB_ERROR", "GitHub 파일 트리를 가져오지 못했어요")
        return r.json().get("tree", [])

    async def get_file_content(self, full_name: str, path: str, ref: str, token: str) -> str | None:
        owner, repo = full_name.split("/", 1)
        async with httpx.AsyncClient() as client:
            r = await client.get(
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
        async with httpx.AsyncClient() as client:
            r = await client.get(
                f"{_GH_API}/repos/{_encode(owner)}/{_encode(repo)}/branches",
                headers=_auth(token),
                params={"per_page": 100},
            )
        if r.status_code != 200:
            raise ApiError(502, "GITHUB_ERROR", "GitHub 브랜치 목록을 가져오지 못했어요")
        return [b["name"] for b in r.json()]

    async def get_contents(self, full_name: str, path: str, ref: str, token: str) -> list[dict]:
        owner, repo = full_name.split("/", 1)
        async with httpx.AsyncClient() as client:
            r = await client.get(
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
