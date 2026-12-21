"""JSON / JSONL / CSV → flat records (spec §8.4 step 1). Ported from lkw-k/Obot `core/loader.py`."""

import csv
import io
import json
import math
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

FORMATS = ("json", "jsonl", "csv")
ENCODINGS = ("utf-8-sig", "cp949")  # cp949: Excel's default CSV encoding in Korea

# Plain decimal literals only: float() alone also accepts "1_000", "nan", "inf".
_INT_RE = re.compile(r"[+-]?\d+")
_FLOAT_RE = re.compile(r"[+-]?(\d+\.\d*|\.\d+|\d+)([eE][+-]?\d+)?")
_LEADING_ZERO_RE = re.compile(r"[+-]?0\d")

Progress = Callable[[int], None] | None


class ParseError(Exception):
    """The file cannot produce records; `message` is shown to the user (Korean)."""

    def __init__(self, message: str, code: str = "INVALID_FILE"):
        super().__init__(message)
        self.code = code
        self.message = message


def detect_format(filename: str) -> str | None:
    fmt = Path(filename).suffix.lower().lstrip(".")
    return fmt if fmt in FORMATS else None


def flatten(obj: dict[str, Any], prefix: str = "") -> dict[str, Any]:
    """Nested objects → dot keys; lists → JSON strings."""
    out: dict[str, Any] = {}
    for key, value in obj.items():
        name = f"{prefix}{key}"
        if isinstance(value, dict):
            out.update(flatten(value, f"{name}."))
        elif isinstance(value, list):
            out[name] = json.dumps(value, ensure_ascii=False)
        else:
            out[name] = value
    return out


def parse_file(path: Path, fmt: str, on_progress: Progress = None) -> list[dict[str, Any]]:
    text = _decode(Path(path).read_bytes())
    readers = {"json": _read_json, "jsonl": _read_jsonl, "csv": _read_csv}
    records = readers[fmt](text, on_progress or (lambda _: None))
    if not records:
        raise ParseError("레코드가 없어요")
    if on_progress:
        on_progress(100)
    return records


def _decode(data: bytes) -> str:
    for encoding in ENCODINGS:
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise ParseError("UTF-8 또는 CP949로 읽을 수 없는 파일이에요")


def _read_json(text: str, _progress: Callable[[int], None]) -> list[dict[str, Any]]:
    try:
        data = json.loads(text)
    except json.JSONDecodeError as e:
        raise ParseError(f"JSON 형식이 올바르지 않아요 ({e.lineno}번째 줄)") from None
    if isinstance(data, dict):
        arrays = [v for v in data.values() if isinstance(v, list)]
        if len(arrays) != 1:
            raise ParseError("객체 안에 배열이 정확히 하나 있어야 해요")
        data = arrays[0]
    if not isinstance(data, list):
        raise ParseError("최상위는 객체 배열이어야 해요")
    for i, item in enumerate(data, 1):
        if not isinstance(item, dict):
            raise ParseError(f"{i}번째 항목이 객체가 아니에요")
    return [flatten(item) for item in data]


def _read_jsonl(text: str, progress: Callable[[int], None]) -> list[dict[str, Any]]:
    # Split only on Unix/Windows newlines; U+2028/U+2029 are valid inside JSON strings.
    lines = re.split(r"\r?\n", text)
    records = []
    for lineno, line in enumerate(lines, 1):
        if not line.strip():
            continue
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            raise ParseError(f"{lineno}번째 줄이 올바른 JSON이 아니에요") from None
        if not isinstance(item, dict):
            raise ParseError(f"{lineno}번째 줄이 객체가 아니에요")
        records.append(flatten(item))
        progress(lineno * 99 // len(lines))
    return records


def _read_csv(text: str, _progress: Callable[[int], None]) -> list[dict[str, Any]]:
    reader = csv.DictReader(io.StringIO(text, newline=""))
    header = reader.fieldnames
    if not header or not any(h.strip() for h in header):
        raise ParseError("CSV 첫 줄에 헤더가 필요해요")
    rows = []
    try:
        for row in reader:
            if None in row:  # more cells than header columns
                raise ParseError(f"{reader.line_num}번째 줄의 칸 수가 헤더보다 많아요")
            rows.append(row)
    except csv.Error:
        raise ParseError(f"{reader.line_num}번째 줄을 CSV로 읽을 수 없어요") from None
    numeric = {name for name in header if _is_numeric_column([r[name] for r in rows])}
    return [{k: _convert_cell(v, k in numeric) for k, v in row.items()} for row in rows]


def _is_numeric_column(values: list[str | None]) -> bool:
    """Every non-empty cell a plain number, none with a leading zero ("007", zip "01234")."""
    cells = [v.strip() for v in values if v]
    return bool(cells) and all(
        (_INT_RE.fullmatch(c) or _FLOAT_RE.fullmatch(c))
        and not _LEADING_ZERO_RE.match(c)
        and math.isfinite(float(c))
        for c in cells
    )


def _convert_cell(value: str | None, numeric: bool) -> Any:
    if value is None or value == "":
        return None
    if not numeric:
        return value
    text = value.strip()
    return int(text) if _INT_RE.fullmatch(text) else float(text)
