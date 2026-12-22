"""Tests for GET /github/repos, GET /github/repos/{owner}/{repo}/branches,
GET /github/app/setup (spec F-06, §7.3 endpoints 11, 12, 41)."""

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app import keys
from app.github_port import RepoInfo
from app.models import GithubInstallation, Rag, User, new_id, utcnow
from tests.conftest import make_user, sign_in


class _FakeApp:
    """Fake GitHubAppClient — no JWTs, no network."""

    def __init__(self):
        self.user_installations: list[dict] = [
            {"id": 101, "account": {"login": "acme"}, "app_repositories_count": 1}
        ]
        self.inst_repos: dict[int, list[dict]] = {
            101: [
                {
                    "id": 42,
                    "full_name": "acme/shop-api",
                    "default_branch": "main",
                    "private": True,
                    "language": "Python",
                    "pushed_at": "2026-12-10T05:00:00Z",
                }
            ]
        }

    async def get_user_installations(self, user_token: str) -> list[dict]:
        return self.user_installations

    async def get_installation_repos(self, installation_id: int, user_token: str) -> list[dict]:
        return self.inst_repos.get(installation_id, [])

    async def get_installation_token(self, installation_id: int) -> str:
        return f"inst_tok_{installation_id}"

    async def list_branches(self, full_name: str, token: str) -> list[str]:
        return ["main", "dev"]


_DEFAULT_REPO = RepoInfo(id=42, full_name="acme/shop-api", private=True, can_push=True)
_NO_REPO = object()  # sentinel: explicitly "return None from get_repo"


class _FakePort:
    """Fake GitHubPort — no network."""

    def __init__(
        self,
        *,
        repo: RepoInfo | object | None = _DEFAULT_REPO,
        branches: list[str] | None = None,
        fastapi_app: str | None = None,
    ):
        self._repo = repo  # _NO_REPO → always None; RepoInfo → match by full_name
        self._branches = branches if branches is not None else ["main", "dev"]
        self._fastapi_app = fastapi_app

    async def get_repo(self, full_name: str) -> RepoInfo | None:
        if self._repo is _NO_REPO or self._repo is None:
            return None
        repo = self._repo
        assert isinstance(repo, RepoInfo)
        return repo if repo.full_name == full_name else None

    async def branch_exists(self, full_name: str, branch: str) -> bool:
        return True

    async def find_fastapi_app(self, full_name: str, ref: str) -> str | None:
        return self._fastapi_app

    async def list_branches(self, full_name: str) -> list[str]:
        return self._branches

    async def list_dir(self, full_name: str, ref: str, path: str) -> list[str]:
        return []


# ── helpers ────────────────────────────────────────────────────────────────────


async def _make_gh_user(db: AsyncSession, *, with_installation: bool = True) -> User:
    """GitHub-connected user, optionally with installation 101 in DB."""
    enc = keys.encrypt_value("gh_access_token")
    user = User(
        user_id=new_id("u_"),
        github_id=99001,
        github_login="alice",
        name="Alice",
        github_access_token_enc=enc,
    )
    db.add(user)
    if with_installation:
        db.add(
            GithubInstallation(
                installation_id=101,
                user_id=user.user_id,
                account="acme",
                updated_at=utcnow(),
            )
        )
    await db.commit()
    return user


def _override_deps(app, fake_app: _FakeApp, fake_port: _FakePort) -> None:
    from app.github_port import get_github
    from app.routers.github import get_app_client

    app.dependency_overrides[get_app_client] = lambda: fake_app
    app.dependency_overrides[get_github] = lambda: fake_port


# ── GET /github/repos ──────────────────────────────────────────────────────────


async def test_list_repos_no_github_identity(app, db, client):
    """DataGSM-only user → github_connected: false."""
    user = User(
        user_id=new_id("u_"),
        github_id=None,
        datagsm_id="dgsm_001",
        name="Bob",
    )
    db.add(user)
    await db.commit()
    si = await sign_in(db, client, user)

    r = await si.client.get("/github/repos")
    assert r.status_code == 200
    data = r.json()
    assert data["github_connected"] is False
    assert data["repos"] == []
    assert "connect_url" in data
    assert "install_url" in data


async def test_list_repos_no_token(app, db, client):
    """GitHub id set but token missing (revoked/expired) → github_connected: false."""
    user = User(
        user_id=new_id("u_"),
        github_id=99002,
        github_login="carol",
        name="Carol",
        github_access_token_enc=None,
    )
    db.add(user)
    await db.commit()
    si = await sign_in(db, client, user)

    r = await si.client.get("/github/repos")
    assert r.status_code == 200
    data = r.json()
    assert data["repos"] == []
    assert data["github_connected"] is False
    assert "connect_url" in data
    assert "install_url" in data


async def test_list_repos_no_installations(app, db, client):
    """Has token but no installations → repos: [], install_url."""
    user = await _make_gh_user(db, with_installation=False)
    _override_deps(app, _FakeApp(), _FakePort())
    si = await sign_in(db, client, user)

    r = await si.client.get("/github/repos")
    assert r.status_code == 200
    data = r.json()
    assert data["repos"] == []
    assert "install_url" in data


