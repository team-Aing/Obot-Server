"""Field analysis for the Claude fill input (spec §8.3). Ported from lkw-k/Obot `core/schema.py`."""

import re
from datetime import date, datetime
from typing import Any, Literal

from pydantic import BaseModel

FieldType = Literal["id", "number", "date", "category", "text"]

DATE_SAMPLE_SIZE = 100
DATE_MIN_RATIO = 0.9
CATEGORY_MIN_UNIQUE = 20
CATEGORY_UNIQUE_RATIO = 0.05
CATEGORY_MAX_AVG_LEN = 30
ID_TOKENS = frozenset({"id", "uuid", "guid"})


class FieldStat(BaseModel):
    name: str
    type: FieldType
    null_rate: float
    distinct: int


class DocSchema(BaseModel):
    records: int
    fields: list[FieldStat]


def analyze(records: list[dict[str, Any]]) -> DocSchema:
    columns = _columns(records)
    id_field = _pick_id_field(columns)
    return DocSchema(
        records=len(records),
        fields=[_stat(name, values, name == id_field) for name, values in columns.items()],
    )


def _stat(name: str, values: list[Any], is_id: bool) -> FieldStat:
    present = [v for v in values if v is not None]
    return FieldStat(
        name=name,
        type="id" if is_id else _classify(present, len(values)),
        null_rate=round(1 - len(present) / len(values), 3) if values else 0.0,
        distinct=len({str(v) for v in present}),
    )


def _columns(records: list[dict[str, Any]]) -> dict[str, list[Any]]:
    """Values per field, fields in first-seen order; missing values are None."""
    names: dict[str, None] = {}
    for record in records:
        for key in record:
            names.setdefault(key, None)
    return {name: [r.get(name) for r in records] for name in names}


def _pick_id_field(columns: dict[str, list[Any]]) -> str | None:
    """First id-named field that qualifies, else the first field if it qualifies."""
    for name, values in columns.items():
        if _has_id_token(name) and _is_id_column(values):
            return name
    first = next(iter(columns), None)
    return first if first is not None and _is_id_column(columns[first]) else None


def _classify(present: list[Any], record_count: int) -> FieldType:
    if not present:
        return "text"
    if all(isinstance(v, int | float) and not isinstance(v, bool) for v in present):
        return "number"
    if not all(isinstance(v, str) for v in present):
        return "text"
    if _is_date_column(present):
        return "date"
    if _is_category_column(present, record_count):
        return "category"
    return "text"


def _has_id_token(name: str) -> bool:
    """id / uuid / guid as a word: product_id, order.id, productId — not 'paid'."""
    spaced = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", name)
    return not ID_TOKENS.isdisjoint(re.split(r"[^a-z0-9]+", spaced.lower()))


def _is_id_column(values: list[Any]) -> bool:
    """Unique, non-null, every value an int or a non-empty string (compared as strings)."""
    if not values:
        return False
    for v in values:
        if isinstance(v, bool) or not isinstance(v, int | str):
            return False
        if isinstance(v, str) and not v.strip():
            return False
    return len({str(v) for v in values}) == len(values)


def _is_date_column(values: list[str]) -> bool:
    sample = values[:DATE_SAMPLE_SIZE]
    return sum(_is_iso_date(v) for v in sample) >= DATE_MIN_RATIO * len(sample)


def _is_iso_date(value: str) -> bool:
    text = value.strip()
    if not re.match(r"\d{4}-\d{2}-\d{2}", text):  # fromisoformat also takes "20260927"
        return False
    for parse in (date.fromisoformat, datetime.fromisoformat):
        try:
            parse(text)
            return True
        except ValueError:
            continue
    return False


def _is_category_column(values: list[str], record_count: int) -> bool:
    max_unique = max(CATEGORY_MIN_UNIQUE, CATEGORY_UNIQUE_RATIO * record_count)
    avg_len = sum(len(v) for v in values) / len(values)
    return len(set(values)) <= max_unique and avg_len <= CATEGORY_MAX_AVG_LEN
