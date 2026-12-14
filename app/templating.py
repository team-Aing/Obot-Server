"""Slot models, validation, and deterministic defaults for the generated-chatbot templates."""

import hashlib
import importlib.util
import io
import json
import math
import re
from pathlib import Path
from typing import Literal

import numpy as np
from jinja2 import Environment, FileSystemLoader, StrictUndefined
from pydantic import BaseModel

TEMPLATES_DIR = Path(__file__).resolve().parent.parent / "templates"
TEMPLATE_VERSION = (TEMPLATES_DIR / "VERSION").read_text().strip()
REQUIRED_PACKAGES = ["numpy>=1.26", "httpx>=0.27"]

_spec = importlib.util.spec_from_file_location(
    "obot_rag_chunker", TEMPLATES_DIR / "obot_rag" / "fixed" / "chunker.py"
)
chunker = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(chunker)

Strategy = Literal["record", "record_split", "field_group"]

KEY_LIKE = re.compile(
    # the look-behind keeps words like "risk-assessment" or "task_x" from matching a prefix
    r"(?<![A-Za-z0-9_\-])(?:sk-[A-Za-z0-9_\-]{8,}|obk_\w+|gh[pos]_\w+|github_pat_\w+|AKIA[0-9A-Z]{16})"
    r"|(?=[A-Za-z0-9_\-]*[A-Za-z])(?=[A-Za-z0-9_\-]*\d)[A-Za-z0-9_\-]{32,}"
)
_JINJA = ("{{", "{%", "{#")
_SQL = re.compile(r"\bselect\b.*\bfrom\b", re.I | re.S)
_NUMERIC_RATIO = 0.95
_ID_NAME = re.compile(r"(?:^|[_\- ])id$", re.I)
_ID_CAMEL = re.compile(r"[a-z0-9](?:Id|ID)$")
_SLUG = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")


class ConfigSlots(BaseModel):
    id_field: str | None
    text_fields: list[str]
    numeric_fields: list[str]
    filter_fields: list[str]
    display_fields: list[str]
    doc_summary: str
    default_top_k: int
    query_task: str


class ChunkingSlots(BaseModel):
    strategy: Strategy
    max_chars: int
    overlap: int
    record_template: str


class PromptSlots(BaseModel):
    service_context: str
    description: str
    answer_rules: list[str]
    aggregate_hint: str


class RoutingSlots(BaseModel):
    search_examples: list[str]
    aggregate_examples: list[str]


class DocSlots(BaseModel):
    config: ConfigSlots
    chunking: ChunkingSlots
    prompt: PromptSlots
    routing: RoutingSlots
    config_source: Literal["claude", "default"] = "claude"


def record_fields(records: list[dict]) -> list[str]:
    seen: dict[str, None] = {}
    for r in records:
        for k in r:
            seen.setdefault(k, None)
    return list(seen)


def is_number(v) -> bool:
    if isinstance(v, bool):
        return False
    try:
        return math.isfinite(float(v)) if isinstance(v, (int, float, str)) else False
    except (ValueError, OverflowError):
        return False


def _numeric_share(field: str, records: list[dict]) -> float:
    values = [r[field] for r in records if r.get(field) is not None]
    return sum(map(is_number, values)) / len(values) if values else 0.0


def _check_prose(name: str, text: str, max_len: int, errors: list[str]) -> None:
    if len(text) > max_len:
        errors.append(f"{name}: longer than {max_len} chars")
    if any(t in text for t in _JINJA):
        errors.append(f"{name}: template syntax not allowed")
    if KEY_LIKE.search(text):
        errors.append(f"{name}: looks like a secret key")


def _check_slug(slug: str) -> None:
    if not _SLUG.fullmatch(slug):
        raise ValueError(f"invalid slug {slug!r}: use lowercase letters, digits and single '-'")


def _too_long(records: list[dict], template: str, max_chars: int) -> bool:
    return any(len(chunker.render_template(template, r)) > max_chars for r in records)


