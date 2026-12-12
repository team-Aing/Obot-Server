"""GitHub writes for the PR job through the Git Data API: one commit per job on the RAG's `obot/`
head branch (never forced), then a PR. Unchanged files are not uploaded again."""

import asyncio
import base64
import hashlib
import logging
from urllib.parse import quote

import httpx

from app.errors import ApiError
from app.github_client import GitHubAppClient
from app.pipeline import retry
from app.pipeline.files import FileSet
from app.pipeline.limits import BLOBS

log = logging.getLogger(__name__)

API = "https://api.github.com"


class GitHubWriteError(Exception):
    """A GitHub write failed. The message is safe to show users (no token, URL, or body)."""


def _in_dirs(path: str, dirs: list[str]) -> bool:
    return any(path.startswith(d + "/") for d in dirs)


def git_blob_sha(data: bytes) -> str:
    """The sha git gives this content, so unchanged files can be skipped without uploading."""
    return hashlib.sha1(b"blob %d\0" % len(data) + data, usedforsecurity=False).hexdigest()


class RepoWriter:
    def __init__(self, full_name: str, token: str, client: httpx.AsyncClient) -> None:
        owner, repo = full_name.split("/", 1)
        self.owner = owner
        self._base = f"{API}/repos/{quote(owner, safe='')}/{quote(repo, safe='')}"
        self._headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
        }
        self._client = client

    async def _request(self, method: str, path: str, ok=(200, 201), **kw) -> httpx.Response:
        r = await retry.send(
            lambda: self._client.request(
                method, self._base + path, headers=self._headers, timeout=120, **kw
            ),
            label=f"github {method} {path.split('?')[0][:60]}",
            ok=ok,
            retry_on=frozenset({500, 502, 503, 504}),
        )
        if r is None:
            raise GitHubWriteError("GitHub에 쓰지 못했어요. 잠시 뒤 다시 시도해 주세요")
        return r

    async def branch_sha(self, branch: str) -> str | None:
        r = await self._request("GET", f"/git/ref/heads/{quote(branch, safe='/')}", ok=(200, 404))
        return r.json()["object"]["sha"] if r.status_code == 200 else None

    async def read_text(self, path: str, ref: str) -> str | None:
        """A user file's text at `ref`, or None if it does not exist."""
        r = await self._request(
            "GET", f"/contents/{quote(path, safe='/')}", ok=(200, 404), params={"ref": ref}
        )
        if r.status_code == 404 or isinstance(r.json(), list):
            return None
        try:
            return base64.b64decode(r.json()["content"]).decode("utf-8")
        except (KeyError, ValueError):  # not UTF-8 text: editing it would corrupt it
            raise GitHubWriteError(f"`{path}` 파일을 텍스트로 읽을 수 없어요") from None

    async def _tree(self, commit_sha: str) -> tuple[str, dict[str, str] | None]:
        """(tree sha, {path: blob sha}); the map is None when GitHub truncated the listing."""
        commit = (await self._request("GET", f"/git/commits/{commit_sha}")).json()
        tree_sha = commit["tree"]["sha"]
        listing = (
            await self._request("GET", f"/git/trees/{tree_sha}", params={"recursive": "1"})
        ).json()
        if listing.get("truncated"):
            return tree_sha, None
        return tree_sha, {e["path"]: e["sha"] for e in listing["tree"] if e["type"] == "blob"}

    async def _dir_blobs(self, ref: str, dirs: list[str]) -> dict[str, str]:
        """{path: blob sha} of the files directly under each dir (missing dir → none)."""
        found: dict[str, str] = {}
        for d in dirs:
            r = await self._request(
                "GET", f"/contents/{quote(d, safe='/')}", ok=(200, 404), params={"ref": ref}
            )
            if r.status_code == 200 and isinstance(r.json(), list):
                found |= {e["path"]: e["sha"] for e in r.json() if e.get("type") == "file"}
        return found

    async def _blob(self, data: bytes) -> str:
        async with BLOBS:  # bounds memory too: base64 of up to 45 MB shards
            body = {"content": base64.b64encode(data).decode(), "encoding": "base64"}
            return (await self._request("POST", "/git/blobs", json=body)).json()["sha"]

    async def commit_files(
        self, branch: str, base_branch: str, fs: FileSet, message: str
    ) -> tuple[str, list[str]]:
        """One commit on `branch` (created from `base_branch` if missing). Returns the branch tip
        and the paths it changed or removed; no commit is made when nothing would change."""
        if not branch.startswith("obot/") or branch == base_branch:  # §1: only OBot's branches
            raise GitHubWriteError("OBot 브랜치(obot/…)에만 쓸 수 있어요")
        head = await self.branch_sha(branch)
        parent = head or await self.branch_sha(base_branch)
        if parent is None:
            raise GitHubWriteError(f"base 브랜치 '{base_branch}'를 찾을 수 없어요")
        tree_sha, existing = await self._tree(parent)
        complete = existing is not None
        if not complete:  # huge repo: GitHub truncated the listing; list the folders we own
            existing = await self._dir_blobs(parent, fs.sync_dirs)

        def unchanged(path: str, data: bytes) -> bool:
            known = complete or _in_dirs(path, fs.sync_dirs)
            return known and existing.get(path) == git_blob_sha(data)

        changed = [p for p, d in fs.files.items() if not unchanged(p, d)]
        removed = [p for p in existing if _in_dirs(p, fs.sync_dirs) and p not in fs.files]
        if changed or removed:
            shas = await asyncio.gather(*(self._blob(fs.files[p]) for p in changed))
            entries = [
                {"path": p, "mode": "100644", "type": "blob", "sha": s}
                for p, s in zip(changed, shas, strict=True)
            ] + [{"path": p, "mode": "100644", "type": "blob", "sha": None} for p in removed]
            new_tree = (
                await self._request(
                    "POST", "/git/trees", json={"base_tree": tree_sha, "tree": entries}
                )
            ).json()["sha"]
            body = {"message": message, "tree": new_tree, "parents": [parent]}
            tip = (await self._request("POST", "/git/commits", json=body)).json()["sha"]
        else:
            tip = parent
        if head is None:
            ref = {"ref": f"refs/heads/{branch}", "sha": tip}
            r = await self._request("POST", "/git/refs", json=ref, ok=(201, 422))
            # 422 after a retry: our first attempt may have created it (response lost)
            if r.status_code == 422 and await self.branch_sha(branch) != tip:
                raise GitHubWriteError("브랜치를 만들지 못했어요. 잠시 뒤 다시 시도해 주세요")
        elif tip != head:
            ref_path = f"/git/refs/heads/{quote(branch, safe='/')}"
            await self._request("PATCH", ref_path, json={"sha": tip, "force": False})
        return tip, changed + removed

    async def open_pr(
        self, head: str, base: str, title: str, body: str
    ) -> tuple[int, str, bool | None]:
        """Open the PR, or return the open one for `head` (a retry after a lost response)."""
        r = await self._request(
            "POST",
            "/pulls",
            ok=(201, 422),
            json={"title": title, "head": head, "base": base, "body": body},
        )
        if r.status_code == 422:
            found = await self._request(
                "GET", "/pulls", params={"head": f"{self.owner}:{head}", "state": "open"}
            )
            if not found.json():
                log.warning("github PR create rejected (422) and none open for the branch")
                raise GitHubWriteError("GitHub PR을 만들지 못했어요")
            pr = found.json()[0]
        else:
            pr = r.json()
        return pr["number"], pr["html_url"], pr.get("mergeable")


async def writer_for(full_name: str, client: httpx.AsyncClient) -> RepoWriter:
    try:
        token = await GitHubAppClient().get_repo_installation_token(full_name)
    except ApiError as e:
        raise GitHubWriteError(e.message) from None
    return RepoWriter(full_name, token, client)
