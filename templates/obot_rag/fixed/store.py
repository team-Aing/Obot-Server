"""Embedding matrices per document: verified shards (obot) or a local cache (user)."""

import hashlib
import io
import os
import re
import tempfile
import threading
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

from . import embed_client
from .loader import Doc, IndexLoadError, validate_manifest

BATCH = 64


@dataclass
class Index:
    matrix: np.ndarray | None = None
    ready: threading.Event = field(default_factory=threading.Event)
    error: str | None = None
    missing_config: bool = False  # error is an unset variable: no retry until restart
    thread: threading.Thread | None = None
    cache_path: Path | None = None
    lock: threading.Lock = field(default_factory=threading.Lock)


def _open_obot(doc: Doc) -> np.ndarray:
    m = doc.manifest
    parts = []
    for s in m.get("shards", []):
        path = doc.path / s["file"]
        try:
            data = path.read_bytes()
        except OSError:
            raise IndexLoadError(f"{s['file']}: cannot read shard") from None
        if hashlib.sha256(data).hexdigest() != s["sha256"]:
            raise IndexLoadError(f"{s['file']}: sha256 mismatch")
        try:
            arr = np.load(io.BytesIO(data), allow_pickle=False)
        except ValueError:
            raise IndexLoadError(f"{s['file']}: not a valid .npy file") from None
        if arr.ndim != 2 or arr.shape[1] != m["dim"] or arr.shape[0] != s["rows"]:
            raise IndexLoadError(f"{s['file']}: shape {arr.shape} does not match manifest")
        parts.append(arr)
    rows = sum(len(p) for p in parts)
    if rows != m["chunk_count"] or rows != len(doc.chunks):
        raise IndexLoadError(
            f"{doc.slug}/manifest.json: {rows} embedding rows, chunk_count {m['chunk_count']}"
        )
    if not parts:
        return np.zeros((0, 0), dtype=np.float32)
    return np.vstack(parts).astype(np.float32)


def _cache_path(doc: Doc) -> Path:
    model = os.getenv("EMBED_MODEL")
    if not model:
        raise embed_client.MissingEmbeddingConfig("EMBED_MODEL not set")
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", model)
    base = Path(os.getenv("OBOT_CACHE_DIR", ".obot_cache"))
    return base / doc.slug / f"{doc.manifest['content_hash']}-{safe}.f16.npy"


def _read_cache(path: Path, doc: Doc) -> np.ndarray | None:
    try:
        arr = np.load(path, allow_pickle=False)
    except (OSError, ValueError):
        return None
    if arr.ndim != 2 or arr.shape[0] != doc.manifest["chunk_count"]:
        return None
    return arr.astype(np.float32)


def _build(index: Index, doc: Doc) -> None:
    try:
        texts = [c["text"] for c in doc.chunks]
        parts = [
            embed_client.embed(texts[i : i + BATCH], "user", doc.config, doc.manifest)
            for i in range(0, len(texts), BATCH)
        ]
        arr = np.vstack(parts).astype(np.float16) if parts else np.zeros((0, 0), np.float16)
        path = index.cache_path
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
        try:
            with os.fdopen(fd, "wb") as f:
                np.save(f, arr, allow_pickle=False)
            os.replace(tmp, path)
        finally:
            if os.path.exists(tmp):
                os.remove(tmp)
        index.matrix = arr.astype(np.float32)
        index.error = None
        index.ready.set()
    except embed_client.EmbeddingError as e:
        index.error = str(e)
        index.missing_config = isinstance(e, embed_client.MissingEmbeddingConfig)
    except Exception as e:  # never surface str(e): it could carry paths or values
        index.error = f"index build failed: {type(e).__name__}"


def ensure_building(index: Index, doc: Doc) -> None:
    # An unset variable (no cache_path, or missing_config) needs a restart, not a retry.
    with index.lock:
        if index.ready.is_set() or index.cache_path is None or index.missing_config:
            return
        if index.thread is not None and index.thread.is_alive():
            return
        index.error = None
        index.thread = threading.Thread(target=_build, args=(index, doc), daemon=True)
        index.thread.start()


def open_index(doc: Doc) -> Index:
    index = Index()
    validate_manifest(doc.manifest, doc.slug)
    if doc.manifest["embedding_mode"] == "obot":
        index.matrix = _open_obot(doc)
        index.ready.set()
        return index
    try:
        index.cache_path = _cache_path(doc)
    except embed_client.MissingEmbeddingConfig as e:
        index.error = str(e)
        index.missing_config = True
        return index
    cached = _read_cache(index.cache_path, doc)
    if cached is not None:
        index.matrix = cached
        index.ready.set()
    else:
        ensure_building(index, doc)
    return index