async def test_list_repos_returns_repo_fields(app, db, client):
    """Normal case: all required fields present in each repo."""
    user = await _make_gh_user(db)
    fake_port = _FakePort(fastapi_app="app/main.py")
    _override_deps(app, _FakeApp(), fake_port)
    si = await sign_in(db, client, user)

    r = await si.client.get("/github/repos")
    assert r.status_code == 200
    data = r.json()
    assert len(data["repos"]) == 1
    repo = data["repos"][0]
    assert repo["full_name"] == "acme/shop-api"
    assert repo["default_branch"] == "main"
    assert repo["private"] is True
    assert repo["language"] == "Python"
    assert repo["fastapi_app"] == "app/main.py"
    assert repo["pushed_at"] == "2026-12-10T05:00:00Z"
    assert repo["recently_used"] is False
    assert "install_url" in data


async def test_list_repos_fastapi_app_null(app, db, client):
    """When find_fastapi_app returns None, fastapi_app field is null."""
    user = await _make_gh_user(db)
    _override_deps(app, _FakeApp(), _FakePort(fastapi_app=None))
    si = await sign_in(db, client, user)

    r = await si.client.get("/github/repos")
    assert r.status_code == 200
    assert r.json()["repos"][0]["fastapi_app"] is None


async def test_list_repos_recently_used(app, db, client):
    """Repo targeted by a user's RAG is marked recently_used: true."""
    user = await _make_gh_user(db)
    # Create a RAG that targets GitHub repo id=42
    rag = Rag(
        rag_id=new_id("rag_"),
        user_id=user.user_id,
        name="shop",
        status="draft",
        embedding_mode="obot",
        target_repo_id=42,
    )
    db.add(rag)
    await db.commit()

    _override_deps(app, _FakeApp(), _FakePort())
    si = await sign_in(db, client, user)

    r = await si.client.get("/github/repos")
    assert r.status_code == 200
    assert r.json()["repos"][0]["recently_used"] is True


async def test_list_repos_q_filter(app, db, client):
    """q parameter filters by full_name substring."""
    user = await _make_gh_user(db)
    fake_a = _FakeApp()
    fake_a.inst_repos = {
        101: [
            {
                "id": 42,
                "full_name": "acme/shop-api",
                "default_branch": "main",
                "private": False,
                "language": "Python",
                "pushed_at": "2026-12-10T00:00:00Z",
            },
            {
                "id": 43,
                "full_name": "acme/blog",
                "default_branch": "main",
                "private": False,
                "language": "Python",
                "pushed_at": "2026-12-09T00:00:00Z",
            },
        ]
    }
    _override_deps(app, fake_a, _FakePort())
    si = await sign_in(db, client, user)

    r = await si.client.get("/github/repos", params={"q": "shop"})
    assert r.status_code == 200
    repos = r.json()["repos"]
    assert len(repos) == 1
    assert repos[0]["full_name"] == "acme/shop-api"


async def test_list_repos_requires_auth(client):
    """Unauthenticated request → 401."""
    r = await client.get("/github/repos")
    assert r.status_code == 401


# ── GET /github/repos/{owner}/{repo}/branches ──────────────────────────────────


async def test_list_branches_returns_branches(app, db, client):
    """Accessible repo → 200 with branch list."""
    user = await make_user(db)
    _override_deps(
        app,
        _FakeApp(),
        _FakePort(branches=["main", "dev", "feature/x"]),
    )
    si = await sign_in(db, client, user)

    r = await si.client.get("/github/repos/acme/shop-api/branches")
    assert r.status_code == 200
    assert r.json() == {"branches": ["main", "dev", "feature/x"]}


async def test_list_branches_no_access_returns_403(app, db, client):
    """Repo not accessible → 403."""
    user = await make_user(db)
    _override_deps(app, _FakeApp(), _FakePort(repo=_NO_REPO))
    si = await sign_in(db, client, user)

    r = await si.client.get("/github/repos/acme/private-repo/branches")
    assert r.status_code == 403


async def test_list_branches_requires_auth(client):
    r = await client.get("/github/repos/acme/shop/branches")
    assert r.status_code == 401


# ── GET /github/app/setup ──────────────────────────────────────────────────────


@pytest.fixture
def setup_app(app, db):
    """App with fake_app overriding get_app_client for setup tests."""
    fake_a = _FakeApp()
    from app.routers.github import get_app_client

    app.dependency_overrides[get_app_client] = lambda: fake_a
    return app, fake_a


async def test_app_setup_adds_installation(setup_app, db, client):
    """Setup endpoint upserts new installation returned by GitHub API."""
    app, fake_a = setup_app
    user = await _make_gh_user(db, with_installation=False)
    fake_a.user_installations = [
        {"id": 202, "account": {"login": "new-org"}, "app_repositories_count": 5}
    ]
    si = await sign_in(db, client, user)

    r = await si.client.get("/github/app/setup", follow_redirects=False)
    assert r.status_code == 302

    result = await db.execute(
        select(GithubInstallation).where(GithubInstallation.user_id == user.user_id)
    )
    installations = result.scalars().all()
    assert len(installations) == 1
    assert installations[0].installation_id == 202
    assert installations[0].account == "new-org"


