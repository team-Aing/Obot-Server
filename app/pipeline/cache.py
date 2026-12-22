"""Cache in the document's own folder (spec §8.3, §8.4), so deleting the document or its RAG deletes
it too: Claude fills keyed by (content hash, template version) and embedding vectors keyed by
(chunk text hash, model). A retry or an unchanged document costs no second Claude or embedding
call."""

import hashlib
import io
import json
import logging
import os
import tempfile
from pathlib import Path

import numpy as np
from pydantic import ValidationError

from app.templating import TEMPLATE_VERSION, DocSlots

log = logging.getLogger(__name__)


def _fill_path(directory: Path, content_hash: str) -> Path:
    return directory / "cache" / f"fill-{content_hash}-{TEMPLATE_VERSION}.json"


def _vectors_path(directory: Path, key: str, model: str) -> Path:
    return directory / "cache" / f"vectors-{key}-{model}.npy"


def _write_atomic(path: Path, data: bytes) -> None:
    path.parent.mkdir(exist_ok=True)  # no parents: never bring back a deleted document's folder
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    with os.fdopen(fd, "wb") as f:
        f.write(data)
    os.replace(tmp, path)


def load_fill(directory: Path, content_hash: str) -> DocSlots | None:
    try:
        return DocSlots.model_validate_json(_fill_path(directory, content_hash).read_bytes())
    except FileNotFoundError:
        return None
    except (ValidationError, ValueError):
        log.warning("ignoring unreadable fill cache for %s", content_hash[:12])
        return None


def save_fill(directory: Path, content_hash: str, slots: DocSlots) -> None:
    _write_atomic(_fill_path(directory, content_hash), slots.model_dump_json().encode())


def chunks_key(chunks: list[dict]) -> str:
    h = hashlib.sha256()
    for c in chunks:
        h.update(json.dumps(c, ensure_ascii=False, sort_keys=True).encode())
        h.update(b"\n")
    return h.hexdigest()


def load_vectors(directory: Path, key: str, model: str) -> np.ndarray | None:
    try:
        return np.load(_vectors_path(directory, key, model), allow_pickle=False)
    except FileNotFoundError:
        return None
    except (ValueError, OSError):
        log.warning("ignoring unreadable vector cache for %s", key[:12])
        return None


def save_vectors(directory: Path, key: str, model: str, vectors: np.ndarray) -> None:
    buf = io.BytesIO()
    np.save(buf, vectors.astype(np.float32), allow_pickle=False)
    _write_atomic(_vectors_path(directory, key, model), buf.getvalue())
