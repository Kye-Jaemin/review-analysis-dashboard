"""Manual-category drill-down: the reviews behind a category, and the
LLM "why do people like / dislike this" extraction over them.

Covers: per-card scoping via the review_manual_categories junction (two
cards over the same reviews must not see each other's classification),
the legacy Analysis.category_id fallback when no card is given,
sentiment filtering + paging, and the reasons endpoint (LLM mocked)
only being fed reviews from the requested sentiment side.
"""
from datetime import datetime

import pytest


async def _seed(session):
    """One source, two cards, one category. Card A has 3 reviews in the
    category (2 negative, 1 positive); card B has 1 (positive)."""
    from app.models import (
        Analysis,
        Category,
        Investigation,
        Review,
        ReviewManualCategoryLink,
        Sentiment,
        Source,
        SourceType,
    )

    src = Source(type=SourceType.reddit, label="r/x", config={})
    cat = Category(name="동기화", description="데이터가 제때 넘어오는지", path="사용성 > 동기화")
    other = Category(name="홈 화면", description="", path="사용성 > 홈 화면")
    session.add_all([src, cat, other])
    await session.flush()
    inv_a = Investigation(label="Card A", source_ids=[src.id], root_ids=[])
    inv_b = Investigation(label="Card B", source_ids=[src.id], root_ids=[])
    session.add_all([inv_a, inv_b])
    await session.flush()

    plan = [
        # (external_id, sentiment, score, card)
        ("n1", Sentiment.negative, 2, inv_a),
        ("n2", Sentiment.very_negative, 1, inv_a),
        ("p1", Sentiment.positive, 4, inv_a),
        ("p2", Sentiment.positive, 4, inv_b),
    ]
    ids = {}
    for i, (ext, sent, score, inv) in enumerate(plan):
        r = Review(
            source_id=src.id, external_id=ext, text=f"text {ext}",
            # Deliberately old: every test shares one DB, and /reviews pages
            # newest-first, so recent rows here would push other tests'
            # reviews off its first page.
            posted_at=datetime(2001, 1, 1 + i), url=f"https://reddit.com/{ext}",
        )
        session.add(r)
        await session.flush()
        session.add(Analysis(
            review_id=r.id, category_id=cat.id, sentiment=sent, sentiment_score=score,
            summary=f"summary {ext}", status="succeeded",
        ))
        await session.execute(ReviewManualCategoryLink.insert().values(
            review_id=r.id, investigation_id=inv.id, category_id=cat.id,
        ))
        ids[ext] = r.id
    await session.commit()
    return {"cat": cat.id, "other": other.id, "a": inv_a.id, "b": inv_b.id, "ids": ids}


@pytest.mark.asyncio
async def test_reviews_are_scoped_to_the_card(app_client):
    from app.db import AsyncSessionLocal

    async with AsyncSessionLocal() as s:
        k = await _seed(s)

    r = await app_client.get(f"/api/categories/{k['cat']}/reviews", params={"investigation_id": k["a"]})
    assert r.status_code == 200
    data = r.json()
    assert data["total"] == 3
    assert data["category"]["name"] == "사용성 > 동기화"
    # Newest first, with what the modal needs to explain each review.
    assert [x["summary"] for x in data["reviews"]] == ["summary p1", "summary n2", "summary n1"]
    assert data["reviews"][0]["url"] == "https://reddit.com/p1"

    r = await app_client.get(f"/api/categories/{k['cat']}/reviews", params={"investigation_id": k["b"]})
    assert [x["summary"] for x in r.json()["reviews"]] == ["summary p2"]

    # A category nothing was classified into is empty, not an error.
    r = await app_client.get(f"/api/categories/{k['other']}/reviews", params={"investigation_id": k["a"]})
    assert r.json()["total"] == 0


@pytest.mark.asyncio
async def test_reviews_without_card_fall_back_to_analysis_category(app_client):
    from app.db import AsyncSessionLocal

    async with AsyncSessionLocal() as s:
        k = await _seed(s)

    r = await app_client.get(f"/api/categories/{k['cat']}/reviews")
    assert r.json()["total"] == 4


