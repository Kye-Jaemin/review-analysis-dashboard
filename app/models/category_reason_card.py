from __future__ import annotations

from datetime import datetime
from typing import Any, Optional

from sqlalchemy import JSON, DateTime, ForeignKey, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base


class CategoryReasonCard(Base):
    """A saved "why do people like / dislike this?" analysis for one
    manual category on one investigation card.

    The live extraction (app.services.category_reviews) only lives in a
    30-minute in-memory cache, so without this every revisit — and every
    redeploy — costs another LLM call. One row per
    (investigation, category, band): saving again replaces it, so the
    dashboard always has exactly one current answer to show.

    investigation_id is NULL for an analysis run with no card selected
    (the legacy Analysis.category_id scope).
    """

    __tablename__ = "category_reason_cards"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    investigation_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("investigations.id", ondelete="CASCADE"), nullable=True, index=True
    )
    category_id: Mapped[int] = mapped_column(
        ForeignKey("categories.id", ondelete="CASCADE"), nullable=False, index=True
    )
    # Path at save time, so the card still reads sensibly in listings
    # after the category is renamed.
    category_name: Mapped[str] = mapped_column(String(800), nullable=False, default="")
    band: Mapped[str] = mapped_column(String(20), nullable=False)
    model_used: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    sample_size: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # {"reasons": [...], "simple_responses": {...}} — same wrapping
    # VendorReasonCard uses.
    reasons: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow
    )
