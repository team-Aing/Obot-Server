"""Shared test doubles (§11: no network)."""

from dataclasses import dataclass, field

from app.github_port import RepoInfo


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

    async def list_branches(self, full_name):
        return sorted(self.branches.get(full_name, set()))

    async def list_dir(self, full_name, ref, path):
        return self.dirs.get((full_name, path), [])
