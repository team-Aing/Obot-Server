import base64
import itertools
import json

import httpx
import pytest

from app import github_client
from app.pipeline import github_write as gw
from app.pipeline import retry
from app.pipeline.files import FileSet

TOKEN = "ghs_testtoken0000000000000000"  # noqa: S105 - fake


class FakeRepo:
    """Just enough of GitHub's Git Data + pulls API, in memory."""

    def __init__(self):
        self.blobs: dict[str, bytes] = {}
        self.trees: dict[str, dict[str, str]] = {}
        self.commits: dict[str, dict] = {}
        self.refs: dict[str, str] = {}
        self.pulls: list[dict] = []
        self.calls: list[tuple[str, str, dict | None]] = []
        self.fail: dict[tuple[str, str], int] = {}
        self.truncated = False
        self._ids = itertools.count(1)
        base = self._commit({"README.md": b"hi\n", "obot_rag/data/old/a.json": b"{}"}, None)
        self.refs["main"] = base

    def _tree(self, files: dict[str, str]) -> str:
        sha = f"tree{next(self._ids)}"
        self.trees[sha] = dict(files)
        return sha

    def _commit(self, files: dict[str, bytes], parent: str | None) -> str:
        shas = {}
        for p, d in files.items():
            s = gw.git_blob_sha(d)
            self.blobs[s] = d
            shas[p] = s
        sha = f"c{next(self._ids)}"
        self.commits[sha] = {"tree": self._tree(shas), "parents": [parent] if parent else []}
        return sha

    def _files_of(self, commit: str) -> dict[str, bytes]:
        tree = self.trees[self.commits[commit]["tree"]]
        return {p: self.blobs[s] for p, s in tree.items()}

    def files_at(self, ref: str) -> dict[str, bytes]:
        return self._files_of(self.refs[ref])

    def handler(self, request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == f"Bearer {TOKEN}"
        path = request.url.path.removeprefix("/repos/acme/shop")
        body = json.loads(request.content) if request.content else None
        self.calls.append((request.method, path, body))
        if (request.method, path) in self.fail:
            return httpx.Response(self.fail[(request.method, path)], text=f"boom {TOKEN}")
        m = request.method
        if m == "GET" and path.startswith("/git/ref/heads/"):
            sha = self.refs.get(path.removeprefix("/git/ref/heads/"))
            return (
                httpx.Response(200, json={"object": {"sha": sha}}) if sha else httpx.Response(404)
            )
        if m == "GET" and path.startswith("/git/commits/"):
            c = self.commits[path.rsplit("/", 1)[1]]
            return httpx.Response(200, json={"tree": {"sha": c["tree"]}})
        if m == "GET" and path.startswith("/git/trees/"):
            t = self.trees[path.rsplit("/", 1)[1]]
            entries = [{"path": p, "type": "blob", "sha": s} for p, s in t.items()]
            if self.truncated:
                entries = entries[:1]
            return httpx.Response(200, json={"tree": entries, "truncated": self.truncated})
        if m == "POST" and path == "/git/blobs":
            data = base64.b64decode(body["content"])
            self.blobs[gw.git_blob_sha(data)] = data
            return httpx.Response(201, json={"sha": gw.git_blob_sha(data)})
        if m == "POST" and path == "/git/trees":
            files = dict(self.trees[body["base_tree"]])
            for e in body["tree"]:
                if e["sha"] is None:
                    files.pop(e["path"], None)
                else:
                    files[e["path"]] = e["sha"]
            return httpx.Response(201, json={"sha": self._tree(files)})
        if m == "POST" and path == "/git/commits":
            sha = f"c{next(self._ids)}"
            self.commits[sha] = {"tree": body["tree"], "parents": body["parents"]}
            return httpx.Response(201, json={"sha": sha})
        if m == "POST" and path == "/git/refs":
            self.refs[body["ref"].removeprefix("refs/heads/")] = body["sha"]
            return httpx.Response(201, json={})
        if m == "PATCH" and path.startswith("/git/refs/heads/"):
            assert body["force"] is False
            self.refs[path.removeprefix("/git/refs/heads/")] = body["sha"]
            return httpx.Response(200, json={})
        if m == "GET" and path.startswith("/contents/"):
            ref = request.url.params["ref"]
            ref = ref if ref in self.commits else self.refs[ref]
            files = self._files_of(ref)
            target = path.removeprefix("/contents/")
            data = files.get(target)
            if data is None:
                inside = [
                    p
                    for p in files
                    if p.startswith(target + "/") and "/" not in p[len(target) + 1 :]
                ]
                if not inside:
                    return httpx.Response(404)
                listing = [
                    {"type": "file", "path": p, "sha": gw.git_blob_sha(files[p])} for p in inside
                ]
                return httpx.Response(200, json=listing)
            return httpx.Response(200, json={"content": base64.b64encode(data).decode()})
        if m == "POST" and path == "/pulls":
            if any(p["head"] == body["head"] for p in self.pulls):
                return httpx.Response(422, json={"message": "A pull request already exists"})
            pr = {"number": len(self.pulls) + 1, "head": body["head"], "mergeable": None}
            pr["html_url"] = f"https://github.com/acme/shop/pull/{pr['number']}"
            self.pulls.append(pr)
            return httpx.Response(201, json=pr)
        if m == "GET" and path == "/pulls":
            head = request.url.params["head"].split(":", 1)[1]
            return httpx.Response(200, json=[p for p in self.pulls if p["head"] == head])
        raise AssertionError(f"unexpected {m} {path}")


@pytest.fixture
def repo(monkeypatch):
    async def no_sleep(_):
        return None

    monkeypatch.setattr(retry, "_sleep", no_sleep)
    return FakeRepo()


@pytest.fixture
async def writer(repo):
    async with httpx.AsyncClient(transport=httpx.MockTransport(repo.handler)) as c:
        yield gw.RepoWriter("acme/shop", TOKEN, c)


def _fs(files, remove=()):
    fs = FileSet()
    for p, d in files.items():
        fs.add(p, d, "generated")
    fs.sync_dirs = list(remove)
    return fs


def _posts(repo, path):
    return [c for c in repo.calls if c[0] == "POST" and c[1] == path]


async def test_first_commit_creates_branch_from_base(repo, writer):
    base = repo.refs["main"]
    tip, paths = await writer.commit_files("obot/x", "main", _fs({"a.txt": b"1"}), "msg")
    assert paths == ["a.txt"]
    assert repo.refs["obot/x"] == tip and repo.commits[tip]["parents"] == [base]
    assert repo.refs["main"] == base
    assert repo.files_at("obot/x")["a.txt"] == b"1"


async def test_commit_on_existing_branch_fast_forwards(repo, writer):
    first, _ = await writer.commit_files("obot/x", "main", _fs({"a.txt": b"1"}), "m1")
    second, _ = await writer.commit_files("obot/x", "main", _fs({"a.txt": b"2"}), "m2")
    assert repo.commits[second]["parents"] == [first]
    assert any(c[0] == "PATCH" for c in repo.calls)


async def test_unchanged_files_are_not_uploaded(repo, writer):
    await writer.commit_files("obot/x", "main", _fs({"README.md": b"hi\n", "b": b"new"}), "m")
    assert [base64.b64decode(c[2]["content"]) for c in _posts(repo, "/git/blobs")] == [b"new"]


async def test_commit_skips_when_tree_unchanged(repo, writer):
    tip, _ = await writer.commit_files("obot/x", "main", _fs({"a.txt": b"1"}), "m1")
    n = len(_posts(repo, "/git/commits"))
    assert await writer.commit_files("obot/x", "main", _fs({"a.txt": b"1"}), "m2") == (tip, [])
    assert len(_posts(repo, "/git/commits")) == n


async def test_sync_dirs_deletes_every_file_under_prefix(repo, writer):
    _, paths = await writer.commit_files("obot/x", "main", _fs({}, ["obot_rag/data/old"]), "rm")
    assert paths == ["obot_rag/data/old/a.json"]
    assert "obot_rag/data/old/a.json" not in repo.files_at("obot/x")
    assert "README.md" in repo.files_at("obot/x")


async def test_sync_dir_drops_stale_files_and_keeps_new(repo, writer):
    repo.refs["main"] = repo._commit(
        {
            "obot_rag/data/p/embeddings-000.f16.npy": b"old0",
            "obot_rag/data/p/embeddings-001.f16.npy": b"old1",
            "obot_rag/data/pp/keep.json": b"{}",  # a prefix sibling must survive
        },
        repo.refs["main"],
    )
    fs = _fs({"obot_rag/data/p/embeddings-000.f16.npy": b"new0"}, ["obot_rag/data/p"])
    await writer.commit_files("obot/x", "main", fs, "replace")
    files = repo.files_at("obot/x")
    assert files["obot_rag/data/p/embeddings-000.f16.npy"] == b"new0"
    assert "obot_rag/data/p/embeddings-001.f16.npy" not in files
    assert "obot_rag/data/pp/keep.json" in files


async def test_remove_dir_missing_is_ok(repo, writer):
    tip, _ = await writer.commit_files("obot/x", "main", _fs({}, ["obot_rag/data/nope"]), "rm")
    assert tip == repo.refs["main"] and not _posts(repo, "/git/commits")


async def test_read_text(repo, writer):
    assert await writer.read_text("README.md", "main") == "hi\n"
    assert await writer.read_text("missing.txt", "main") is None


async def test_open_pr_reuses_existing_pr(repo, writer):
    first = await writer.open_pr("obot/x", "main", "t", "b")
    assert first == (1, "https://github.com/acme/shop/pull/1", None)
    assert await writer.open_pr("obot/x", "main", "t", "b") == first


async def test_errors_hide_token(repo, writer):
    repo.fail[("POST", "/git/blobs")] = 500
    with pytest.raises(gw.GitHubWriteError) as err:
        await writer.commit_files("obot/x", "main", _fs({"a": b"1"}), "m")
    assert TOKEN not in str(err.value) and "http" not in str(err.value)
    assert len(_posts(repo, "/git/blobs")) == 1 + retry.RETRIES


async def test_repo_installation_token(monkeypatch):
    seen = []

    def handler(request):
        seen.append(request)
        if request.method == "GET":
            return httpx.Response(200, json={"id": 77})
        return httpx.Response(201, json={"token": TOKEN})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as mock_client:
        monkeypatch.setattr(github_client, "shared_http", lambda: mock_client)
        monkeypatch.setattr(github_client.GitHubAppClient, "_make_jwt", lambda self: "jwt")
        assert (
            await github_client.GitHubAppClient().get_repo_installation_token("acme/shop") == TOKEN
        )
        assert seen[0].url.path == "/repos/acme/shop/installation"
        assert seen[1].url.path == "/app/installations/77/access_tokens"
        assert json.loads(seen[1].content) == {
            "repositories": ["shop"],
            "permissions": {"contents": "write", "pull_requests": "write"},
        }


async def test_truncated_listing_still_syncs_owned_folders(repo, writer):
    repo.truncated = True
    _, paths = await writer.commit_files(
        "obot/x", "main", _fs({"README.md": b"hi\n"}, ["obot_rag/data/old"]), "rm"
    )
    assert "obot_rag/data/old/a.json" not in repo.files_at("obot/x")
    assert "obot_rag/data/old/a.json" in paths


@pytest.mark.parametrize("branch", ["main", "feature/x"])
async def test_refuses_non_obot_branch(repo, writer, branch):
    with pytest.raises(gw.GitHubWriteError):
        await writer.commit_files(branch, "main", _fs({"a": b"1"}), "m")
    assert not _posts(repo, "/git/blobs")


async def test_lost_ref_create_response_is_accepted(repo):
    """The first POST /git/refs creates the branch but its response is lost (502)."""
    seen = []

    def flaky(request):
        res = repo.handler(request)
        if request.method == "POST" and request.url.path.endswith("/git/refs"):
            seen.append(1)
            return httpx.Response(502) if len(seen) == 1 else httpx.Response(422)
        return res

    async with httpx.AsyncClient(transport=httpx.MockTransport(flaky)) as c:
        writer = gw.RepoWriter("acme/shop", TOKEN, c)
        tip, _ = await writer.commit_files("obot/x", "main", _fs({"a.txt": b"1"}), "msg")
    assert repo.refs["obot/x"] == tip and len(seen) == 2
