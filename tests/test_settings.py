"""Settings and GitHub installations of the settings screen (spec F-18, §7.3 #34–36)."""

import pytest

from app import keys
from app.errors import ApiError
from app.models import GithubInstallation
from app.routers.github import get_app_client
from tests.conftest import make_user, sign_in

DEFAULTS = {
    "default_embedding": "obot",
    "default_llm": "claude",
    "pr_branch": "obot/setup",
    "theme": "system",
}


async def test_settings_start_with_defaults_and_patch_changes_only_what_was_sent(user_client):
    c = user_client.client
    assert (await c.get("/users/me/settings")).json() == DEFAULTS
    r = await c.patch("/users/me/settings", json={"default_llm": "openai"})
    assert (r.status_code, r.json()) == (200, DEFAULTS | {"default_llm": "openai"})
    await c.patch("/users/me/settings", json={"pr_branch": "obot/my-bot"})
    expected = DEFAULTS | {"default_llm": "openai", "pr_branch": "obot/my-bot"}
    assert (await c.get("/users/me/settings")).json() == expected


async def test_settings_belong_to_one_user(db, client, user_client):
    await client.patch("/users/me/settings", json={"theme": "dark"})
    await sign_in(db, client, await make_user(db, login="bob"))
    assert (await client.get("/users/me/settings")).json() == DEFAULTS


@pytest.mark.parametrize(
    "body",
    [{"pr_branch": "main"}, {"default_llm": "nope"}, {"theme": None}, {"api_key": "x"}],
)
async def test_bad_settings_are_rejected(user_client, body):
    r = await user_client.client.patch("/users/me/settings", json=body)
    assert r.status_code == 400
    assert (await user_client.client.get("/users/me/settings")).json() == DEFAULTS


async def test_settings_need_login_and_csrf(client, user_client):
    del client.headers["X-OBot-CSRF"]
    assert (await client.patch("/users/me/settings", json={"theme": "dark"})).status_code == 403
    client.cookies.clear()
    assert (await client.get("/users/me/settings")).status_code == 401
    assert (await client.get("/github/installations")).status_code == 401


async def test_installations_count_repos_and_keep_the_last_count_when_github_fails(app, db, client):
    user, other = await make_user(db), await make_user(db, login="bob")
    user.github_access_token_enc = keys.encrypt_value("ghu_x")
    db.add(GithubInstallation(installation_id=1, user_id=user.user_id, account="acme"))
    db.add(GithubInstallation(installation_id=2, user_id=other.user_id, account="secret-org"))
    await sign_in(db, client, user)

    class _App:
        down = False

        async def get_installation_repos(self, installation_id, _token):
            if self.down:
                raise ApiError(401, "GITHUB_TOKEN_INVALID", "x")
            assert installation_id == 1
            return [{"id": 1}, {"id": 2}, {"id": 3}]

    fake = _App()
    app.dependency_overrides[get_app_client] = lambda: fake
    for down in (False, True):
        fake.down = down
        r = await client.get("/github/installations")
        assert r.status_code == 200
        assert r.json()["installations"] == [{"account": "acme", "repo_count": 3}]
        assert r.json()["install_url"].endswith("/installations/new")


async def test_no_installations_is_an_empty_list(user_client):
    r = await user_client.client.get("/github/installations")
    assert r.json()["installations"] == []


async def test_one_failing_installation_does_not_hide_the_counts_of_the_others(app, db, client):
    user = await make_user(db)
    user.github_access_token_enc = keys.encrypt_value("ghu_x")
    for inst_id, account in ((1, "a-suspended"), (2, "b-removed-meanwhile"), (3, "c-ok")):
        db.add(GithubInstallation(installation_id=inst_id, user_id=user.user_id, account=account))
    await sign_in(db, client, user)

    class _App:
        async def get_installation_repos(self, installation_id, _token):
            if installation_id == 1:
                raise ApiError(502, "GITHUB_ERROR", "x")
            if installation_id == 2:  # the webhook deletes the row while GitHub answers
                await db.delete(await db.get(GithubInstallation, 2))
                await db.commit()
            return [{"id": 1}]

    app.dependency_overrides[get_app_client] = lambda: _App()
    r = await client.get("/github/installations")
    assert r.status_code == 200
    assert [i["repo_count"] for i in r.json()["installations"]] == [0, 1, 1]
