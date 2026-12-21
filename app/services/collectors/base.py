from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, AsyncIterator, Optional

from app.models.source import Source


def json_safe(value: Any) -> Any:
    """Recursively convert non-JSON-serializable values (datetime/date/set/bytes)
    so they can be stored in a JSON column via asyncpg."""
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, bytes):
        try:
            return value.decode("utf-8", errors="replace")
        except Exception:
            return None
    if isinstance(value, (set, frozenset, tuple)):
        return [json_safe(v) for v in value]
    if isinstance(value, list):
        return [json_safe(v) for v in value]
    if isinstance(value, dict):
        return {str(k): json_safe(v) for k, v in value.items()}
    # Fallback: stringify unknown types (e.g. custom scraper objects)
    return str(value)


@dataclass
class CollectedItem:
    external_id: str
    text: str
    author: Optional[str] = None
    posted_at: Optional[datetime] = None
    rating: Optional[float] = None
    url: Optional[str] = None
    raw: dict = field(default_factory=dict)


def in_date_range(
    posted_at: Optional[datetime], from_date: Optional[date], to_date: Optional[date]
) -> bool:
    """True if posted_at falls within [from_date, to_date] (either bound
    may be None/open-ended). An item with no posted_at can't be judged,
    so it's treated as in-range — dropping it would silently discard
    every review from a source that can't report dates (e.g. some
    scraped pages) the moment ANY date filter is set."""
    if posted_at is None or (from_date is None and to_date is None):
        return True
    d = posted_at.date() if isinstance(posted_at, datetime) else posted_at
    if from_date is not None and d < from_date:
        return False
    if to_date is not None and d > to_date:
        return False
    return True


class CollectorBase:
    def __init__(self, source: Source):
        self.source = source
        self.config = source.config or {}

    async def collect(
        self, from_date: Optional[date] = None, to_date: Optional[date] = None
    ) -> AsyncIterator[CollectedItem]:
        """Yield every collected item, optionally scoped to a posted_at
        date range. Subclasses that can fetch chronologically (newest
        first) should early-stop once they've paged past `from_date`
        rather than relying only on post-hoc filtering, since the normal
        max_count cap otherwise stops at the newest items and never
        reaches an older range at all.

        Implementations that can't reliably determine an item's date
        (e.g. a scraped page with no parseable date) should just ignore
        the range and yield everything — callers treat a missing
        posted_at as "can't be filtered" rather than "out of range"."""
        raise NotImplementedError
        yield  # pragma: no cover

    @classmethod
    async def search(cls, query: str, **kwargs) -> list[dict]:
        """Return candidate list for the 'name search' flow. Each candidate dict must include:
        - id (str, internal display id)
        - title (str)
        - subtitle (str, e.g. developer or subscribers)
        - icon_url (str | None)
        - config (dict, partial Source.config to merge on save)
        """
        return []
