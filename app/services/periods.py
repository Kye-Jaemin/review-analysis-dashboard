"""Review-date period of an investigation card.

A card can carry an optional [date_from, date_to] window (both inclusive,
either side open). Every query that reads reviews for a card narrows to
it through the helpers here, so the window means the same thing in every
panel: Review.posted_at falls on one of those days. A review with no
posted_at cannot be placed in time and is left out of a card that has a
window.
"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta
from typing import Optional

from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Investigation, Review

# (inclusive start, exclusive end) as naive datetimes, either may be None.
Bounds = tuple[Optional[datetime], Optional[datetime]]

NO_PERIOD: Bounds = (None, None)


def bounds_for(date_from: Optional[date], date_to: Optional[date]) -> Bounds:
    start = datetime.combine(date_from, time.min) if date_from else None
    end = datetime.combine(date_to + timedelta(days=1), time.min) if date_to else None
    return (start, end)


def bounds_of(inv: Optional[Investigation]) -> Bounds:
    if inv is None:
        return NO_PERIOD
    return bounds_for(inv.date_from, inv.date_to)


async def bounds_of_id(session: AsyncSession, investigation_id: Optional[int]) -> Bounds:
    if investigation_id is None:
        return NO_PERIOD
    return bounds_of(await session.get(Investigation, investigation_id))


def has_period(bounds: Bounds) -> bool:
    return bounds[0] is not None or bounds[1] is not None


def conditions(bounds: Bounds) -> list:
    """WHERE clauses on Review.posted_at; empty when the card has no window."""
    start, end = bounds
    out = []
    if start is not None:
        out.append(Review.posted_at >= start)
    if end is not None:
        out.append(Review.posted_at < end)
    return out


def apply(stmt, bounds: Bounds):
    """Narrow a statement that already selects from / joins Review."""
    for cond in conditions(bounds):
        stmt = stmt.where(cond)
    return stmt


def key(bounds: Bounds) -> str:
    """Stable text form, for cache keys."""
    return "|".join(b.date().isoformat() if b else "" for b in bounds)
