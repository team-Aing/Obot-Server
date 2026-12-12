"""The file set of one PR (spec §9) and the minimal, idempotent edits to the user's own files.

Every edit is a pure function of the current file text: it returns the new text, or None when
nothing needs to change. Existing lines are never reordered or removed, and the file's line
ending is kept.
"""

import re
from dataclasses import dataclass, field

from app.config import get_settings
from app.routers.rags import ENV_KEYS
from app.slugs import SLUG_RE
from app.templating import REQUIRED_PACKAGES, DocSlots, fixed_files, render_document

ANSWER_LLM_KEYS = ["ANTHROPIC_API_KEY", "OPENAI_API_KEY", "OBOT_LLM_KEY"]
ROUTER_IMPORT = "from obot_rag.router import router as obot_router"
GITATTRIBUTES_LINE = "obot_rag/data/**/*.npy binary linguist-generated=true"
GITIGNORE_LINE = ".obot_cache/"

_APP_RE = re.compile(r"^(\w+)\s*(?::[^=\n]+)?=\s*FastAPI\(", re.M)
_ENV_NAME_RE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=")
_PKG_NAME_RE = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)")


# --- line helpers ---------------------------------------------------------------------------


def _newline(text: str) -> str:
    return "\r\n" if "\r\n" in text else "\n"


def _append(text: str | None, lines: list[str]) -> str:
    text = text or ""
    nl = _newline(text)
    if text and not text.endswith(("\n", "\r")):
        text += nl
    return text + "".join(line + nl for line in lines)


def _stripped(text: str | None) -> set[str]:
    return {line.strip() for line in (text or "").splitlines()}


def _pkg_name(spec: str) -> str:
    m = _PKG_NAME_RE.match(spec)
    return re.sub(r"[-_.]+", "-", m.group(1)).lower() if m else ""


# --- user-file edits ------------------------------------------------------------------------


def _statement_end(lines: list[str], start: int) -> int:
    """Index of the last line of the statement starting at `start` (bracket balance).
    shortcut: ignores brackets inside strings; fine for import/app-construction lines."""
    depth = 0
    for i in range(start, len(lines)):
        depth += lines[i].count("(") - lines[i].count(")")
        if depth <= 0:
            return i
    return len(lines) - 1


def add_router_lines(text: str) -> str | None:
    """The 2 router lines (§9): the import after the last top-level import, include_router right
    after the `app = FastAPI(...)` statement. None if present already or there is no app."""
    m = _APP_RE.search(text)
    if m is None:
        return None
    include = f"{m.group(1)}.include_router(obot_router)"
    present = _stripped(text)
    if ROUTER_IMPORT in present and include in present:
        return None
    nl = _newline(text)
    lines = text.splitlines()
    app_line = text[: m.start()].count("\n")
    inserts: list[tuple[int, str]] = []
    if include not in present:
        inserts.append((_statement_end(lines, app_line) + 1, include))
    if ROUTER_IMPORT not in present:
        imports = [
            i for i, ln in enumerate(lines[:app_line]) if ln.startswith(("import ", "from "))
        ]
        at = _statement_end(lines, imports[-1]) + 1 if imports else app_line
        inserts.append((at, ROUTER_IMPORT))
    for at, line in sorted(inserts, reverse=True):
        lines.insert(at, line)
    return nl.join(lines) + nl


def add_env_names(text: str | None, names: list[str]) -> str | None:
    have = {m.group(1) for ln in (text or "").splitlines() if (m := _ENV_NAME_RE.match(ln))}
    missing = [f"{n}=" for n in names if n not in have]
    return _append(text, missing) if missing else None


def _add_line(text: str | None, line: str, aliases: set[str]) -> str | None:
    return None if _stripped(text) & aliases else _append(text, [line])


def add_gitattributes(text: str | None) -> str | None:
    return _add_line(text, GITATTRIBUTES_LINE, {GITATTRIBUTES_LINE})


def add_gitignore(text: str | None) -> str | None:
    return _add_line(text, GITIGNORE_LINE, {".obot_cache/", ".obot_cache", "/.obot_cache/"})


def add_requirements(text: str, packages: list[str]) -> str | None:
    have = {_pkg_name(ln) for ln in text.splitlines() if not ln.lstrip().startswith(("#", "-"))}
    missing = [p for p in packages if _pkg_name(p) not in have]
    return _append(text, missing) if missing else None


def _deps_array(text: str) -> tuple[int, int] | None:
    """(index of '[', index of the matching ']') of `[project] dependencies`, or None."""
    section = re.search(r"^\[project\][ \t]*$", text, re.M)
    if section is None:
        return None
    nxt = re.search(r"^\[", text[section.end() :], re.M)
    end = section.end() + nxt.start() if nxt else len(text)
    m = re.search(r"^dependencies\s*=\s*\[", text[section.end() : end], re.M)
    if m is None:
        return None
    open_at = section.end() + m.end() - 1
    quote = None
    for i in range(open_at + 1, end):
        c = text[i]
        if quote:
            quote = None if c == quote else quote
        elif c in "\"'":
            quote = c
        elif c == "]":
            return open_at, i
    return None


def has_project_deps(text: str) -> bool:
    return _deps_array(text) is not None


