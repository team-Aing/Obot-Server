"""F-06 PUT /rags/{id}/target (#13) against a fake GitHub (§11: no network)."""

from dataclasses import dataclass, field

import pytest
from sqlalchemy import select

from app.github_port import RepoInfo, get_github
from app.models import Bot, Document, Rag, User, new_id
from tests.conftest import make_user, sign_in


@dataclass
class FakeGitHub:
    repos: dict[str, RepoInfo] = field(default_factory=dict)
    branches: dict[str, set[str]] = field(default_factory=dict)
    fastapi: dict[str, str | None] = field(default_factory=dict)
    dirs: dict[tuple[str, str], list[str]] = field(default_factory=dict)
    on_fastapi_lookup: object = None  # hook to simulate a concurrent writer

    def add(self, full_name, *, id, private=True, can_push=True, app="app/main.py"):
        self.repos[full_name] = RepoInfo(id, full_name, private, can_push)
        self.branches[full_name] = {"main"}
        self.fastapi[full_name] = app

    async def get_repo(self, full_name):
        return self.repos.get(full_name)

    async def branch_exists(self, full_name, branch):
        return branch in self.branches.get(full_name, set())

    async def find_fastapi_app(self, full_name, ref):
        if self.on_fastapi_lookup:
            await self.on_fastapi_lookup()
        return self.fastapi.get(full_name)

    async def list_dir(self, full_name, ref, path):
        return self.dirs.get((full_name, path), [])


@pytest.fixture
def gh(app) -> FakeGitHub:
    fake = FakeGitHub()
    fake.add("acme/shop-api", id=101)
    app.dependency_overrides[get_github] = lambda: fake
    return fake


async def _rag(db, user: User, *, name="상품 안내", status="draft") -> Rag:
    rag = Rag(
        rag_id=new_id("rag_"), user_id=user.user_id, name=name, status=status, embedding_mode="obot"
    )
    db.add(rag)
    await db.commit()
    return rag


def _put(c, rag_id, **body):
    return c.put(
        f"/rags/{rag_id}/target", json={"repo": "acme/shop-api", "base_branch": "main", **body}
    )


async def test_saves_target_with_romanized_default_branch(db, user_client, gh):
    rag = await _rag(db, user_client.user)
    res = await _put(user_client.client, rag.rag_id)
    assert res.status_code == 200
    assert res.json() == {
        "repo": "acme/shop-api",
        "base_branch": "main",
        "head_branch": "obot/sangpum-annae",
        "auto_router": True,
        "public_repo": False,
        "slug_renames": [],
    }
    await db.refresh(rag)
    assert rag.target_repo_id == 101
    assert rag.target["head_branch"] == "obot/sangpum-annae"
    assert rag.target["fastapi_app"] == "app/main.py"


async def test_no_fastapi_app_forces_auto_router_off(db, user_client, gh):
    gh.add("acme/worker", id=102, app=None)
    rag = await _rag(db, user_client.user)
    res = await _put(user_client.client, rag.rag_id, repo="acme/worker", auto_router=True)
    assert res.json()["auto_router"] is False


async def test_public_repo_is_flagged(db, user_client, gh):
    gh.add("acme/open", id=103, private=False)
    rag = await _rag(db, user_client.user)
    assert (await _put(user_client.client, rag.rag_id, repo="acme/open")).json()[
        "public_repo"
    ] is True


async def test_explicit_head_branch_is_kept(db, user_client, gh):
    rag = await _rag(db, user_client.user, name=None)
    res = await _put(user_client.client, rag.rag_id, head_branch="obot/my-bot")
    assert res.json()["head_branch"] == "obot/my-bot"


@pytest.mark.parametrize("repo,can_push", [("acme/shop-api", False), ("acme/unknown", True)])
async def test_no_write_access_is_403(db, user_client, gh, repo, can_push):
    if not can_push:
        gh.add(repo, id=101, can_push=False)
    rag = await _rag(db, user_client.user)
    res = await _put(user_client.client, rag.rag_id, repo=repo)
    assert res.status_code == 403
    await db.refresh(rag)
    assert rag.target is None


async def test_repo_held_by_another_users_rag_is_409(db, client, user_client, gh):
    mine = await _rag(db, user_client.user)
    other = await make_user(db, login="mingi")
    theirs = await _rag(db, other, name="FAQ")
    theirs.target_repo_id = 101
    await db.commit()

    res = await _put(user_client.client, mine.rag_id)
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "CONFLICT"
    assert "mingi" not in res.text and "FAQ" not in res.text and theirs.rag_id not in res.text


