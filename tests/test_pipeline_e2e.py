"""End to end over the API with fake GitHub / Claude / embedder: upload → target → PR →
merge webhook → delete + add → update PR on a new branch → merge clears deleted_slugs."""

import json

from app.models import PullRequest, Rag, new_id
from app.routers import webhook
from tests.pipeline_fixtures import PIPELINE, REPO

pytestmark = PIPELINE

CSV = "name,price\n노트북,1200\n마우스,30\n".encode()
FAQ = b'[{"q": "refund?", "a": "7 days"}]'


async def _merge(client, branch, number):
    payload = {
        "action": "closed",
        "repository": {"full_name": "acme/shop-api"},
        "pull_request": {"number": number, "merged": True, "head": {"ref": branch}},
    }
    res = await client.post(
        "/github/webhook",
        content=json.dumps(payload),
        headers={"X-GitHub-Event": "pull_request", "Content-Type": "application/json"},
    )
    assert res.status_code == 204


async def test_full_lifecycle(app, db, sessionmaker, user_client, gh, deps):
    app.dependency_overrides[webhook.get_db_factory] = lambda: sessionmaker
    c = user_client.client
    rag = Rag(
        rag_id=new_id("rag_"),
        user_id=user_client.user.user_id,
        name="상품 안내",
        embedding_mode="user",
        embedding_model="text-embedding-3-small",
    )
    db.add(rag)
    await db.commit()
    rid = rag.rag_id

    res = await c.post(f"/rags/{rid}/documents", files=[("files", ("products.csv", CSV))])
    (doc,) = res.json()["documents"]
    assert doc["status"] == "ok"
    res = await c.put(f"/rags/{rid}/target", json={"repo": REPO, "base_branch": "main"})
    assert res.status_code == 200, res.text

    res = await c.post(f"/rags/{rid}/pull-requests", json={"type": "create"})
    assert res.status_code == 202, res.text
    pr = (await c.get(f"/pull-requests/{res.json()['pr_id']}")).json()
    assert pr["status"] == "open" and pr["number"] == 1 and pr["branch"] == "obot/sangpum-annae"
    assert pr["progress"] == {"step": "open_pr", "done": 4, "total": 4}

    await _merge(c, "obot/sangpum-annae", 1)
    await db.refresh(rag)
    assert rag.status == "merged"

    assert (await c.delete(f"/rags/{rid}/documents/{doc['doc_id']}")).status_code == 204
    res = await c.post(f"/rags/{rid}/documents", files=[("files", ("faq.json", FAQ))])
    assert res.json()["documents"][0]["status"] == "ok"

    res = await c.post(f"/rags/{rid}/pull-requests", json={"type": "update"})
    assert res.status_code == 202, res.text
    assert res.json()["branch"] == "obot/sangpum-annae-2"
    pr2 = (await c.get(f"/pull-requests/{res.json()['pr_id']}")).json()
    assert pr2["status"] == "open" and pr2["number"] == 2

    branch, fs = deps.writer.commits[-1]
    assert branch == "obot/sangpum-annae-2"
    assert fs.sync_dirs == ["obot_rag/data/faq", "obot_rag/data/products"]
    assert any(p.startswith("obot_rag/data/faq/") for p in fs.files)
    assert not any(p.startswith("obot_rag/data/products/") for p in fs.files)

    await _merge(c, "obot/sangpum-annae-2", 2)
    db.expire_all()
    rag = await db.get(Rag, rid)
    assert rag.status == "merged" and rag.deleted_slugs == []
    merged = await db.get(PullRequest, res.json()["pr_id"])
    assert merged.removed_slugs == ["products"]
