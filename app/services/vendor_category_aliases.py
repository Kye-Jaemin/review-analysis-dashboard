"""Display-only aliases for a vendor's strength/weakness Top-5 cards.

See app.models.vendor_category_alias.VendorCategoryAlias for the "why":
the underlying AutoCategory name/description is shared by the strength
and weakness view of the same category, so this table lets each be
relabelled independently without mutating AutoCategory (which
re-analysis would overwrite anyway).
"""
from __future__ import annotations

from typing import Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import VendorCategoryAlias


def _norm(s: str) -> str:
    return (s or "").strip().lower()


async def get_alias_map(
    session: AsyncSession, vendor_keys: list[str]
) -> dict[tuple[str, str, str], VendorCategoryAlias]:
    """(vendor_key, category_name_lower, band) -> alias row, for every
    vendor in vendor_keys. One query regardless of how many vendors/
    categories list_vendors() is about to render."""
    if not vendor_keys:
        return {}
    rows = (
        await session.execute(
            select(VendorCategoryAlias).where(
                VendorCategoryAlias.vendor_key.in_(vendor_keys)
            )
        )
    ).scalars().all()
    return {(a.vendor_key, _norm(a.category_name), a.band): a for a in rows}


async def set_vendor_category_alias(
    session: AsyncSession,
    *,
    vendor_key: str,
    category_name: str,
    band: str,
    display_name: Optional[str],
    display_description: Optional[str],
) -> VendorCategoryAlias:
    if band not in ("positive", "negative"):
        raise ValueError("band must be 'positive' or 'negative'")
    cat_norm = _norm(category_name)
    if not cat_norm:
        raise ValueError("category_name is required")
    display_name = (display_name or "").strip() or None
    display_description = (display_description or "").strip() or None

    existing = (
        await session.execute(
            select(VendorCategoryAlias).where(
                VendorCategoryAlias.vendor_key == vendor_key,
                VendorCategoryAlias.category_name == cat_norm,
                VendorCategoryAlias.band == band,
            )
        )
    ).scalar_one_or_none()
    if existing:
        existing.display_name = display_name
        existing.display_description = display_description
        alias = existing
    else:
        alias = VendorCategoryAlias(
            vendor_key=vendor_key,
            category_name=cat_norm,
            band=band,
            display_name=display_name,
            display_description=display_description,
        )
        session.add(alias)
    await session.commit()
    await session.refresh(alias)
    return alias


async def delete_vendor_category_alias(
    session: AsyncSession, *, vendor_key: str, category_name: str, band: str
) -> bool:
    cat_norm = _norm(category_name)
    existing = (
        await session.execute(
            select(VendorCategoryAlias).where(
                VendorCategoryAlias.vendor_key == vendor_key,
                VendorCategoryAlias.category_name == cat_norm,
                VendorCategoryAlias.band == band,
            )
        )
    ).scalar_one_or_none()
    if not existing:
        return False
    await session.delete(existing)
    await session.commit()
    return True
