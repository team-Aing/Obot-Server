"""Reads the data files OBot generated: data/*/ documents and bots/*.md."""

import json
from dataclasses import dataclass
from pathlib import Path

TEMPLATE_MAJOR = 1


class IndexLoadError(Exception):
    pass


@dataclass
class Doc:
    slug: str
    config: dict
    chunking: dict
    prompt: str
    routing: dict
    manifest: dict
    records: list
    chunks: list
    path: Path


@dataclass
class Bot:
    slug: str
    documents: list
    tone: str
    language: str
    system_prompt: str


def _text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as e:
        raise IndexLoadError(f"cannot read {path.name}: {type(e).__name__}") from None


def _json(path: Path):
    try:
        return json.loads(_text(path))
    except ValueError:
        raise IndexLoadError(f"{path.name} is not valid JSON") from None


def _jsonl(path: Path) -> list:
    rows = []
    for n, line in enumerate(_text(path).splitlines(), 1):
        if not line.strip():
            continue
        try:
            rows.append(json.loads(line))
        except ValueError:
            raise IndexLoadError(f"{path.name} line {n} is not valid JSON") from None
    return rows


def _check_major(version, name: str) -> None:
    try:
        major = int(str(version).split(".")[0])
    except ValueError:
        major = None
    if major != TEMPLATE_MAJOR:
        raise IndexLoadError(
            f"{name}: obot_template_version {version!r} != runtime major {TEMPLATE_MAJOR}"
        )


def _load_doc(d: Path) -> Doc:
    config = _json(d / "config.json")
    manifest = _json(d / "manifest.json")
    _check_major(config.get("obot_template_version"), f"{d.name}/config.json")
    _check_major(manifest.get("obot_template_version"), f"{d.name}/manifest.json")
    return Doc(
        slug=d.name,
        config=config,
        chunking=_json(d / "chunking.json"),
        prompt=_text(d / "prompt.md"),
        routing=_json(d / "routing.json"),
        manifest=manifest,
        records=_jsonl(d / "records.jsonl"),
        chunks=_jsonl(d / "chunks.jsonl"),
        path=d,
    )


def load_docs(base: Path) -> dict:
    root = Path(base) / "data"
    if not root.is_dir():
        return {}
    return {d.name: _load_doc(d) for d in sorted(root.iterdir()) if d.is_dir()}


def _load_bot(path: Path) -> Bot:
    lines = _text(path).split("\n")
    try:
        end = lines.index("---", 1)
        if lines[0] != "---":
            raise ValueError
        head = dict(ln.split(": ", 1) for ln in lines[1:end])
        docs = [s.strip() for s in head["documents"].split(",") if s.strip()]
        return Bot(
            slug=head["slug"],
            documents=docs,
            tone=head["tone"],
            language=head["language"],
            system_prompt="\n".join(lines[end + 1 :]).rstrip("\n"),
        )
    except (ValueError, KeyError):
        raise IndexLoadError(f"{path.name}: bad bot front-matter") from None


def load_bots(base: Path) -> dict:
    root = Path(base) / "bots"
    if not root.is_dir():
        return {}
    return {p.stem: _load_bot(p) for p in sorted(root.glob("*.md"))}