async def test_app_setup_removes_deleted_installation(setup_app, db, client):
    """Setup removes installations no longer returned by GitHub API."""
    app, fake_a = setup_app
    user = await _make_gh_user(db, with_installation=True)  # has installation 101
    fake_a.user_installations = []  # GitHub reports no installations
    si = await sign_in(db, client, user)

    r = await si.client.get("/github/app/setup", follow_redirects=False)
    assert r.status_code == 302

    result = await db.execute(
        select(GithubInstallation).where(GithubInstallation.user_id == user.user_id)
    )
    assert result.scalars().all() == []


async def test_app_setup_redirects_to_next(setup_app, db, client):
    """Redirects to `next` param when it's a valid relative URL."""
    app, _ = setup_app
    user = await make_user(db)
    si = await sign_in(db, client, user)

    r = await si.client.get("/github/app/setup", params={"next": "/wizard"}, follow_redirects=False)
    assert r.status_code == 302
    assert r.headers["location"] == "/wizard"


async def test_app_setup_returns_to_state_with_setup_action(setup_app, db, client):
    """GitHub echoes the install link's `state`: back to the wizard step, not the home page."""
    app, fake_a = setup_app
    user = await _make_gh_user(db, with_installation=False)
    si = await sign_in(db, client, user)
    params = {"installation_id": 202, "setup_action": "install", "state": "/bots/new/repo"}
    r = await si.client.get("/github/app/setup", params=params, follow_redirects=False)
    assert r.status_code == 302
    assert r.headers["location"] == "/bots/new/repo?setup_action=install"


async def test_app_setup_next_wins_over_state_and_joins_query(setup_app, db, client):
    app, fake_a = setup_app
    user = await _make_gh_user(db, with_installation=False)
    si = await sign_in(db, client, user)
    params = {"setup_action": "update", "next": "/settings?tab=github", "state": "/bots/new/repo"}
    r = await si.client.get("/github/app/setup", params=params, follow_redirects=False)
    assert r.headers["location"] == "/settings?tab=github&setup_action=update"


async def test_app_setup_ignores_unsafe_state(setup_app, db, client):
    app, fake_a = setup_app
    user = await _make_gh_user(db, with_installation=False)
    si = await sign_in(db, client, user)
    params = {"setup_action": "install", "state": "//evil.com"}
    r = await si.client.get("/github/app/setup", params=params, follow_redirects=False)
    assert r.headers["location"] == "/"


async def test_app_setup_redirects_to_root_by_default(setup_app, db, client):
    """Redirects to / when no `next` param."""
    app, _ = setup_app
    user = await make_user(db)
    si = await sign_in(db, client, user)

    r = await si.client.get("/github/app/setup", follow_redirects=False)
    assert r.status_code == 302
    assert r.headers["location"] == "/"


async def test_app_setup_ignores_external_next(setup_app, db, client):
    """Protocol-relative URLs in `next` are ignored → redirect to /."""
    app, _ = setup_app
    user = await make_user(db)
    si = await sign_in(db, client, user)

    r = await si.client.get(
        "/github/app/setup", params={"next": "//evil.com/steal"}, follow_redirects=False
    )
    assert r.status_code == 302
    assert r.headers["location"] == "/"


async def test_app_setup_backslash_next_ignored(setup_app, db, client):
    """`next` with backslash (browser-normalized open-redirect) → redirect to /."""
    app, _ = setup_app
    user = await make_user(db)
    si = await sign_in(db, client, user)

    r = await si.client.get(
        "/github/app/setup", params={"next": "/\\evil.com"}, follow_redirects=False
    )
    assert r.status_code == 302
    assert r.headers["location"] == "/"


async def test_app_setup_no_token_still_redirects(setup_app, db, client):
    """DataGSM-only user (no GitHub token) still gets the 302 redirect."""
    app, _ = setup_app
    user = User(
        user_id=new_id("u_"),
        github_id=None,
        datagsm_id="dgsm_002",
        name="Dave",
        github_access_token_enc=None,
    )
    db.add(user)
    await db.commit()
    si = await sign_in(db, client, user)

    r = await si.client.get("/github/app/setup", follow_redirects=False)
    assert r.status_code == 302
    assert r.headers["location"] == "/"


async def test_app_setup_requires_auth(client):
    r = await client.get("/github/app/setup", follow_redirects=False)
    assert r.status_code == 401


async def test_expired_user_token_asks_for_login_instead_of_502(app, db, client):
    from app.errors import ApiError

    class _Expired(_FakeApp):
        async def get_installation_repos(self, *_a):
            raise ApiError(401, "GITHUB_TOKEN_INVALID", "x")

    user = await _make_gh_user(db)
    _override_deps(app, _Expired(), _FakePort())
    si = await sign_in(db, client, user)

    r = await si.client.get("/github/repos")
    assert r.status_code == 200
    assert r.json()["github_connected"] is False
    assert r.json()["connect_url"] == "/auth/github/login"