def _check_record_template(
    ch: ChunkingSlots, id_field: str | None, records: list[dict], errors: list[str]
) -> None:
    _check_prose("chunking.record_template", ch.record_template, 2000, errors)
    if ch.strategy == "record" and _too_long(records, ch.record_template, ch.max_chars):
        errors.append("chunking.strategy: record produces chunks over max_chars; use record_split")
    if ch.strategy == "record_split" and id_field and f"{{{id_field}}}" not in ch.record_template:
        errors.append(f"chunking.record_template: record_split needs {{{id_field}}}")


def _check_id_field(
    id_field: str | None, fields: set, records: list[dict], errors: list[str]
) -> None:
    if "_id" in fields and id_field != "_id":
        errors.append('config.id_field: records already have "_id"; use "_id"')
        return
    if id_field is None:
        return
    if id_field not in fields:
        errors.append(f"config.id_field: unknown field {id_field!r}")
        return
    problem = _id_values_problem(id_field, records)
    if problem:
        errors.append(f"config.id_field: {id_field!r} has {problem} values")


def _id_value(v) -> str:
    """Record id as text; a MongoDB Extended JSON {"$oid": ...} becomes the bare id."""
    if isinstance(v, dict) and list(v) == ["$oid"]:
        v = v["$oid"]
    return str(v)


def _id_values_problem(id_field: str, records: list[dict]) -> str | None:
    values = [r.get(id_field) for r in records]
    if any(v is None for v in values):
        return "missing"
    if len({_id_value(v) for v in values}) != len(values):
        return "duplicate"
    return None


def _check_config(c: ConfigSlots, fields: set, records: list[dict], errors: list[str]) -> None:
    for name in ("text_fields", "numeric_fields", "filter_fields", "display_fields"):
        for f in getattr(c, name):
            if f not in fields:
                errors.append(f"config.{name}: unknown field {f!r}")
    for f in c.numeric_fields:
        if f in fields and _numeric_share(f, records) < _NUMERIC_RATIO:
            errors.append(f"config.numeric_fields: {f!r} is less than 95% numeric")
    _check_id_field(c.id_field, fields, records, errors)
    if not 3 <= c.default_top_k <= 20:
        errors.append("config.default_top_k: must be between 3 and 20")


def _check_chunking(
    ch: ChunkingSlots, id_field: str | None, fields: set, records: list[dict], errors: list[str]
) -> None:
    if not 200 <= ch.max_chars <= 4000:
        errors.append("chunking.max_chars: must be between 200 and 4000")
    if not 0 <= ch.overlap < ch.max_chars:
        errors.append("chunking.overlap: must be >= 0 and less than max_chars")
    for name in chunker.PLACEHOLDER.findall(ch.record_template):
        if name not in fields:
            errors.append(f"chunking.record_template: unknown field {name!r}")
    _check_record_template(ch, id_field, records, errors)


def _check_prompt(p: PromptSlots, c: ConfigSlots, errors: list[str]) -> None:
    _check_prose("prompt.service_context", p.service_context, 500, errors)
    _check_prose("prompt.description", p.description, 1000, errors)
    _check_prose("prompt.aggregate_hint", p.aggregate_hint, 500, errors)
    _check_prose("config.doc_summary", c.doc_summary, 300, errors)
    _check_prose("config.query_task", c.query_task, 300, errors)
    if len(p.answer_rules) > 10:
        errors.append("prompt.answer_rules: at most 10 rules")
    for i, rule in enumerate(p.answer_rules):
        _check_prose(f"prompt.answer_rules[{i}]", rule, 200, errors)


def _check_routing(rt: RoutingSlots, errors: list[str]) -> None:
    for name in ("search_examples", "aggregate_examples"):
        items = getattr(rt, name)
        if not 3 <= len(items) <= 8:
            errors.append(f"routing.{name}: needs 3 to 8 items")
        for i, s in enumerate(items):
            _check_prose(f"routing.{name}[{i}]", s, 200, errors)
            if _SQL.search(s):
                errors.append(f"routing.{name}[{i}]: must not contain SQL")


def validate_slots(slots: DocSlots, records: list[dict]) -> list[str]:
    errors: list[str] = []
    fields = set(record_fields(records))
    _check_config(slots.config, fields, records, errors)
    _check_chunking(slots.chunking, slots.config.id_field, fields, records, errors)
    _check_prompt(slots.prompt, slots.config, errors)  # doc_summary/query_task are prose too
    _check_routing(slots.routing, errors)
    return errors


