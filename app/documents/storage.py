"""Raw uploads and parsed records on disk (spec §3: files never go into MySQL)."""

import asyncio
import hashlib
import json
import os
import shutil
import tempfile
from pathlib import Path
from typing import Any, BinaryIO

from fastapi import UploadFile

from app.config import get_settings
from app.documents.schema import DocSchema

CHUNK = 1024 * 1024


class FileTooLarge(Exception):
    """The upload exceeded MAX_UPLOAD_MB; the partial file was removed."""


def doc_dir(rag_id: str, doc_id: str) -> Path:
    return get_settings().storage_dir / rag_id / doc_id


def _copy_limited(src: BinaryIO, dest: Path, max_bytes: int) -> tuple[str, int]:
    dest.parent.mkdir(parents=True, exist_ok=True)
    digest, size = hashlib.sha256(), 0
    with dest.open("wb") as out:
        while chunk := src.read(CHUNK):
            size += len(chunk)
            if size > max_bytes:
                break
            digest.update(chunk)
            out.write(chunk)
    if size > max_bytes:
        dest.unlink(missing_ok=True)
        raise FileTooLarge
    return digest.hexdigest(), size


async def save_upload(upload: UploadFile, dest: Path, max_bytes: int) -> tuple[str, int]:
    """Copy to `dest` in a thread (up to 50 MB of disk I/O and hashing), stopping as soon as the
    limit is passed. Returns (sha256, size)."""
    return await asyncio.to_thread(_copy_limited, upload.file, dest, max_bytes)


def _write_atomic(path: Path, text: str) -> None:
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)


def write_parsed(directory: Path, records: list[dict[str, Any]], schema: DocSchema) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    lines = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records)
    _write_atomic(directory / "records.jsonl", lines)
    _write_atomic(directory / "schema.json", schema.model_dump_json())


def read_records(directory: Path) -> list[dict[str, Any]]:
    with (directory / "records.jsonl").open(encoding="utf-8") as f:
        return [json.loads(line) for line in f]


def read_schema(directory: Path) -> DocSchema:
    return DocSchema.model_validate_json((directory / "schema.json").read_text(encoding="utf-8"))


def remove_doc(rag_id: str, doc_id: str) -> None:
    shutil.rmtree(doc_dir(rag_id, doc_id), ignore_errors=True)


def remove_rag(rag_id: str) -> None:
    shutil.rmtree(get_settings().storage_dir / rag_id, ignore_errors=True)
