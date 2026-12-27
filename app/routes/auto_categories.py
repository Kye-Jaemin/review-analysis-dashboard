from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_session
from app.models import (
    Analysis,
    AutoCategory,
    Investigation,
    ReviewAutoCategoryLink,
    Review,
    Sentiment,
)
from app.services import periods
from app.services.translator import translate_auto_categories, translate_text

router = APIRouter()


class TranslateReviewRequest(BaseModel):
    text: str
    lang: str

SENTIMENT_ORDER = ["very_negative", "negative", "neutral", "positive", "very_positive"]


@router.get("/api/auto-categories")
async def list_auto_categories(
    investigation_id: int = Query(...),
    lang: Optional[str] = Query(None),
    session: AsyncSession = Depends(get_session),
):
    """Per-card list of auto categories with sentiment breakdown.

    `lang` is the UI language the caller wants names/descriptions in.
    Categories stored in another language are translated via Claude on
    first request and cached on the row's `translations` JSON column,
    so subsequent fetches for the same UI language are free."""
    inv = await session.get(Investigation, investigation_id)
    if not inv:
        raise HTTPException(404, "investigation not found")

    cats = (
        await session.execute(
            select(AutoCategory)
            .where(AutoCategory.investigation_id == investigation_id)
            .order_by(AutoCategory.display_order)
        )
    ).scalars().all()
    if not cats:
        return {"investigation_id": investigation_id, "categories": []}

    # Translate (or pull from cache) before building the response. If lang
    # is missing or matches each row's stored language, this is a no-op.
    translated_by_id: dict[int, dict] = {}
    if lang:
        translated_by_id = await translate_auto_categories(session, cats, lang)

    # A card saved with a review-date window only counts reviews inside it.
    period_conds = periods.conditions(periods.bounds_of(inv))

    # Sentiment × user_tier distribution per auto category, via the
    # junction so the same review can count for multiple cards.
    cat_ids = [c.id for c in cats]
    rows = (
        await session.execute(
            select(
                ReviewAutoCategoryLink.c.auto_category_id,
                Analysis.sentiment,
                Analysis.user_tier,
                func.count(Analysis.id),
            )
            .select_from(ReviewAutoCategoryLink)
            .join(Analysis, Analysis.review_id == ReviewAutoCategoryLink.c.review_id)
            .join(Review, Review.id == ReviewAutoCategoryLink.c.review_id)
            .where(ReviewAutoCategoryLink.c.auto_category_id.in_(cat_ids))
            .where(*period_conds)
            .group_by(
                ReviewAutoCategoryLink.c.auto_category_id,
                Analysis.sentiment,
                Analysis.user_tier,
            )
        )
    ).all()

    def _empty_tier_dict() -> dict:
        return {s: 0 for s in SENTIMENT_ORDER}

    dist_all: dict[int, dict[str, int]] = {c.id: _empty_tier_dict() for c in cats}
    dist_by_tier: dict[int, dict[str, dict[str, int]]] = {
        c.id: {"paid": _empty_tier_dict(), "free": _empty_tier_dict(), "unknown": _empty_tier_dict()}
        for c in cats
    }
    totals_all: dict[int, int] = {c.id: 0 for c in cats}
    totals_by_tier: dict[int, dict[str, int]] = {
        c.id: {"paid": 0, "free": 0, "unknown": 0} for c in cats
    }
    has_tier_data = False

    for cid, sent, tier, cnt in rows:
        s_key = sent.value if hasattr(sent, "value") else (sent if sent else None)
        if s_key and s_key in dist_all[cid]:
            dist_all[cid][s_key] += cnt
        totals_all[cid] += cnt

        tier_key = tier if tier in ("paid", "free", "unknown") else None
        if tier_key is not None:
            has_tier_data = True
            if s_key and s_key in dist_by_tier[cid][tier_key]:
                dist_by_tier[cid][tier_key][s_key] += cnt
            totals_by_tier[cid][tier_key] += cnt

    out = []
    for c in cats:
        t = translated_by_id.get(c.id)
        name = t["name"] if t else c.name
        description = t["description"] if t else c.description
        out.append({
            "id": c.id,
            "name": name,
            "description": description,
            "display_order": c.display_order,
            "review_count": totals_all[c.id],
            "sentiments": dist_all[c.id],
            "by_tier": {
                "paid": {"count": totals_by_tier[c.id]["paid"], "sentiments": dist_by_tier[c.id]["paid"]},
                "free": {"count": totals_by_tier[c.id]["free"], "sentiments": dist_by_tier[c.id]["free"]},
                "unknown": {"count": totals_by_tier[c.id]["unknown"], "sentiments": dist_by_tier[c.id]["unknown"]},
            },
        })

    # ---- Other bucket ----
    # "Other" should account for EVERY review in scope that didn't end up in
    # the Top 10. That includes:
    #   (a) analyses with auto_category_id IS NULL (LLM skipped, threshold
    #       cut it, out-of-range category_index, etc.) — these still carry
    #       sentiment and user_tier when classification succeeded.
    #   (b) reviews with no Analysis row at all (analysis never finished,
    #       failed during INSERT, source still collecting, etc.) — no
    #       sentiment / tier metadata available.
    # The header total must equal the actual review count in scope so the
    # math the user does (Top 10 + Other = Total) is honest.
    src_ids = inv.source_ids or []
    other_sentiments = _empty_tier_dict()
    other_by_tier = {
        "paid": {"count": 0, "sentiments": _empty_tier_dict()},
        "free": {"count": 0, "sentiments": _empty_tier_dict()},
        "unknown": {"count": 0, "sentiments": _empty_tier_dict()},
    }
    classified_other = 0  # (a) — has Analysis but auto_category_id is NULL

    if src_ids:
        # Reviews tagged in THIS card's Top 10 — anything else in scope is
        # "Other" (whether the LLM skipped it, confidence cut it, or it
        # hasn't been classified yet).
        tagged_subq = (
            select(ReviewAutoCategoryLink.c.review_id)
            .where(ReviewAutoCategoryLink.c.auto_category_id.in_(cat_ids))
            .subquery()
        )
        other_rows = (
            await session.execute(
                select(Analysis.sentiment, Analysis.user_tier, func.count(Analysis.id))
                .join(Review, Review.id == Analysis.review_id)
                .where(Review.source_id.in_(src_ids))
                .where(*period_conds)
                .where(~Analysis.review_id.in_(select(tagged_subq.c.review_id)))
                .group_by(Analysis.sentiment, Analysis.user_tier)
            )
        ).all()
        for sent, tier, cnt in other_rows:
            s_key = sent.value if hasattr(sent, "value") else (sent if sent else None)
            classified_other += cnt
            if s_key and s_key in other_sentiments:
                other_sentiments[s_key] += cnt
            tier_key = tier if tier in ("paid", "free", "unknown") else None
            if tier_key is not None:
                other_by_tier[tier_key]["count"] += cnt
                if s_key and s_key in other_by_tier[tier_key]["sentiments"]:
                    other_by_tier[tier_key]["sentiments"][s_key] += cnt

    # Total reviews collected in scope — the number the user sees on the
    # investigation card and expects everything to add up to.
    total_in_scope = 0
    if src_ids:
        total_in_scope = (
            await session.execute(
                select(func.count(Review.id))
                .where(Review.source_id.in_(src_ids))
                .where(*period_conds)
            )
        ).scalar() or 0

    top10_sum = sum(totals_all.values())
    other_total = max(0, total_in_scope - top10_sum)
    unanalyzed_count = max(0, other_total - classified_other)

    # Convenience totals — grand_total_all anchors on the raw review count.
    grand_total_all = total_in_scope
    grand_total_by_tier = {
        "paid": sum(totals_by_tier[c.id]["paid"] for c in cats) + other_by_tier["paid"]["count"],
        "free": sum(totals_by_tier[c.id]["free"] for c in cats) + other_by_tier["free"]["count"],
        "unknown": sum(totals_by_tier[c.id]["unknown"] for c in cats) + other_by_tier["unknown"]["count"],
    }

    return {
        "investigation_id": investigation_id,
        "categories": out,
        "other": {
            "count": other_total,
            "classified_count": classified_other,
            "unanalyzed_count": unanalyzed_count,
            "sentiments": other_sentiments,
            "by_tier": other_by_tier,
        },
        "totals": {
            "all": grand_total_all,
            "paid": grand_total_by_tier["paid"],
            "free": grand_total_by_tier["free"],
            "unknown": grand_total_by_tier["unknown"],
        },
        "has_tier_data": has_tier_data,
    }


