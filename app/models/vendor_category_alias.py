from __future__ import annotations

from datetime import datetime
from typing import Optional

from sqlalchemy import DateTime, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base


class VendorCategoryAlias(Base):
    """Display-only override for a vendor's strength/weakness Top-5 entry.

    The underlying AutoCategory `name`/`description` (see
    app.services.vendors.list_vendors) is shared by both the strength and
    weakness view of the same category — editing it in place would change
    both cards at once, and re-running analysis overwrites it anyway.

    An alias is keyed by (vendor_key, category_name, band) so the strength
    and weakness cards for the same category can be relabelled
    independently without touching AutoCategory at all. band-scoping also
    matches how list_vendors() builds strengths/weaknesses: the same
    category can rank into both lists as two logically separate display
    rows.
    """

    __tablename__ = "vendor_category_aliases"
    __table_args__ = (
        UniqueConstraint(
            "vendor_key", "category_name", "band", name="uq_vendor_category_alias"
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    vendor_key: Mapped[str] = mapped_column(String(200), nullable=False, index=True)
    # Lowercased, stripped — same dedupe key list_vendors() uses for cat_buckets.
    category_name: Mapped[str] = mapped_column(String(200), nullable=False)
    band: Mapped[str] = mapped_column(String(20), nullable=False)
    display_name: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)
    display_description: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow
    )
