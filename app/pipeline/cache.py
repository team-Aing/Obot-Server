"""Per-document cache under STORAGE_DIR/cache/ (spec §8.3, §8.4): Claude fills keyed by
(content hash, template version) and embedding vectors keyed by (chunk text hash, model).
A retry or an unchanged document reuses them, so it costs no second Claude or embedding call."""

import hashlib
import io
import json
import logging
import os
import tempfile
from pathlib import Path

import numpy as np
from pydantic import ValidationError

from app.config import get_settings
from app.templating import TEMPLATE_VERSION, DocSlots

log = logging.getLogger(__name__)


def _root() -> Path:
    return get_settings().storage_dir / "cache"


def _fill_path(content_hash: str) -> Path:
    return _root() / content_hash / f"fill-{TEMPLATE_VERSION}.json"


def _vectors_path(key: str, model: str) -> Path:
    return _root() / "vectors" / model / f"{key}.npy"


def _write_atomic(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    with os.fdopen(fd, "wb") as f:
        f.write(data)
    os.replace(tmp, path)


def load_fill(content_hash: str) -> DocSlots | None:
    try:
        return DocSlots.model_validate_json(_fill_path(content_hash).read_bytes())
    except FileNotFoundError:
        return None
    except (ValidationError, ValueError):
        log.warning("ignoring unreadable fill cache for %s", content_hash[:12])
        return None


def save_fill(content_hash: str, slots: DocSlots) -> None:
    _write_atomic(_fill_path(content_hash), slots.model_dump_json().encode())


def chunks_key(chunks: list[dict]) -> str:
    h = hashlib.sha256()
    for c in chunks:
        h.update(json.dumps(c, ensure_ascii=False, sort_keys=True).encode())
        h.update(b"\n")
    return h.hexdigest()


def load_vectors(key: str, model: str) -> np.ndarray | None:
    try:
        return np.load(_vectors_path(key, model), allow_pickle=False)
    except FileNotFoundError:
        return None
    except (ValueError, OSError):
        log.warning("ignoring unreadable vector cache for %s", key[:12])
        return None


def save_vectors(key: str, model: str, vectors: np.ndarray) -> None:
    buf = io.BytesIO()
    np.save(buf, vectors.astype(np.float32), allow_pickle=False)
    _write_atomic(_vectors_path(key, model), buf.getvalue())
