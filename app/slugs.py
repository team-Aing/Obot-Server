"""Slug rules (spec §5.3)."""

import re

from app.romanize import slugify

SLUG_RE = re.compile(r"[a-z0-9]+(-[a-z0-9]+)*")  # use .fullmatch
SLUG_MAX = 100  # documents.slug / bots.slug column length
__all__ = ["SLUG_MAX", "SLUG_RE", "next_free", "slugify", "truncate"]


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
