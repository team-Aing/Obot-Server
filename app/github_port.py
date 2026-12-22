"""What Task 1 needs from GitHub, as an interface (spec §14 handoff "GitHub installation-token
helper"). Task 2 implements it with the GitHub App (installation tokens, §4.2); tests use a fake.
Until then `get_github` answers 502 GITHUB_ERROR so nothing pretends to work."""

import asyncio
from dataclasses import dataclass
from typing import Protocol

from fastapi import Depends
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app import github_token, keys
from app.auth import current_user
from app.db import get_session
from app.errors import ApiError, GitHubUnreachable
from app.fastapi_app import AppStatement, find_app
from app.models import GithubInstallation, User

_SKIP_DIRS = {".venv", "venv", "node_modules", "site-packages", "tests", "test", "migrations"}
_MAX_SCAN = 200  # shortcut: huge repos only get their shallowest 200 .py files scanned
_SCAN_CONCURRENCY = 8


@dataclass(frozen=True)
class RepoInfo:
    id: int  # GitHub repo id: stable across renames and case changes
    full_name: str
    private: bool
    can_push: bool  # the App installation can write contents (§4.2)


class GitHubPort(Protocol):
    """Contract for implementations (Task 2):
    - Building the port (the `get_github` dependency) must not raise for a GitHub problem:
      FastAPI runs it before the endpoint's own 404 / 403 checks (§4.3, F-02 AC6). Its only GitHub
      call is the best-effort token renewal (app.github_token).
    - Methods run after the endpoint released its transaction: copy the user fields the port needs
      (e.g. github_id) when it is built rather than lazy-loading them from the ORM object later.
    - Failures raise ApiError(502, "GITHUB_ERROR", ...) with no token, URL or response body in the
      message (§10). Path segments (repo, branch, path) must be URL-encoded.
    """

    async def get_repo(self, full_name: str) -> RepoInfo | None:
        """The repo if one of the user's App installations reaches it, else None."""

    async def branch_exists(self, full_name: str, branch: str) -> bool: ...

    async def find_fastapi_app(self, full_name: str, ref: str) -> str | None:
        """Path of the file whose `app = FastAPI()` can take the router lines (F-06), or None."""

    async def list_branches(self, full_name: str) -> list[str]:
        """Branch names for `full_name` (F-06)."""

    async def list_dir(self, full_name: str, ref: str, path: str) -> list[str]:
        """Entry names directly under `path` at `ref`; [] if the path does not exist."""


class _Unavailable:
    """Placeholder until Task 2 ships the GitHub App client: every call answers 502."""

    def __getattr__(self, name: str):
        async def unavailable(*_args, **_kwargs):
            raise ApiError(502, "GITHUB_ERROR", "GitHub 연동이 아직 준비되지 않았어요")

        return unavailable