@pytest.mark.asyncio
async def test_reviews_sentiment_filter_and_paging(app_client):
    from app.db import AsyncSessionLocal

    async with AsyncSessionLocal() as s:
        k = await _seed(s)

    base = f"/api/categories/{k['cat']}/reviews"
    r = await app_client.get(base, params={"investigation_id": k["a"], "sentiment": "negative"})
    assert [x["summary"] for x in r.json()["reviews"]] == ["summary n1"]

    r = await app_client.get(
        base, params=[("investigation_id", k["a"]), ("sentiment", "negative"), ("sentiment", "very_negative")]
    )
    assert r.json()["total"] == 2

    r = await app_client.get(base, params={"investigation_id": k["a"], "limit": 2, "offset": 2})
    data = r.json()
    assert data["total"] == 3
    assert [x["summary"] for x in data["reviews"]] == ["summary n1"]


@pytest.mark.asyncio
async def test_unknown_category_404s(app_client):
    r = await app_client.get("/api/categories/999999/reviews")
    assert r.status_code == 404
    r = await app_client.post("/api/categories/999999/reasons", json={"band": "negative"})
    assert r.status_code == 404


@pytest.mark.asyncio
async def test_reasons_feed_only_the_requested_side_of_the_card(app_client, monkeypatch):
    from app.db import AsyncSessionLocal
    from app.services import vendor_reasons

    async with AsyncSessionLocal() as s:
        k = await _seed(s)

    seen = {}

    async def _fake_llm(sample, vendor_display, category_name, category_description, band, summary_lang, model):
        seen.update(sample=sample, subject=vendor_display, category=category_name, band=band)
        return {
            "reasons": [{"reason": "동기화 지연", "count": len(sample), "examples": ["늦게 넘어옴"],
                         "review_ids": [x["id"] for x in sample]}],
            "simple_responses": {"count": 0, "examples": [], "review_ids": []},
        }

    monkeypatch.setattr(vendor_reasons, "_call_claude", _fake_llm)

    r = await app_client.post(
        f"/api/categories/{k['cat']}/reasons", json={"band": "negative", "investigation_id": k["a"]}
    )
    assert r.status_code == 200
    data = r.json()
    # Only card A's two negative reviews — not its positive one, not card B's.
    assert sorted(x["id"] for x in seen["sample"]) == sorted([k["ids"]["n1"], k["ids"]["n2"]])
    assert seen["subject"] == "Card A"
    assert seen["band"] == "negative"
    assert data["sample_size"] == 2
    assert data["reasons"][0]["reason"] == "동기화 지연"
    assert data["reasons"][0]["count"] == 2
    assert data["cached"] is False

    # Same request again is served from cache (no second LLM call).
    seen.clear()
    r = await app_client.post(
        f"/api/categories/{k['cat']}/reasons", json={"band": "negative", "investigation_id": k["a"]}
    )
    assert r.json()["cached"] is True
    assert seen == {}


@pytest.mark.asyncio
async def test_reasons_with_no_reviews_on_that_side_skips_the_llm(app_client, monkeypatch):
    from app.db import AsyncSessionLocal
    from app.services import vendor_reasons

    async with AsyncSessionLocal() as s:
        k = await _seed(s)

    async def _boom(*a, **kw):
        raise AssertionError("LLM must not be called for an empty sample")

    monkeypatch.setattr(vendor_reasons, "_call_claude", _boom)
    r = await app_client.post(
        f"/api/categories/{k['cat']}/reasons", json={"band": "negative", "investigation_id": k["b"]}
    )
    assert r.status_code == 200
    assert r.json()["sample_size"] == 0
    assert r.json()["reasons"] == []


@pytest.mark.asyncio
async def test_reasons_rejects_bad_band(app_client):
    r = await app_client.post("/api/categories/1/reasons", json={"band": "sideways"})
    assert r.status_code == 422


# ---------------------------------------------------------------------------
# Saved reason cards
# ---------------------------------------------------------------------------

