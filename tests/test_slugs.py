"""§5.3 slug rules: Revised Romanization + next free suffix."""

import pytest

from app.slugs import SLUG_RE, next_free, slugify


@pytest.mark.parametrize(
    "text,slug",
    [
        ("상품 안내", "sangpum-annae"),  # spec §5.3 branch example
        ("상품목록", "sangpummongnok"),  # spec §5.3 slug example (nasalization)
        ("한국어", "hangugeo"),  # liaison
        ("신라", "silla"),  # lateralization
        ("종로", "jongno"),
        ("백마", "baengma"),
        ("설날", "seollal"),
        ("왕십리", "wangsimni"),
        ("앞마당", "ammadang"),
        ("읽어", "ilgeo"),  # double final carried over
        ("값이", "gapsi"),
        ("좋아", "joa"),  # silent ㅎ
        ("라면", "ramyeon"),  # word-initial ㄹ
        ("고객 FAQ", "gogaek-faq"),
        ("Products v2.csv", "products-v2-csv"),
        ("  --  ", ""),
        ("😀", ""),
    ],
)
def test_slugify(text, slug):
    assert slugify(text) == slug
    assert slug == "" or SLUG_RE.fullmatch(slug)


def test_next_free():
    assert next_free("products", set()) == "products"
    assert next_free("products", {"products"}) == "products-2"
    assert next_free("products", {"products", "products-2", "products-3"}) == "products-4"


def test_nfd_input_romanizes_like_nfc():
    import unicodedata

    assert slugify(unicodedata.normalize("NFD", "상품목록.csv")) == "sangpummongnok-csv"


def test_next_free_stays_within_column_length():
    base = "a" * 100
    out = next_free(base, {base})
    assert len(out) <= 100 and out.endswith("-2") and SLUG_RE.fullmatch(out)
    hyphenated = "-".join(["word"] * 25)[:100].rstrip("-")
    out = next_free(hyphenated, {hyphenated})
    assert len(out) <= 100 and SLUG_RE.fullmatch(out)


def test_truncate_cuts_at_hyphen():
    from app.slugs import truncate

    assert truncate("sangpum-annae-jeongbo", 14) == "sangpum-annae"
    assert truncate("short", 10) == "short"
    assert truncate("abcdef", 3) == "abc"