async def test_403_wins_over_409(db, user_client, gh):
    gh.add("acme/shop-api", id=101, can_push=False)
    other = await make_user(db, login="mingi")
    theirs = await _rag(db, other, name="FAQ")
    theirs.target_repo_id = 101
    await db.commit()
    mine = await _rag(db, user_client.user)
    assert (await _put(user_client.client, mine.rag_id)).status_code == 403


async def test_resave_same_repo_and_switching_releases_the_old_one(db, client, user_client, gh):
    gh.add("acme/other", id=200)
    first = await _rag(db, user_client.user)
    c = user_client.client
    assert (await _put(c, first.rag_id)).status_code == 200
    assert (await _put(c, first.rag_id)).status_code == 200  # same repo again: fine
    assert (await _put(c, first.rag_id, repo="acme/other")).status_code == 200

    second = await _rag(db, user_client.user, name="FAQ")
    assert (await _put(c, second.rag_id)).status_code == 200  # acme/shop-api is free again


async def test_concurrent_claim_caught_by_unique_constraint(db, sessionmaker, user_client, gh):
    mine = await _rag(db, user_client.user)
    other = await make_user(db, login="racer")
    theirs = await _rag(db, other, name="FAQ")

    async def grab():  # another request commits the same repo after our pre-check
        async with sessionmaker() as s:
            row = await s.get(Rag, theirs.rag_id)
            row.target_repo_id = 101
            await s.commit()

    gh.on_fastapi_lookup = grab
    res = await _put(user_client.client, mine.rag_id)
    assert res.status_code == 409
    await db.refresh(mine)
    assert mine.target_repo_id is None


@pytest.mark.parametrize(
    "body,status",
    [
        ({"head_branch": "feature/x"}, 400),  # must start with obot/
        ({"head_branch": "obot/Bad_Name"}, 400),
        ({"base_branch": "obot/same", "head_branch": "obot/same"}, 400),
        ({"base_branch": "nope"}, 400),  # base branch missing
        ({"repo": "not a repo"}, 400),
        ({"repo": "acme/.."}, 400),
        ({"repo": "acme/shop-api\n"}, 400),
        ({"repo": "acme/."}, 400),
        ({"base_branch": "../etc"}, 400),
        ({"base_branch": "a..b"}, 400),
        ({"base_branch": "-x"}, 400),
        ({"base_branch": "has space"}, 400),
        ({"base_branch": "x.lock"}, 400),
        ({"base_branch": "x/"}, 400),
        ({"base_branch": "a?b"}, 400),
        ({"api_key": "x"}, 400),
    ],
)
async def test_invalid_requests_are_400(db, user_client, gh, body, status):
    gh.branches["acme/shop-api"].add("obot/same")
    rag = await _rag(db, user_client.user)
    assert (await _put(user_client.client, rag.rag_id, **body)).status_code == status


async def test_needs_name_or_head_branch(db, user_client, gh):
    rag = await _rag(db, user_client.user, name=None)
    assert (await _put(user_client.client, rag.rag_id)).status_code == 400


async def test_draft_only(db, user_client, gh):
    rag = await _rag(db, user_client.user, status="merged")
    assert (await _put(user_client.client, rag.rag_id)).status_code == 400


async def test_datagsm_only_user_is_403(db, client, gh):
    user = User(user_id=new_id("u_"), datagsm_id="dg-7", name="학생")
    db.add(user)
    await db.flush()
    signed = await sign_in(db, client, user)
    rag = await _rag(db, user)
    res = await _put(signed.client, rag.rag_id)
    assert res.status_code == 403


async def test_other_users_rag_is_404(db, client, user_client, gh):
    rag = await _rag(db, user_client.user)
    other = await sign_in(db, client, await make_user(db, login="mallory"))
    assert (await _put(other.client, rag.rag_id)).status_code == 404


async def test_document_slugs_auto_rename_away_from_repo(db, user_client, gh):
    gh.dirs[("acme/shop-api", "obot_rag/data")] = ["products", "products-2", "faq"]
    rag = await _rag(db, user_client.user)
    for slug in ("products", "shipping", "faq", "faq-2"):
        db.add(
            Document(
                doc_id=new_id("doc_"),
                rag_id=rag.rag_id,
                name=slug,
                slug=slug,
                filename=f"{slug}.csv",
                format="csv",
            )
        )
    await db.commit()

    res = await _put(user_client.client, rag.rag_id)
    assert res.status_code == 200
    renames = {(r["from"], r["to"]) for r in res.json()["slug_renames"]}
    # products-2 is taken in the repo, faq-2 is taken by this RAG's own document
    assert renames == {("products", "products-3"), ("faq", "faq-3")}
    db.expire_all()
    slugs = set((await db.execute(select(Document.slug))).scalars())
    assert slugs == {"products-3", "shipping", "faq-3", "faq-2"}


