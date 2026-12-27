from __future__ import annotations

from datetime import date, datetime
from typing import Optional

from sqlalchemy import JSON, Boolean, Date, DateTime, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base


class Investigation(Base):
    """A named (source_ids, root_ids) filter combination that the user can
    click on the dashboard to scope every panel to that subset, optionally
    narrowed to a review-date window."""

    __tablename__ = "investigations"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    label: Mapped[str] = mapped_column(String(200), nullable=False)
    description: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    source_ids: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    root_ids: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    # User-controlled card order on the dashboard. Lower = earlier. The
    # /api/investigations endpoint sorts by this primarily, falling back
    # to updated_at desc when display_order matches. New rows get the
    # next available value so they land at the end of the grid; the user
    # can then drag them anywhere.
    display_order: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # User-controlled visibility. Hidden cards are still in the DB and
    # exportable, but excluded from the dashboard's default grid until
    # the user flips "Show hidden" on. Drag-reorder and analysis still
    # work on hidden cards — this is purely a display flag.
    hidden: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # Optional review-date window (both days inclusive, either side open).
    # When set, every dashboard panel for this card only counts reviews
    # posted inside it — see app/services/periods.py. NULL/NULL is the
    # original "every review of these sources" card.
    date_from: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    date_to: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow
    )