def _safe_name(filename: str) -> str:
    name = re.sub(r"[{}%#]", "", filename)
    name = KEY_LIKE.sub("문서", name).strip()[:200]
    # truncation can cut a key-like run below its pattern length; re-check
    return "문서" if not name or KEY_LIKE.search(name) else name


def _default_strategy(records: list[dict], template: str, max_chars: int) -> Strategy:
    return "record_split" if _too_long(records, template, max_chars) else "record"


def default_slots(records: list[dict], filename: str) -> DocSlots:
    fields = record_fields(records)
    numeric = [f for f in fields if _numeric_share(f, records) >= _NUMERIC_RATIO]
    text = [f for f in fields if f not in numeric]
    # A user `_id` (e.g. a MongoDB export) is the record id; never overwrite it.
    id_field = (
        "_id"
        if "_id" in fields
        else next(
            (
                f
                for f in fields
                if (_ID_NAME.search(f) or _ID_CAMEL.search(f))
                and all(r.get(f) is not None for r in records)
                and len({str(r[f]) for r in records}) == len(records)
            ),
            None,
        )
    )
    name = _safe_name(filename)
    # every field is in text or numeric, so a detected id_field is always in the template
    template = "\n".join(f"{f}: {{{f}}}" for f in text + numeric)
    return DocSlots(
        config=ConfigSlots(
            id_field=id_field,
            text_fields=text,
            numeric_fields=numeric,
            filter_fields=[],
            display_fields=fields[:5],
            doc_summary=f"{name} 데이터",
            default_top_k=5,
            query_task="Given a question, retrieve records that answer it",
        ),
        chunking=ChunkingSlots(
            strategy=_default_strategy(records, template, 1000),
            max_chars=1000,
            overlap=0,
            record_template=template,
        ),
        prompt=PromptSlots(
            service_context="", description=f"{name} 데이터", answer_rules=[], aggregate_hint=""
        ),
        routing=RoutingSlots(
            search_examples=[
                "이 데이터에서 관련 항목을 찾아줘",
                "이 데이터에서 특정 이름을 찾아줘",
                "이 데이터에서 설명이 비슷한 것을 찾아줘",
            ],
            aggregate_examples=["전체 몇 개야?", "가장 큰 값은?", "평균은 얼마야?"],
        ),
        config_source="default",
    )


def assign_ids(records: list[dict], id_field: str | None) -> list[dict]:
    # every index path passes here, default slots included, so the check lives here
    if id_field != "_id" and any("_id" in r for r in records):
        raise ValueError('records already have "_id"; set config.id_field to "_id"')
    problem = id_field and _id_values_problem(id_field, records)
    if problem:
        raise ValueError(f"config.id_field: {id_field!r} has {problem} values")
    return [
        {**r, "_id": _id_value(r[id_field]) if id_field else str(i)} for i, r in enumerate(records)
    ]


_ENV = Environment(
    loader=FileSystemLoader(TEMPLATES_DIR / "obot_rag" / "fill"),
    undefined=StrictUndefined,
    autoescape=False,  # noqa: S701 - output is JSON/Markdown, not HTML
    keep_trailing_newline=True,
    trim_blocks=True,
    lstrip_blocks=True,
)


def fixed_files() -> dict[str, bytes]:
    root = TEMPLATES_DIR / "obot_rag" / "fixed"
    return {
        f"obot_rag/{p.relative_to(root).as_posix()}": p.read_bytes()
        for p in sorted(root.rglob("*"))
        if p.is_file() and "__pycache__" not in p.parts and p.suffix != ".pyc"
    }


def render_document(
    doc_slug: str, filename: str, slots: DocSlots, obot_base_url: str
) -> dict[str, str]:
    _check_slug(doc_slug)
    ctx = {
        "c": slots.config,
        "ch": slots.chunking,
        "p": slots.prompt,
        "r": slots.routing,
        "slug": doc_slug,
        "filename": filename,
        "template_version": TEMPLATE_VERSION,
        "config_source": slots.config_source,
        "obot_base_url": obot_base_url,
    }
    base = f"obot_rag/data/{doc_slug}"
    return {
        f"{base}/{name}": _ENV.get_template(f"{name}.j2").render(ctx)
        for name in ("config.json", "chunking.json", "prompt.md", "routing.json")
    }


