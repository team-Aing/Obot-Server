"""Slug rules (spec §5.3)."""

import re
from typing import Any

from app.errors import ApiError
from app.romanize import slugify

SLUG_RE = re.compile(r"[a-z0-9]+(-[a-z0-9]+)*")  # use .fullmatch
SLUG_MAX = 100  # documents.slug / bots.slug column length
__all__ = ["SLUG_MAX", "SLUG_RE", "next_free", "rename_clashing", "slugify", "truncate"]


def truncate(slug: str, max_len: int) -> str:
    """Cut at a hyphen boundary when possible, never leaving a trailing hyphen."""
    if len(slug) <= max_len:
        return slug
    cut = slug[:max_len]
    if "-" in cut and slug[max_len] != "-":
        cut = cut.rsplit("-", 1)[0]
    return cut.rstrip("-")


def next_free(slug: str, taken: set[str], max_len: int = SLUG_MAX) -> str:
    """`slug` if free, else the first free `slug-2`, `slug-3`, …, all within `max_len` (§5.3)."""
    if slug not in taken:
        return slug
    n = 2
    while True:
        suffix = f"-{n}"
        candidate = truncate(slug, max_len - len(suffix)) + suffix
        if candidate not in taken:
            return candidate
        n += 1


def rename_clashing(
    docs: list[Any],
    bots: list[Any],
    *,
    repo_docs: set[str],
    repo_bots: set[str],
    own_docs: set[str],
    own_bots: set[str],
) -> list[dict[str, str]]:
    """§5.3 against the target repo: a clashing document is renamed (`products` → `products-2`);
    a bot slug is user-chosen, so a clash is 409 with a suggestion. `docs`/`bots` are the rows that
    may still change slug; `own_*` are all of this RAG's slugs, which new slugs must avoid too.
    Returns the renames as {"doc_id", "from", "to"}."""
    for bot in bots:
        if bot.slug in repo_bots:
            raise ApiError(
                409,
                "SLUG_CONFLICT",
                f"봇 주소 '{bot.slug}'가 이 레포에 이미 있어요",
                bot_id=bot.bot_id,
                suggested_slug=next_free(bot.slug, repo_bots | own_bots),
            )
    own = set(own_docs)
    renames = []
    for doc in docs:  # new slugs avoid every current slug, so UPDATE order can't break the unique
        if doc.slug in repo_docs:
            new = next_free(doc.slug, repo_docs | own)
            renames.append({"doc_id": doc.doc_id, "from": doc.slug, "to": new})
            own.add(new)
            doc.slug = new
    return renames