@router.get("/api/auto-categories/other/reviews")
async def reviews_for_other(
    investigation_id: int = Query(...),
    sentiment: Optional[str] = Query(None),
    user_tier: Optional[str] = Query(None),
    limit: int = Query(50, ge=1, le=200),
    session: AsyncSession = Depends(get_session),
):
    """Reviews in the investigation's source scope that aren't in the Top 10:
    analyses that have no junction row for any of this card's categories,
    plus reviews without any Analysis row. The latter only show up when no
    sentiment / tier filter is applied."""
    inv = await session.get(Investigation, investigation_id)
    if not inv:
        raise HTTPException(404, "investigation not found")
    src_ids = inv.source_ids or []
    if not src_ids:
        return {"category": {"id": "other", "name": "Other", "description": None}, "reviews": []}
    period_conds = periods.conditions(periods.bounds_of(inv))

    # Reviews tagged on this card's Top 10 — anything in scope that isn't
    # in this set is "Other". Built per-call because the categories change
    # whenever auto analysis re-runs.
    this_card_cat_ids = (
        await session.execute(
            select(AutoCategory.id).where(AutoCategory.investigation_id == investigation_id)
        )
    ).scalars().all()
    tagged_review_ids_subq = (
        select(ReviewAutoCategoryLink.c.review_id)
        .where(ReviewAutoCategoryLink.c.auto_category_id.in_(this_card_cat_ids))
    )

    # First the classified-but-uncategorized reviews.
    stmt = (
        select(Review, Analysis)
        .join(Analysis, Analysis.review_id == Review.id)
        .where(Review.source_id.in_(src_ids))
        .where(*period_conds)
        .where(~Review.id.in_(tagged_review_ids_subq))
    )
    sentiment_filter = sentiment
    tier_filter = user_tier if user_tier in ("paid", "free", "unknown") else None
    if sentiment_filter:
        try:
            stmt = stmt.where(Analysis.sentiment == Sentiment(sentiment_filter))
        except ValueError:
            pass
    if tier_filter is not None:
        stmt = stmt.where(Analysis.user_tier == tier_filter)
    stmt = stmt.order_by(Review.collected_at.desc()).limit(limit)
    rows = (await session.execute(stmt)).all()
    out = []
    for r, a in rows:
        out.append({
            "id": r.id,
            "author": r.author,
            "posted_at": r.posted_at.isoformat() if r.posted_at else None,
            "rating": float(r.rating) if r.rating is not None else None,
            "text": (r.text or "")[:500],
            "sentiment": a.sentiment.value if a.sentiment else None,
            "sentiment_score": a.sentiment_score,
            "user_tier": a.user_tier,
            "summary": a.summary,
            "source_id": r.source_id,
        })

    # Reviews without any Analysis row at all — only meaningful when neither
    # sentiment nor tier filter is set, because those reviews have neither.
    if not sentiment_filter and tier_filter is None and len(out) < limit:
        remaining = limit - len(out)
        unanalyzed_stmt = (
            select(Review)
            .outerjoin(Analysis, Analysis.review_id == Review.id)
            .where(Review.source_id.in_(src_ids))
            .where(*period_conds)
            .where(Analysis.id.is_(None))
            .order_by(Review.collected_at.desc())
            .limit(remaining)
        )
        for r in (await session.execute(unanalyzed_stmt)).scalars().all():
            out.append({
                "id": r.id,
                "author": r.author,
                "posted_at": r.posted_at.isoformat() if r.posted_at else None,
                "rating": float(r.rating) if r.rating is not None else None,
                "text": (r.text or "")[:500],
                "sentiment": None,
                "sentiment_score": None,
                "user_tier": None,
                "summary": None,
                "source_id": r.source_id,
                "unanalyzed": True,
            })

    return {
        "category": {"id": "other", "name": "Other", "description": None},
        "reviews": out,
    }