class _RealGitHubPort:
    """Real GitHubPort backed by GitHub App installation tokens (§4.2).

    Constructed from already-loaded user data and installation list so methods can run
    after the ORM session is closed (spec §14 contract: no ORM access inside methods).
    """

    def __init__(
        self,
        access_token_enc: str,
        installation_ids: list[int],
        app_client,  # GitHubAppClient — typed as Any to avoid circular import in tests
    ) -> None:
        self._token = keys.decrypt_value(access_token_enc)
        self._installation_ids = installation_ids
        self._app = app_client
        self._repo_cache: dict[str, tuple[str, dict]] = {}

    async def _repo_access(self, full_name: str) -> tuple[str, dict] | None:
        """Token + repo data from the installation that can actually see `full_name`."""
        if full_name in self._repo_cache:
            return self._repo_cache[full_name]
        for inst_id in self._installation_ids:
            try:
                token = await self._app.get_installation_token(inst_id)
                data = await self._app.get_repo(full_name, token)
            except GitHubUnreachable:
                raise  # an outage, not "this installation has no access"
            except ApiError:
                continue
            if data is not None:
                self._repo_cache[full_name] = (token, data)
                return token, data
        return None

    async def _installation_token(self, full_name: str) -> str:
        """Token of the installation that owns `full_name`; else the first valid one.

        A user can have several installations (personal + orgs); a token from the wrong one
        gets 404 on the repo, which made repo selection fail at random.
        """
        found = await self._repo_access(full_name)
        if found is not None:
            return found[0]
        for inst_id in self._installation_ids:
            try:
                return await self._app.get_installation_token(inst_id)
            except GitHubUnreachable:
                raise
            except ApiError:
                continue
        raise ApiError(502, "GITHUB_ERROR", "GitHub App 설치를 찾을 수 없어요")

    async def get_repo(self, full_name: str) -> RepoInfo | None:
        found = await self._repo_access(full_name)
        if found is None:
            return None
        inst_data = found[1]
        # Use the user's personal token to get *their* actual push permission.
        # Fall back to App-installation permissions when the user token cannot reach the repo
        # (expired, revoked, or private repo not visible to the personal token).
        try:
            user_data = await self._app.get_repo(full_name, self._token)
        except (ApiError, GitHubUnreachable):
            user_data = inst_data
        return RepoInfo(
            id=inst_data["id"],
            full_name=inst_data["full_name"],
            private=inst_data["private"],
            can_push=(user_data or inst_data).get("permissions", {}).get("push", False),
        )

    async def branch_exists(self, full_name: str, branch: str) -> bool:
        token = await self._installation_token(full_name)
        return await self._app.branch_exists(full_name, branch, token)

    async def find_fastapi_app(self, full_name: str, ref: str) -> str | None:
        token = await self._installation_token(full_name)
        tree = await self._app.get_tree(full_name, ref, token)
        paths = sorted(
            (i["path"] for i in tree if i.get("type") == "blob" and i["path"].endswith(".py")),
            key=lambda p: (p.count("/"), p),  # shallow files first: main.py is rarely deep
        )
        paths = [p for p in paths if not _SKIP_DIRS.intersection(p.split("/"))][:_MAX_SCAN]
        sem = asyncio.Semaphore(_SCAN_CONCURRENCY)  # a burst trips GitHub's secondary rate limit

        async def app_in(path: str) -> AppStatement | None:
            async with sem:
                try:
                    content = await self._app.get_file_content(full_name, path, ref, token)
                except GitHubUnreachable:
                    raise  # an outage must surface as 502, not as "no FastAPI app"
                except ApiError:  # one flaky file must not fail the whole detection
                    return None
                return await asyncio.to_thread(find_app, (content or "").removeprefix("\ufeff"))

        apps = await asyncio.gather(*[app_in(p) for p in paths])
        hits = [(app.nested, i) for i, app in enumerate(apps) if app]  # module-level apps first
        return paths[min(hits)[1]] if hits else None

    async def list_branches(self, full_name: str) -> list[str]:
        token = await self._installation_token(full_name)
        return await self._app.list_branches(full_name, token)

    async def list_dir(self, full_name: str, ref: str, path: str) -> list[str]:
        token = await self._installation_token(full_name)
        items = await self._app.get_contents(full_name, path, ref, token)
        return [item["name"] for item in items]


def _build_port(user: User, installations: list[GithubInstallation]) -> GitHubPort:
    """Construct the right port type based on user state and config."""
    from app.config import get_settings
    from app.github_client import GitHubAppClient

    cfg = get_settings()
    if not cfg.github_app_id or not user.github_access_token_enc:
        return _Unavailable()  # type: ignore[return-value]
    return _RealGitHubPort(
        access_token_enc=user.github_access_token_enc,
        installation_ids=[i.installation_id for i in installations],
        app_client=GitHubAppClient(),
    )


async def get_github(
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_session),
) -> GitHubPort:
    await github_token.ensure_fresh(db, user)
    result = await db.execute(
        select(GithubInstallation).where(GithubInstallation.user_id == user.user_id)
    )
    installations = result.scalars().all()
    return _build_port(user, installations)
