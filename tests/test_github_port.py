"""Tests for _RealGitHubPort and get_github dependency (spec §4.2, F-06 handoff)."""

from app.github_port import RepoInfo, _RealGitHubPort, _Unavailable
from app.models import GithubInstallation, User, new_id


class _FakeApp:
    """Fake GitHubAppClient — no JWTs, no network."""

    def __init__(self):
        self.repos: dict = {}  # full_name → {id, full_name, private, permissions}
        self.branches: dict = {}  # full_name → set[str]
        self.branch_list: dict = {}  # full_name → list[str]
        self.trees: dict = {}  # full_name → list[{path, type}]
        self.files: dict = {}  # (full_name, path) → str content
        self.dirs: dict = {}  # (full_name, path) → list[{name}]

    async def get_installation_token(self, inst_id: int) -> str:
        return "tok"

    async def get_repo(self, full_name: str, token: str) -> dict | None:
        return self.repos.get(full_name)

    async def branch_exists(self, full_name: str, branch: str, token: str) -> bool:
        return branch in self.branches.get(full_name, set())

    async def get_tree(self, full_name: str, ref: str, token: str) -> list[dict]:
        return self.trees.get(full_name, [])

    async def get_file_content(self, full_name: str, path: str, ref: str, token: str) -> str | None:
        return self.files.get((full_name, path))

    async def list_branches(self, full_name: str, token: str) -> list[str]:
        return self.branch_list.get(full_name, [])

    async def get_contents(self, full_name: str, path: str, ref: str, token: str) -> list[dict]:
        return self.dirs.get((full_name, path), [])


def _make_port(fake_app: _FakeApp, installation_ids: list[int] | None = None) -> _RealGitHubPort:
    from app import keys

    enc = keys.encrypt_value("user_token")
    return _RealGitHubPort(
        access_token_enc=enc,
        installation_ids=installation_ids or [42],
        app_client=fake_app,
    )


# ── get_repo ───────────────────────────────────────────────────────────────────


async def test_get_repo_found_returns_repo_info():
    fake = _FakeApp()
    fake.repos["acme/shop"] = {
        "id": 101,
        "full_name": "acme/shop",
        "private": True,
        "permissions": {"push": True},
    }
    port = _make_port(fake)
    result = await port.get_repo("acme/shop")
    assert result == RepoInfo(id=101, full_name="acme/shop", private=True, can_push=True)


async def test_get_repo_not_found_returns_none():
    fake = _FakeApp()
    port = _make_port(fake)
    result = await port.get_repo("acme/missing")
    assert result is None


async def test_get_repo_no_push_permission():
    fake = _FakeApp()
    fake.repos["acme/ro"] = {
        "id": 202,
        "full_name": "acme/ro",
        "private": False,
        "permissions": {"push": False},
    }
    port = _make_port(fake)
    result = await port.get_repo("acme/ro")
    assert result is not None
    assert result.can_push is False


async def test_get_repo_tries_all_installations():
    fake = _FakeApp()

    orig_get_repo = fake.get_repo
    seen_tokens: list[str] = []

    async def _tracked(full_name: str, token: str) -> dict | None:
        seen_tokens.append(token)
        return await orig_get_repo(full_name, token)

    fake.get_repo = _tracked  # type: ignore[method-assign]

    async def _token(inst_id: int) -> str:
        return f"tok_{inst_id}"

    fake.get_installation_token = _token  # type: ignore[method-assign]

    fake.repos["acme/shop"] = {
        "id": 101,
        "full_name": "acme/shop",
        "private": False,
        "permissions": {"push": True},
    }
    port = _make_port(fake, installation_ids=[1, 2, 3])
    result = await port.get_repo("acme/shop")
    assert result is not None
    # First call uses installation token; final call uses the user's personal token.
    assert seen_tokens[0] == "tok_1"
    assert seen_tokens[-1] == "user_token"