async def test_bot_slug_clash_is_409_with_suggestion(db, user_client, gh):
    gh.dirs[("acme/shop-api", "obot_rag/bots")] = ["shopping.md"]
    rag = await _rag(db, user_client.user)
    db.add(
        Bot(
            bot_id=new_id("bot_"),
            user_id=user_client.user.user_id,
            rag_id=rag.rag_id,
            name="b",
            slug="shopping",
        )
    )
    await db.commit()
    res = await _put(user_client.client, rag.rag_id)
    assert res.status_code == 409
    body = res.json()["error"]
    assert body["code"] == "SLUG_CONFLICT"
    assert body["suggested_slug"] == "shopping-2"
    await db.refresh(rag)
    assert rag.target is None


async def test_without_github_integration_is_502(db, user_client):
    rag = await _rag(db, user_client.user)
    res = await _put(user_client.client, rag.rag_id)
    assert res.status_code == 502
    assert res.json()["error"]["code"] == "GITHUB_ERROR"


async def test_long_korean_name_gives_a_valid_bounded_branch(db, user_client, gh):
    import re

    rag = await _rag(db, user_client.user, name="상품안내" * 25)  # 100 syllables
    res = await _put(user_client.client, rag.rag_id)
    head = res.json()["head_branch"]
    assert len(head) <= 255
    assert re.match(r"^obot/[a-z0-9]+(-[a-z0-9]+)*$", head)


async def test_checks_run_before_github_is_needed(db, client, user_client):
    # no GitHub override: 404 / 403 must still win over 502 (port contract)
    rag = await _rag(db, user_client.user)
    other = await sign_in(db, client, await make_user(db, login="mallory"))
    assert (await _put(other.client, rag.rag_id)).status_code == 404

    dg = User(user_id=new_id("u_"), datagsm_id="dg-9", name="학생")
    db.add(dg)
    await db.flush()
    signed = await sign_in(db, client, dg)
    assert (await _put(signed.client, (await _rag(db, dg)).rag_id)).status_code == 403


async def test_bot_clash_rolls_back_document_renames(db, user_client, gh):
    gh.dirs[("acme/shop-api", "obot_rag/data")] = ["products"]
    gh.dirs[("acme/shop-api", "obot_rag/bots")] = ["shopping.md"]
    rag = await _rag(db, user_client.user)
    db.add(
        Document(
            doc_id=new_id("doc_"),
            rag_id=rag.rag_id,
            name="p",
            slug="products",
            filename="products.csv",
            format="csv",
        )
    )
    db.add(
        Bot(
            bot_id=new_id("bot_"),
            user_id=user_client.user.user_id,
            rag_id=rag.rag_id,
            name="b",
            slug="shopping",
        )
    )
    await db.commit()
    assert (await _put(user_client.client, rag.rag_id)).status_code == 409
    db.expire_all()
    assert set((await db.execute(select(Document.slug))).scalars()) == {"products"}


async def test_port_may_read_the_user_during_github_calls(app, db, user_client, gh):
    """A real port reads user fields inside its methods; that must work after the endpoint ends
    its read transaction (regression: rollback expired the user → MissingGreenlet → 500)."""
    from fastapi import Depends

    from app.auth import current_user

    class UserReadingPort(FakeGitHub):
        user: User | None = None

        async def get_repo(self, full_name):
            assert self.user.github_id is not None  # attribute access after the commit
            return await super().get_repo(full_name)

    port = UserReadingPort(**gh.__dict__)

    async def build(user: User = Depends(current_user)):
        port.user = user
        return port

    app.dependency_overrides[get_github] = build
    rag = await _rag(db, user_client.user)
    assert (await _put(user_client.client, rag.rag_id)).status_code == 200


async def test_rag_deleted_during_github_calls_is_404(db, sessionmaker, user_client, gh):
    rag = await _rag(db, user_client.user)

    async def delete_it():
        async with sessionmaker() as s:
            await s.delete(await s.get(Rag, rag.rag_id))
            await s.commit()

    gh.on_fastapi_lookup = delete_it
    assert (await _put(user_client.client, rag.rag_id)).status_code == 404