@router.get("/api/auto-categories/{cat_id}/reviews")
async def reviews_for_auto_category(
    cat_id: int,
    sentiment: Optional[str] = Query(None),
    user_tier: Optional[str] = Query(None),
    limit: int = Query(50, ge=1, le=200),
    session: AsyncSession = Depends(get_session),
):
    """Return reviews tagged with this auto category, optionally filtered by
    sentiment band and/or beta paid/free user_tier."""
    cat = await session.get(AutoCategory, cat_id)
    if not cat:
        raise HTTPException(404, "auto category not found")

    # Pull reviews via the junction so a review shared with another card
    # still shows up here as long as it was tagged into THIS category.
    stmt = (
        select(Review, Analysis)
        .join(
            ReviewAutoCategoryLink,
            ReviewAutoCategoryLink.c.review_id == Review.id,
        )
        .join(Analysis, Analysis.review_id == Review.id)
        .where(ReviewAutoCategoryLink.c.auto_category_id == cat_id)
        .where(*periods.conditions(await periods.bounds_of_id(session, cat.investigation_id)))
    )
    if sentiment:
        try:
            stmt = stmt.where(Analysis.sentiment == Sentiment(sentiment))
        except ValueError:
            pass
    if user_tier in ("paid", "free", "unknown"):
        stmt = stmt.where(Analysis.user_tier == user_tier)
    stmt = stmt.order_by(Review.collected_at.desc()).limit(limit)

    rows = (await session.execute(stmt)).all()
    out = []
    for r, a in rows:
        out.append({
            "id": r.id,
            "author": r.author,
            "posted_at": r.posted_at.isoformat() if r.posted_at else None,
            "rating": float(r.rating) if r.rating is not None else None,
            "text": (r.text or "")[:500],
            "sentiment": a.sentiment.value if a.sentiment else None,
            "sentiment_score": a.sentiment_score,
            "user_tier": a.user_tier,
            "summary": a.summary,
            "source_id": r.source_id,
        })
    return {
        "category": {"id": cat.id, "name": cat.name, "description": cat.description},
        "reviews": out,
    }