async def test_get_repo_falls_back_to_inst_permissions_when_user_token_fails():
    """If the user's personal token cannot reach the repo, App-level permissions are used."""
    from app.errors import ApiError

    fake = _FakeApp()
    fake.repos["acme/shop"] = {
        "id": 101,
        "full_name": "acme/shop",
        "private": True,
        "permissions": {"push": True},
    }
    orig_get_repo = fake.get_repo

    _USER_TOK = "user_token"  # noqa: S105

    async def _user_token_fails(full_name: str, token: str) -> dict | None:
        if token == _USER_TOK:
            raise ApiError(502, "GITHUB_ERROR", "token expired")
        return await orig_get_repo(full_name, token)

    fake.get_repo = _user_token_fails  # type: ignore[method-assign]
    port = _make_port(fake)
    result = await port.get_repo("acme/shop")
    assert result is not None
    assert result.can_push is True  # falls back to App-level push=True


# ── branch_exists ──────────────────────────────────────────────────────────────


async def test_branch_exists_true():
    fake = _FakeApp()
    fake.branches["acme/shop"] = {"main", "develop"}
    port = _make_port(fake)
    assert await port.branch_exists("acme/shop", "main") is True


async def test_branch_exists_false():
    fake = _FakeApp()
    fake.branches["acme/shop"] = {"main"}
    port = _make_port(fake)
    assert await port.branch_exists("acme/shop", "nonexistent") is False


# ── find_fastapi_app ───────────────────────────────────────────────────────────


async def test_find_fastapi_app_found():
    fake = _FakeApp()
    fake.trees["acme/shop"] = [{"path": "app/main.py", "type": "blob"}]
    fake.files[("acme/shop", "app/main.py")] = "from fastapi import FastAPI\napp = FastAPI()\n"
    port = _make_port(fake)
    result = await port.find_fastapi_app("acme/shop", "main")
    assert result == "app/main.py"


async def test_find_fastapi_app_not_found_no_fastapi_in_code():
    fake = _FakeApp()
    fake.trees["acme/shop"] = [{"path": "app/main.py", "type": "blob"}]
    fake.files[("acme/shop", "app/main.py")] = "print('hello')\n"
    port = _make_port(fake)
    result = await port.find_fastapi_app("acme/shop", "main")
    assert result is None


async def test_find_fastapi_app_skips_apps_it_cannot_edit_and_prefers_module_level():
    fake = _FakeApp()
    files = {
        "a.py": "def make():\n    return FastAPI()\n",
        "b.py": "def create_app():\n    app = FastAPI()\n    return app\n",
        "c.py": "app = FastAPI()\n",
    }
    fake.files = {("acme/shop", p): text for p, text in files.items()}
    for paths, expected in [("abc", "c.py"), ("ab", "b.py"), ("a", None)]:
        fake.trees["acme/shop"] = [{"path": f"{p}.py", "type": "blob"} for p in paths]
        assert await _make_port(fake).find_fastapi_app("acme/shop", "main") == expected


async def test_find_fastapi_app_no_py_files():
    fake = _FakeApp()
    fake.trees["acme/shop"] = [{"path": "README.md", "type": "blob"}]
    port = _make_port(fake)
    result = await port.find_fastapi_app("acme/shop", "main")
    assert result is None


async def test_find_fastapi_app_skips_tree_entries():
    fake = _FakeApp()
    fake.trees["acme/shop"] = [
        {"path": "app", "type": "tree"},  # directory — skipped
        {"path": "app/main.py", "type": "blob"},
    ]
    fake.files[("acme/shop", "app/main.py")] = "app = FastAPI()\n"
    port = _make_port(fake)
    result = await port.find_fastapi_app("acme/shop", "main")
    assert result == "app/main.py"


# ── list_dir ───────────────────────────────────────────────────────────────────


async def test_list_branches_returns_names():
    fake = _FakeApp()
    fake.branch_list["acme/shop"] = ["main", "develop", "feature/x"]
    port = _make_port(fake)
    result = await port.list_branches("acme/shop")
    assert result == ["main", "develop", "feature/x"]


async def test_list_dir_returns_names():
    fake = _FakeApp()
    fake.dirs[("acme/shop", "obot_rag/data")] = [{"name": "pets"}, {"name": "food"}]
    port = _make_port(fake)
    result = await port.list_dir("acme/shop", "main", "obot_rag/data")
    assert result == ["pets", "food"]


async def test_list_dir_returns_empty_list_when_path_missing():
    fake = _FakeApp()
    port = _make_port(fake)
    result = await port.list_dir("acme/shop", "main", "obot_rag/data")
    assert result == []


# ── get_github dependency ──────────────────────────────────────────────────────