def _check_bot_header(bot_slug: str, doc_slugs: list[str], tone: str, language: str) -> None:
    for slug in (bot_slug, *doc_slugs):
        _check_slug(slug)
    if not doc_slugs or len(set(doc_slugs)) != len(doc_slugs):
        raise ValueError("a bot needs one or more distinct document slugs")
    for v in (tone, language):
        if not v.strip():
            raise ValueError("tone and language must not be empty")
        if "\n" in v or "\r" in v or "---" in v:
            raise ValueError("front-matter values must not contain a newline or '---'")


def render_bot(
    bot_slug: str, doc_slugs: list[str], tone: str, language: str, system_prompt: str
) -> dict[str, str]:
    _check_bot_header(bot_slug, doc_slugs, tone, language)
    if KEY_LIKE.search(system_prompt):
        raise ValueError("system_prompt looks like it contains a secret key")
    text = _ENV.get_template("bot.md.j2").render(
        slug=bot_slug,
        documents=doc_slugs,
        tone=tone,
        language=language,
        system_prompt=system_prompt,
    )
    return {f"obot_rag/bots/{bot_slug}.md": text}


def chunk_records(records: list[dict], slots: DocSlots) -> list[dict]:
    return chunker.chunk_records(records, slots.chunking.model_dump(), slots.config.model_dump())


def _jsonl(rows: list[dict]) -> bytes:
    return "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows).encode()


def prepare_index(records: list[dict], slots: DocSlots) -> tuple[list[dict], list[dict]]:
    """Records with `_id` and their chunks: the one chunking path for embedding and files."""
    recs = assign_ids(records, slots.config.id_field)
    return recs, chunk_records(recs, slots)


def build_index_files(
    doc_slug: str,
    recs: list[dict],
    chunks: list[dict],
    mode: Literal["obot", "user"],
    model: str | None,
    vectors: np.ndarray | None,
    shard_bytes: int = 45 * 1024 * 1024,
) -> dict[str, bytes]:
    _check_slug(doc_slug)
    if (mode == "obot") != (vectors is not None):
        raise ValueError("vectors are required in obot mode and not allowed in user mode")
    if mode == "obot" and not model:
        raise ValueError("model is required in obot mode")
    chunks_bytes = _jsonl(chunks)
    base = f"obot_rag/data/{doc_slug}"
    files = {f"{base}/records.jsonl": _jsonl(recs), f"{base}/chunks.jsonl": chunks_bytes}

    shards: list[dict] = []
    dim = None
    if vectors is not None:
        if vectors.ndim != 2 or vectors.shape[0] != len(chunks):
            raise ValueError("vectors must have shape (len(chunks), dim)")
        if not np.isfinite(vectors).all():
            raise ValueError("vectors contain NaN or inf")
        dim = int(vectors.shape[1])
        v = vectors.astype(np.float32)
        norms = np.linalg.norm(v, axis=1, keepdims=True)
        v = (v / np.where(norms == 0, 1, norms)).astype(np.float16)
        per = max(1, (shard_bytes - 128) // (dim * 2))
        for n, start in enumerate(range(0, len(v), per)):
            buf = io.BytesIO()
            np.save(buf, v[start : start + per], allow_pickle=False)
            data = buf.getvalue()
            name = f"embeddings-{n:03d}.f16.npy"
            files[f"{base}/{name}"] = data
            shards.append(
                {
                    "file": name,
                    "rows": len(v[start : start + per]),
                    "sha256": hashlib.sha256(data).hexdigest(),
                }
            )

    manifest = {
        "obot_template_version": TEMPLATE_VERSION,
        "slug": doc_slug,
        "embedding_mode": mode,
        "embedding_model": model if mode == "obot" else None,
        "dim": dim,
        "normalized": True,
        "content_hash": hashlib.sha256(chunks_bytes).hexdigest(),
        "chunk_count": len(chunks),
        "shards": shards,
    }
    files[f"{base}/manifest.json"] = (
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n"
    ).encode()
    return files
