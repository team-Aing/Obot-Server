"""Write a sample generated `obot_rag/` package (2 docs + 1 bot, obot mode) into a directory.

Used by CI to smoke-test the generated code on Python 3.10.
Run: uv run python scripts/build_sample_obot_pkg.py OUTDIR
"""

import hashlib
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # repo root, for `app`

from app.templating import (  # noqa: E402
    assign_ids,
    build_index_files,
    chunk_records,
    default_slots,
    fixed_files,
    render_bot,
    render_document,
)

OBOT_URL = "https://obot.test"
MODEL = "obot-embed-v1"
DIM = 8
PRODUCTS = [
    {"id": "p1", "name": "wireless earbuds", "price": 120000},
    {"id": "p2", "name": "smart watch", "price": 250000},
    {"id": "p3", "name": "gaming mouse", "price": 60000},
]
STORES = [
    {"id": "s1", "city": "Seoul", "staff": 12},
    {"id": "s2", "city": "Busan", "staff": 7},
]


def fake_vectors(slug: str, rows: int) -> np.ndarray:
    seed = int.from_bytes(hashlib.sha256(slug.encode()).digest()[:4], "big")
    return np.random.default_rng(seed).normal(size=(rows, DIM)).astype(np.float32) + 0.1


def document_files(slug: str, filename: str, records: list[dict]) -> dict[str, bytes]:
    slots = default_slots(records, filename)
    files = {k: v.encode() for k, v in render_document(slug, filename, slots, OBOT_URL).items()}
    rows = len(chunk_records(assign_ids(records, slots.config.id_field), slots))
    vectors = fake_vectors(slug, rows)
    files.update(build_index_files(slug, records, slots, "obot", MODEL, vectors))
    return files


def bot_files(slug: str, doc_slugs: list[str]) -> dict[str, bytes]:
    rendered = render_bot(slug, doc_slugs, "friendly", "en", "You answer questions about the data.")
    return {k: v.encode() for k, v in rendered.items()}


def main() -> None:
    out = Path(sys.argv[1])
    files = dict(fixed_files())
    files.update(document_files("products", "products.json", PRODUCTS))
    files.update(document_files("stores", "stores.csv", STORES))
    files.update(bot_files("helper", ["products", "stores"]))
    for rel, data in files.items():
        path = out / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    print(f"wrote {len(files)} files to {out}")


if __name__ == "__main__":
    main()