@router.post("/api/auto-categories/neutralize-names")
async def neutralize_auto_category_names(
    dry_run: int = 0,
    model: Optional[str] = None,
    batch_size: int = 25,
    session: AsyncSession = Depends(get_session),
):
    """One-shot admin op: retro-fit existing auto-category names to be
    sentiment-neutral.

    Background: the Top-N extraction prompt was updated to forbid
    evaluative words (불만 / 거부감 / 부정확 / 저하 / 문제 / inaccuracy
    / complaint / etc.) in the NAME, because a topic bucket legitimately
    collects both polarities and a sentiment-loaded name becomes
    self-contradictory the moment a positive review lands in a
    'negative-sounding' bucket. New cards extracted after that prompt
    change are fine; this endpoint walks the existing rows and asks
    Claude to neutralize each name in place.

    Skips the two fixed simple-sentiment buckets (Simple praise /
    Simple complaint / 단순 긍정 / 단순 부정) — their identity IS the
    sentiment, so their names should stay as-is.

    Cached translations (`translations` JSON) are cleared on any change
    because they're keyed off the old name and would otherwise drift.
    The next /api/auto-categories?lang=… call lazily re-translates from
    the new neutral name.

    Query params:
      dry_run=1     don't write — just preview what would change
      model=…       Claude model override (defaults to settings.ANTHROPIC_MODEL)
      batch_size=N  items per LLM call (default 25, max 50)
    """
    from app.services.auto_analyzer import (
        SIMPLE_BUCKETS,
        neutralize_category_names,
    )
    from app.config import settings as _settings

    # Build the set of simple-bucket names across every language we ship.
    # Matched case-insensitively against AutoCategory.name to skip them.
    simple_names: set[str] = set()
    for lang_table in SIMPLE_BUCKETS.values():
        for entry in lang_table.values():
            simple_names.add(entry["name"].strip().lower())

    rows = (await session.execute(select(AutoCategory))).scalars().all()
    candidates: list[AutoCategory] = [
        r for r in rows
        if (r.name or "").strip().lower() not in simple_names
    ]

    chosen_model = (model or _settings.ANTHROPIC_MODEL).strip()
    bs = max(1, min(int(batch_size or 25), 50))

    rename_map: dict[int, str] = {}
    for i in range(0, len(candidates), bs):
        batch = candidates[i : i + bs]
        items = [
            {"id": r.id, "name": r.name, "language": r.language}
            for r in batch
        ]
        partial = await neutralize_category_names(items, chosen_model)
        rename_map.update(partial)

    changes: list[dict] = []
    for r in candidates:
        new_name = rename_map.get(r.id)
        if not new_name:
            continue
        if new_name.strip() == (r.name or "").strip():
            continue
        changes.append({
            "id": r.id,
            "investigation_id": r.investigation_id,
            "lang": r.language,
            "old": r.name,
            "new": new_name,
        })
        if not dry_run:
            r.name = new_name
            # Stale cache: translations were of the OLD name. Clear so the
            # next lang= read re-translates from the new neutral original.
            r.translations = {}

    if not dry_run and changes:
        await session.commit()

    return {
        "dry_run": bool(dry_run),
        "total_rows": len(rows),
        "skipped_simple_buckets": len(rows) - len(candidates),
        "candidates": len(candidates),
        "changed": len(changes),
        "samples": changes[:200],
    }


@router.post("/api/translate-review")
async def translate_review(body: TranslateReviewRequest):
    """Translate a single review text into the requested UI language.

    Stateless on purpose — reviews are user content and we don't persist
    translations row-by-row. The dashboard caches the result in the DOM
    once the user clicks 'translate'. Falls back to the original text on
    any error so the UI never breaks."""
    translated = await translate_text(body.text or "", body.lang or "en")
    return {"text": translated}
