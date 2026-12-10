"""Slug rules (spec §5.3)."""

import re

from app.romanize import slugify

SLUG_RE = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")
__all__ = ["SLUG_RE", "next_free", "slugify"]


def next_free(slug: str, taken: set[str]) -> str:
    """`slug` if free, else the first free `slug-2`, `slug-3`, … (§5.3)."""
    if slug not in taken:
        return slug
    n = 2
    while f"{slug}-{n}" in taken:
        n += 1
    return f"{slug}-{n}"