def add_pyproject_deps(text: str, packages: list[str]) -> str | None:
    span = _deps_array(text)
    if span is None:
        return None
    open_at, close_at = span
    body = text[open_at + 1 : close_at]
    have = {_pkg_name(s) for s in re.findall(r"[\"']([^\"']+)[\"']", body)}
    missing = [p for p in packages if _pkg_name(p) not in have]
    if not missing:
        return None
    before = text[:close_at].rstrip()
    comma = "" if before.endswith((",", "[")) else ","
    if "\n" not in body:  # one-line array: dependencies = ["a", "b"]
        sep = "" if before.endswith("[") else " "
        added = ", ".join(f'"{p}"' for p in missing)
        return f"{before}{comma}{sep}{added}{text[close_at:]}"
    nl = _newline(text)
    item = re.search(r"^([ \t]+)[\"']", body, re.M)
    indent = item.group(1) if item else "    "
    line_start = text.rfind("\n", 0, close_at) + 1
    if text[line_start:close_at].strip():  # `]` shares a line with the last item
        line_start = close_at
        added = nl + "".join(f'{indent}"{p}",{nl}' for p in missing)
    else:
        added = "".join(f'{indent}"{p}",{nl}' for p in missing)
    head = text[:line_start]
    if comma:
        last = len(head.rstrip())
        head = head[:last] + "," + head[last:]
    return head + added + text[line_start:]


# --- the PR file set ------------------------------------------------------------------------


@dataclass
class DocBuild:
    doc_id: str
    slug: str
    filename: str
    slots: DocSlots
    index_files: dict[str, bytes]


@dataclass
class FileSet:
    files: dict[str, bytes] = field(default_factory=dict)
    kinds: dict[str, str] = field(default_factory=dict)
    # folders this PR owns outright: any file under them that `files` does not write is deleted
    # (a removed document's folder, and a shipped document's stale files such as an old shard)
    sync_dirs: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def add(self, path: str, data: bytes | str, kind: str) -> None:
        self.files[path] = data.encode() if isinstance(data, str) else data
        self.kinds[path] = kind


def env_names(mode: str) -> list[str]:
    return [*ENV_KEYS[mode], *ANSWER_LLM_KEYS]


def user_file_paths(target: dict, mode: str) -> list[str]:
    paths = [".env.example", "pyproject.toml", "requirements.txt"]
    if target.get("auto_router") and target.get("fastapi_app"):
        paths.append(target["fastapi_app"])
    paths.append(".gitattributes" if mode == "obot" else ".gitignore")
    return paths


def _check_slug(slug: str) -> str:
    if not SLUG_RE.fullmatch(slug):  # slugs become repo paths: never let one escape data/
        raise ValueError(f"invalid slug: {slug!r}")
    return slug


def _edit_user_files(fs: FileSet, mode: str, target: dict, user_files: dict[str, str | None]):
    def put(path: str, new: str | None, kind: str) -> None:
        if new is not None:
            fs.add(path, new, kind)

    put(".env.example", add_env_names(user_files.get(".env.example"), env_names(mode)), "env_names")
    if mode == "obot":
        put(".gitattributes", add_gitattributes(user_files.get(".gitattributes")), "generated")
    else:
        put(".gitignore", add_gitignore(user_files.get(".gitignore")), "generated")

    app_path = target.get("fastapi_app")
    if target.get("auto_router") and app_path:
        text = user_files.get(app_path)
        new = add_router_lines(text) if text is not None else None
        put(app_path, new, "router")
        if new is None and (text is None or ROUTER_IMPORT not in text):
            fs.notes.append(f"`{app_path}`에 라우터를 자동으로 추가하지 못했어요")

    pyproject, requirements = user_files.get("pyproject.toml"), user_files.get("requirements.txt")
    if pyproject is not None and has_project_deps(pyproject):
        put("pyproject.toml", add_pyproject_deps(pyproject, REQUIRED_PACKAGES), "dependency")
    elif requirements is not None:
        put("requirements.txt", add_requirements(requirements, REQUIRED_PACKAGES), "dependency")
    else:
        fs.notes.append(
            f"의존성 파일을 찾지 못했어요. 직접 추가해 주세요: {', '.join(REQUIRED_PACKAGES)}"
        )


def build_file_set(
    *,
    mode: str,
    target: dict,
    docs: list[DocBuild],
    bots: dict[str, str],
    removed_slugs: list[str],
    user_files: dict[str, str | None],
    bot_only: bool,
) -> FileSet:
    fs = FileSet()
    for path, text in bots.items():
        fs.add(path, text, "bot")
    if bot_only:
        return fs
    for path, data in fixed_files().items():
        fs.add(path, data, "template")
    base_url = get_settings().obot_public_url
    for d in docs:
        for path, text in render_document(
            _check_slug(d.slug), d.filename, d.slots, base_url
        ).items():
            fs.add(path, text, "generated")
        for path, data in d.index_files.items():
            fs.add(path, data, "generated")
    slugs = [*(d.slug for d in docs), *removed_slugs]
    fs.sync_dirs = [f"obot_rag/data/{_check_slug(s)}" for s in slugs]
    _edit_user_files(fs, mode, target, user_files)
    return fs