async def test_get_github_returns_unavailable_when_no_app_id(monkeypatch):
    from app.config import get_settings
    from app.github_port import _build_port

    monkeypatch.delenv("GITHUB_APP_ID", raising=False)
    get_settings.cache_clear()
    try:
        user = User(
            user_id=new_id("u_"),
            github_id=1,
            github_login="test",
            name="Test",
        )
        result = _build_port(user, [])
        assert isinstance(result, _Unavailable)
    finally:
        get_settings.cache_clear()


async def test_get_github_returns_unavailable_when_no_access_token(monkeypatch):
    from app.config import get_settings
    from app.github_port import _build_port

    monkeypatch.setenv("GITHUB_APP_ID", "12345")
    get_settings.cache_clear()
    try:
        user = User(
            user_id=new_id("u_"),
            github_id=1,
            github_login="test",
            name="Test",
            github_access_token_enc=None,
        )
        result = _build_port(user, [])
        assert isinstance(result, _Unavailable)
    finally:
        get_settings.cache_clear()


async def test_get_github_returns_real_port_when_configured(monkeypatch):
    from app import keys
    from app.config import get_settings
    from app.github_port import _build_port, _RealGitHubPort

    monkeypatch.setenv("GITHUB_APP_ID", "12345")
    monkeypatch.setenv("GITHUB_PRIVATE_KEY", "dummy")
    get_settings.cache_clear()
    try:
        enc = keys.encrypt_value("gh_token")
        user = User(
            user_id=new_id("u_"),
            github_id=1,
            github_login="test",
            name="Test",
            github_access_token_enc=enc,
        )
        from app.models import utcnow

        inst = GithubInstallation(
            installation_id=99,
            user_id=user.user_id,
            account="acme",
            updated_at=utcnow(),
        )
        result = _build_port(user, [inst])
        assert isinstance(result, _RealGitHubPort)
    finally:
        get_settings.cache_clear()


async def test_repo_calls_use_the_installation_that_sees_the_repo():
    fake = _FakeApp()
    fake.repos["acme/shop"] = {
        "id": 1,
        "full_name": "acme/shop",
        "private": False,
        "permissions": {"push": True},
    }
    fake.get_installation_token = lambda i: _async(f"tok_{i}")  # type: ignore[method-assign]

    async def _get_repo(full_name: str, token: str) -> dict | None:
        return fake.repos.get(full_name) if token.endswith("_2") else None

    seen: list[str] = []

    async def _branch_exists(full_name: str, branch: str, token: str) -> bool:
        seen.append(token)
        return True

    fake.get_repo = _get_repo  # type: ignore[method-assign]
    fake.branch_exists = _branch_exists  # type: ignore[method-assign]
    port = _make_port(fake, installation_ids=[1, 2])
    assert await port.branch_exists("acme/shop", "main") is True
    assert seen == ["tok_2"]


async def _async(v):
    return v


async def test_find_fastapi_app_survives_one_failing_file_and_skips_venv():
    from app.errors import ApiError

    fake = _FakeApp()
    fake.trees["acme/shop"] = [
        {"path": ".venv/lib/x.py", "type": "blob"},
        {"path": "bad.py", "type": "blob"},
        {"path": "app/main.py", "type": "blob"},
    ]
    fake.files[("acme/shop", "app/main.py")] = "app = FastAPI()\n"
    fake.files[("acme/shop", ".venv/lib/x.py")] = "app = FastAPI()\n"
    orig = fake.get_file_content

    async def _flaky(full_name, path, ref, token):
        if path == "bad.py":
            raise ApiError(502, "GITHUB_ERROR", "x")
        return await orig(full_name, path, ref, token)

    fake.get_file_content = _flaky  # type: ignore[method-assign]
    assert await _make_port(fake).find_fastapi_app("acme/shop", "main") == "app/main.py"


async def test_find_fastapi_app_outage_is_not_reported_as_no_app():
    import pytest

    from app.errors import GitHubUnreachable

    fake = _FakeApp()
    fake.trees["acme/shop"] = [{"path": "main.py", "type": "blob"}]

    async def _down(*_a):
        raise GitHubUnreachable()

    fake.get_file_content = _down  # type: ignore[method-assign]
    with pytest.raises(GitHubUnreachable):
        await _make_port(fake).find_fastapi_app("acme/shop", "main")
