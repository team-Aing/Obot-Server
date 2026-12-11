"""Write a sample generated `obot_rag/` package (2 docs + 1 bot, obot mode) into a directory.

Used by CI to smoke-test the generated code on Python 3.10.
Run: uv run python scripts/build_sample_obot_pkg.py OUTDIR
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # repo root, for `app` and `tests`

from tests.obot_runtime.obot_pkg import build_package  # noqa: E402

PRODUCTS = [
    {"id": "p1", "name": "wireless earbuds", "price": 120000},
    {"id": "p2", "name": "smart watch", "price": 250000},
    {"id": "p3", "name": "gaming mouse", "price": 60000},
]
STORES = [
    {"id": "s1", "city": "Seoul", "staff": 12},
    {"id": "s2", "city": "Busan", "staff": 7},
]
DOCS = {"products": ("products.json", PRODUCTS), "stores": ("stores.csv", STORES)}
PROMPT = "You answer questions about the data."
BOTS = {"helper": (["products", "stores"], "friendly", "en", PROMPT)}


def main() -> None:
    out = build_package(Path(sys.argv[1]), DOCS, bots=BOTS)
    print(f"wrote {sum(p.is_file() for p in out.rglob('*'))} files to {out}")


if __name__ == "__main__":
    main()
