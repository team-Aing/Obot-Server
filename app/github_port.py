"""What Task 1 needs from GitHub, as an interface (spec §14 handoff "GitHub installation-token
helper"). Task 2 implements it with the GitHub App (installation tokens, §4.2); tests use a fake.
Until then `get_github` answers 502 GITHUB_ERROR so nothing pretends to work."""

from dataclasses import dataclass
from typing import Protocol

from fastapi import Depends

from app.auth import current_user
from app.errors import ApiError
from app.models import User


@dataclass(frozen=True)
class RepoInfo:
    id: int  # GitHub repo id: stable across renames and case changes
    full_name: str
    private: bool
    can_push: bool  # the App installation can write contents (§4.2)


class GitHubPort(Protocol):
    async def get_repo(self, full_name: str) -> RepoInfo | None:
        """The repo if one of the user's App installations reaches it, else None."""

    async def branch_exists(self, full_name: str, branch: str) -> bool: ...

    async def find_fastapi_app(self, full_name: str, ref: str) -> str | None:
        """Path of the file that instantiates FastAPI() (F-06), or None."""

    async def list_dir(self, full_name: str, ref: str, path: str) -> list[str]:
        """Entry names directly under `path` at `ref`; [] if the path does not exist."""


async def get_github(user: User = Depends(current_user)) -> GitHubPort:
    raise ApiError(502, "GITHUB_ERROR", "GitHub 연동이 아직 준비되지 않았어요")
