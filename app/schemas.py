"""Types shared by response models."""

from datetime import UTC, datetime
from typing import Annotated

from pydantic import PlainSerializer


def _iso_z(value: datetime) -> str:
    """§7.1: ISO 8601 UTC with a `Z` suffix. DB values are naive UTC (app.models.utcnow)."""
    if value.tzinfo is not None:
        value = value.astimezone(UTC).replace(tzinfo=None)
    return value.isoformat(timespec="seconds") + "Z"


UtcDatetime = Annotated[datetime, PlainSerializer(_iso_z, return_type=str)]