_RESULT = {
    "band": "negative",
    "sample_size": 2,
    "model": "claude-haiku-4-5-20251001",
    "reasons": [{"reason": "동기화 지연", "count": 2, "examples": ["늦음"], "review_ids": [1, 2]}],
    "simple_responses": {"count": 0, "examples": [], "review_ids": []},
}


@pytest.mark.asyncio
async def test_reason_card_save_load_and_delete(app_client):
    from app.db import AsyncSessionLocal

    async with AsyncSessionLocal() as s:
        k = await _seed(s)

    body = {"category_id": k["cat"], "investigation_id": k["a"], "band": "negative", "result": _RESULT}
    r = await app_client.post("/api/category-reason-cards", json=body)
    assert r.status_code == 200
    saved = r.json()
    card_id = saved["saved_card_id"]
    assert card_id and saved["saved_at"]
    assert saved["reasons"] == _RESULT["reasons"]
    assert saved["category_name"] == "사용성 > 동기화"

    # Listed for its own card + category only — card B must not see it.
    r = await app_client.get("/api/category-reason-cards", params={"investigation_id": k["a"]})
    assert [(c["category_id"], c["band"]) for c in r.json()["cards"]] == [(k["cat"], "negative")]
    r = await app_client.get(
        "/api/category-reason-cards", params={"investigation_id": k["a"], "category_id": k["other"]}
    )
    assert r.json()["cards"] == []
    r = await app_client.get("/api/category-reason-cards", params={"investigation_id": k["b"]})
    assert r.json()["cards"] == []

    # Reopening returns the same shape the live extraction does.
    r = await app_client.get(f"/api/category-reason-cards/{card_id}")
    assert r.status_code == 200
    assert r.json()["sample_size"] == 2 and r.json()["band"] == "negative"

    r = await app_client.delete(f"/api/category-reason-cards/{card_id}")
    assert r.status_code == 200
    assert (await app_client.get(f"/api/category-reason-cards/{card_id}")).status_code == 404
    assert (await app_client.delete(f"/api/category-reason-cards/{card_id}")).status_code == 404


@pytest.mark.asyncio
async def test_saving_again_replaces_the_card_for_that_side(app_client):
    from app.db import AsyncSessionLocal

    async with AsyncSessionLocal() as s:
        k = await _seed(s)

    body = {"category_id": k["cat"], "investigation_id": k["a"], "band": "negative", "result": _RESULT}
    first = (await app_client.post("/api/category-reason-cards", json=body)).json()

    newer = {**_RESULT, "sample_size": 9, "reasons": [{"reason": "연동 끊김", "count": 9, "review_ids": []}]}
    second = (await app_client.post("/api/category-reason-cards", json={**body, "result": newer})).json()
    assert second["saved_card_id"] == first["saved_card_id"]
    assert second["sample_size"] == 9
    assert second["reasons"][0]["reason"] == "연동 끊김"

    # The other side is its own card.
    pos = (await app_client.post(
        "/api/category-reason-cards", json={**body, "band": "positive", "result": {**_RESULT, "band": "positive"}}
    )).json()
    assert pos["saved_card_id"] != first["saved_card_id"]
    r = await app_client.get(
        "/api/category-reason-cards", params={"investigation_id": k["a"], "category_id": k["cat"]}
    )
    assert sorted(c["band"] for c in r.json()["cards"]) == ["negative", "positive"]


@pytest.mark.asyncio
async def test_reason_card_save_validation(app_client):
    from app.db import AsyncSessionLocal

    async with AsyncSessionLocal() as s:
        k = await _seed(s)

    ok = {"category_id": k["cat"], "investigation_id": k["a"], "band": "negative", "result": _RESULT}
    r = await app_client.post("/api/category-reason-cards", json={**ok, "category_id": 999999})
    assert r.status_code == 404
    r = await app_client.post("/api/category-reason-cards", json={**ok, "investigation_id": 999999})
    assert r.status_code == 404
    r = await app_client.post("/api/category-reason-cards", json={**ok, "band": "sideways"})
    assert r.status_code == 422
    r = await app_client.post("/api/category-reason-cards", json={**ok, "result": {"reasons": "nope"}})
    assert r.status_code == 422
