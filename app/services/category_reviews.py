"""Reviews behind a manual category, and the "why" behind their sentiment.

The dashboard's manual-category panel only showed counts per leaf. This
module backs the drill-down: list the reviews classified into one
category, and ask the LLM what specifically people like or dislike
there (same extraction the /vendors page runs for auto categories, via
vendor_reasons.reasons_from_sample).

Scoping mirrors app.services.stats.summary(): with an investigation_id
the per-card review_manual_categories junction is the source of truth;
without one it falls back to Analysis.category_id.
"""
from __future__ import annotations

import time
from typing import Optional

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Analysis, Category, Investigation, Review, ReviewManualCategoryLink, Sentiment
from app.services import vendor_reasons

POS_BAND = ("positive", "very_positive")
NEG_BAND = ("negative", "very_negative")


def _scoped(stmt, category_id: int, investigation_id: Optional[int]):
    """Restrict a Review⨝Analysis statement to one category's reviews."""
    if investigation_id is not None:
        link = ReviewManualCategoryLink
        return stmt.join(link, link.c.review_id == Review.id).where(
            link.c.category_id == category_id,
            link.c.investigation_id == investigation_id,
        )
    return stmt.where(Analysis.category_id == category_id)


def _sentiments(values: Optional[list[str]]) -> list[Sentiment]:
    out = []
    for v in values or []:
        try:
            out.append(Sentiment(v))
        except ValueError:
            continue
    return out


async def list_category_reviews(
    session: AsyncSession,
    *,
    category_id: int,
    investigation_id: Optional[int] = None,
    sentiments: Optional[list[str]] = None,
    limit: int = 50,
    offset: int = 0,
) -> Optional[dict]:
    """Reviews classified into this category, newest first.

    Returns None when the category doesn't exist. `total` is the count
    under the same filters, so the caller can page."""
    cat = await session.get(Category, category_id)
    if cat is None:
        return None

    wanted = _sentiments(sentiments)

    def _filtered(stmt):
        stmt = _scoped(stmt.join(Analysis, Analysis.review_id == Review.id), category_id, investigation_id)
        stmt = stmt.where(Analysis.sentiment.is_not(None))
        if wanted:
            stmt = stmt.where(Analysis.sentiment.in_(wanted))
        return stmt

    total = (await session.execute(_filtered(select(func.count(Review.id))))).scalar() or 0
    rows = (
        await session.execute(
            _filtered(select(Review, Analysis))
            .order_by(Review.posted_at.desc().nullslast(), Review.id.desc())
            .offset(offset)
            .limit(limit)
        )
    ).all()
    return {
        "category": {"id": cat.id, "name": cat.path or cat.name, "description": cat.description},
        "total": int(total),
        "offset": offset,
        "reviews": [
            {
                "id": r.id,
                "author": r.author,
                "posted_at": r.posted_at.isoformat() if r.posted_at else None,
                "rating": float(r.rating) if r.rating is not None else None,
                "text": (r.text or "")[:1500],
                "truncated": len(r.text or "") > 1500,
                "url": r.url,
                "sentiment": a.sentiment.value if a.sentiment else None,
                "summary": a.summary,
                "confidence": a.confidence,
            }
            for r, a in rows
        ],
    }


async def _fetch_sample(
    session: AsyncSession, category_id: int, investigation_id: Optional[int], band: str
) -> list[dict]:
    """Strongest-first sample for one sentiment band, in the shape
    vendor_reasons.reasons_from_sample() expects."""
    positive = band == "positive"
    order_col = (
        Analysis.sentiment_score.desc().nullslast()
        if positive
        else Analysis.sentiment_score.asc().nullsfirst()
    )
    stmt = _scoped(
        select(Review.id, Review.text, Review.rating, Analysis.sentiment, Analysis.summary).join(
            Analysis, Analysis.review_id == Review.id
        ),
        category_id,
        investigation_id,
    ).where(Analysis.sentiment.in_(_sentiments(list(POS_BAND if positive else NEG_BAND))))
    rows = (
        await session.execute(
            stmt.order_by(order_col, Review.id.desc()).limit(vendor_reasons.SAMPLE_LIMIT)
        )
    ).all()
    out = []
    for rid, text, rating, sent, summary in rows:
        snippet = (summary or text or "").strip().replace("\n", " ")
        out.append({
            "id": int(rid),
            "snippet": snippet[: vendor_reasons.SNIPPET_CHARS],
            "rating": int(rating) if rating is not None else None,
            "sentiment": sent.value if hasattr(sent, "value") else str(sent),
        })
    return out


async def extract_category_reasons(
    session: AsyncSession,
    *,
    category_id: int,
    investigation_id: Optional[int] = None,
    band: str,
    summary_lang: str = "en",
    model: Optional[str] = None,
    force: bool = False,
) -> Optional[dict]:
    """What people like (band="positive") or dislike ("negative") in this
    category. LLM call, cached in memory for 30 minutes per
    (card, category, band, language). Returns None for an unknown category."""
    band = (band or "").lower()
    if band not in ("positive", "negative"):
        raise ValueError("band must be 'positive' or 'negative'")
    cat = await session.get(Category, category_id)
    if cat is None:
        return None

    ckey = f"manual|{investigation_id}|{category_id}|{band}|{summary_lang}"
    if not force:
        hit = vendor_reasons._get_cached(ckey)
        if hit:
            return {**hit, "cached": True}

    subject = "the product"
    if investigation_id is not None:
        inv = await session.get(Investigation, investigation_id)
        if inv and inv.label:
            subject = inv.label

    base = {
        "category_id": cat.id,
        "category_name": cat.path or cat.name,
        "category_description": cat.description,
        "investigation_id": investigation_id,
        "band": band,
        "cached": False,
    }
    sample = await _fetch_sample(session, category_id, investigation_id, band)
    if not sample:
        return {
            **base,
            "sample_size": 0,
            "reasons": [],
            "simple_responses": {"count": 0, "examples": []},
            "model": None,
            "generated_at": None,
        }

    out = await vendor_reasons.reasons_from_sample(
        sample,
        subject=subject,
        category_name=cat.path or cat.name,
        category_description=cat.description,
        band=band,
        summary_lang=summary_lang,
        model=model,
    )
    result = {
        **base,
        "sample_size": len(sample),
        "reasons": out["reasons"],
        "simple_responses": out["simple_responses"],
        "model": out["model"],
        "generated_at": time.time(),
    }
    vendor_reasons._set_cached(ckey, result)
    return result
