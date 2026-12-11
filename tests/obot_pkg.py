"""Build a generated `obot_rag` package into a directory and import it fresh (Tasks 4-7)."""

import hashlib
import importlib
import sys
from pathlib import Path
from types import SimpleNamespace

import numpy as np

from app.templating import (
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


def fake_vectors(slug: str, rows: int, dim: int) -> np.ndarray:
    seed = int.from_bytes(hashlib.sha256(slug.encode()).digest()[:4], "big")
    return np.random.default_rng(seed).normal(size=(rows, dim)).astype(np.float32) + 0.1


def build_package(
    tmp_path: Path,
    docs: dict[str, tuple[str, list[dict]]],
    mode: str = "obot",
    bots: dict[str, tuple[list[str], str, str, str]] | None = None,
    dim: int = 8,
    shard_bytes: int = 45 * 1024 * 1024,
) -> Path:
    """docs: slug -> (filename, records); bots: slug -> (doc_slugs, tone, language, prompt)."""
    files: dict[str, bytes] = dict(fixed_files())
    for slug, (filename, records) in docs.items():
        slots = default_slots(records, filename)
        for k, v in render_document(slug, filename, slots, OBOT_URL).items():
            files[k] = v.encode()
        vectors = None
        if mode == "obot":
            n = len(chunk_records(assign_ids(records, slots.config.id_field), slots))
            vectors = fake_vectors(slug, n, dim)
        files.update(
            build_index_files(
                slug,
                records,
                slots,
                mode,
                MODEL if mode == "obot" else None,
                vectors,
                shard_bytes=shard_bytes,
            )
        )
    for slug, (doc_slugs, tone, language, prompt) in (bots or {}).items():
        for k, v in render_bot(slug, doc_slugs, tone, language, prompt).items():
            files[k] = v.encode()
    for rel, data in files.items():
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
    return tmp_path


def purge_obot_modules() -> None:
    for name in [n for n in sys.modules if n == "obot_rag" or n.startswith("obot_rag.")]:
        del sys.modules[name]


def import_fresh(tmp_path: Path, transport=None) -> SimpleNamespace:
    """Import the package under tmp_path; `transport` becomes embed_client.TRANSPORT."""
    purge_obot_modules()
    sys.path.insert(0, str(tmp_path))
    importlib.invalidate_caches()
    mods = SimpleNamespace(
        **{
            n: importlib.import_module(f"obot_rag.{n}")
            for n in ("loader", "embed_client", "store", "chunker")
        }
    )
    mods.embed_client.TRANSPORT = transport
    return mods


def cleanup(tmp_path: Path) -> None:
    purge_obot_modules()
    while str(tmp_path) in sys.path:
        sys.path.remove(str(tmp_path))
