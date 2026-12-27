"""Reason analysis on /vendors has to find the clicked category in the same
dashboard-category scope the page was drawn in.

A vendor can have sources in several dashboard categories, each analysed
into its own auto categories. Narrowed to one of them the page ranks only
that scope's categories, while the vendor as a whole has a different Top-5 —
looking the clicked row up there answered "vendor or category not found".
"""
from __future__ import annotations

import uuid
from datetime import datetime

import pytest


async def _seed(s):
    """One vendor, two sources, each in its own card and dashboard category.

    Scope A's only category, "Alpha", is mild (2 positive of 12). Scope B has
    six categories that are half positive / half negative, so across the whole
    vendor Alpha ranks 7th on both sides — outside both Top-5s."""
    from app.models import (
        Analysis,
        AutoCategory,
        Investigation,
        Review,
        ReviewAutoCategoryLink,
        Sentiment,
        Source,
        SourceType,
        VendorCategory,
    )

    stem = f"scope{uuid.uuid4().hex[:8]}"
    src_a = Source(type=SourceType.reddit, label=f"r/{stem}", config={})
    src_b = Source(type=SourceType.google_play, label=f"{stem}: App", config={})
    s.add_all([src_a, src_b])
    await s.flush()
    inv_a = Investigation(label=f"{stem} A", source_ids=[src_a.id], root_ids=[])
    inv_b = Investigation(label=f"{stem} B", source_ids=[src_b.id], root_ids=[])
    s.add_all([inv_a, inv_b])
    await s.flush()
    vc_a = VendorCategory(label=f"{stem} cat A", investigation_ids=[inv_a.id])
    s.add(vc_a)

    n = 0

    async def tag(src, cat, sentiment):
        nonlocal n
        n += 1
        r = Review(source_id=src.id, external_id=f"{stem}-{n}", text=f"review {n}",
                   posted_at=datetime(1992, 1, 1))
        s.add(r)
        await s.flush()
        s.add(Analysis(review_id=r.id, sentiment=sentiment, sentiment_score=3,
                       summary=f"summary {n}", status="succeeded"))
        await s.execute(ReviewAutoCategoryLink.insert().values(
            review_id=r.id, auto_category_id=cat.id, sentiment=sentiment.value,
        ))
        return r.id

    alpha = AutoCategory(investigation_id=inv_a.id, name="Alpha", description="alpha things",
                         display_order=0, language="en")
    s.add(alpha)
    await s.flush()
    alpha_pos = [await tag(src_a, alpha, Sentiment.positive) for _ in range(2)]
    for _ in range(10):
        await tag(src_a, alpha, Sentiment.neutral)

    for i in range(6):
        c = AutoCategory(investigation_id=inv_b.id, name=f"Loud {i}", display_order=i, language="en")
        s.add(c)
        await s.flush()
        for _ in range(6):
            await tag(src_b, c, Sentiment.positive)
            await tag(src_b, c, Sentiment.negative)
    await s.commit()
    return {"key": stem, "vc": vc_a.id, "src_a": src_a.id, "alpha_pos": sorted(alpha_pos)}


def _fake_llm(seen):
    async def fake(sample, vendor_display, category_name, category_description, band, summary_lang, model):
        seen.update(sample=sample, category=category_name)
        return {
            "reasons": [{"reason": "r", "count": len(sample), "examples": ["e"],
                         "review_ids": [x["id"] for x in sample]}],
            "simple_responses": {"count": 0, "examples": [], "review_ids": []},
        }
    return fake


@pytest.mark.asyncio
async def test_the_seed_reproduces_the_scope_mismatch(app_client):
    from app.db import AsyncSessionLocal
    from app.services.vendors import list_vendors

    async with AsyncSessionLocal() as s:
        k = await _seed(s)
        whole = next(v for v in await list_vendors(s) if v["key"] == k["key"])
        scoped = next(v for v in await list_vendors(s, source_ids={k["src_a"]}) if v["key"] == k["key"])

    shown = lambda v: {c["name"] for c in v["strengths"] + v["weaknesses"]}  # noqa: E731
    assert "Alpha" in shown(scoped)
    assert "Alpha" not in shown(whole)


@pytest.mark.asyncio
async def test_reasons_resolve_inside_the_page_scope(app_client, monkeypatch):
    from app.db import AsyncSessionLocal
    from app.services import vendor_reasons

    async with AsyncSessionLocal() as s:
        k = await _seed(s)
    seen = {}
    monkeypatch.setattr(vendor_reasons, "_call_claude", _fake_llm(seen))

    r = await app_client.get("/api/vendor-reasons", params={
        "vendor_key": k["key"], "category_name": "Alpha", "band": "positive",
        "vendor_category_id": k["vc"],
    })
    assert r.status_code == 200
    data = r.json()
    assert "error" not in data
    assert data["category_name"] == "Alpha" and data["sample_size"] == 2
    assert data["source_ids"] == [k["src_a"]]
    assert sorted(x["id"] for x in seen["sample"]) == k["alpha_pos"]


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", [None, "", "999999", "abc"])
async def test_reasons_resolve_without_a_usable_scope(app_client, monkeypatch, scope):
    """No scope, an empty one, a deleted category: the category is still
    found, by searching every ranked category of the vendor rather than only
    the two Top-5s."""
    from app.db import AsyncSessionLocal
    from app.services import vendor_reasons

    async with AsyncSessionLocal() as s:
        k = await _seed(s)
    seen = {}
    monkeypatch.setattr(vendor_reasons, "_call_claude", _fake_llm(seen))

    params = {"vendor_key": k["key"], "category_name": "Alpha", "band": "positive"}
    if scope is not None:
        params["vendor_category_id"] = scope
    r = await app_client.get("/api/vendor-reasons", params=params)
    assert r.status_code == 200
    data = r.json()
    assert "error" not in data and data["sample_size"] == 2
    assert sorted(x["id"] for x in seen["sample"]) == k["alpha_pos"]


@pytest.mark.asyncio
async def test_reanalyze_keeps_the_card_when_its_category_is_gone(app_client, monkeypatch):
    from app.db import AsyncSessionLocal
    from app.services import vendor_reasons

    async with AsyncSessionLocal() as s:
        k = await _seed(s)
    monkeypatch.setattr(vendor_reasons, "_call_claude", _fake_llm({}))

    live = (await app_client.get("/api/vendor-reasons", params={
        "vendor_key": k["key"], "category_name": "Alpha", "band": "positive",
        "vendor_category_id": k["vc"],
    })).json()
    card_id = (await app_client.post("/api/vendor-reason-cards", json={"result": live})).json()["id"]

    # Saved cards carry no scope: re-running one from the unscoped page works.
    r = await app_client.post(f"/api/vendor-reason-cards/{card_id}/reanalyze")
    assert r.status_code == 200 and r.json()["sample_size"] == 2

    async with AsyncSessionLocal() as s:
        card = await vendor_reasons.get_card(s, card_id)
        card.category_name = "No such category"
        await s.commit()
    r = await app_client.post(f"/api/vendor-reason-cards/{card_id}/reanalyze")
    assert r.status_code == 404
    kept = (await app_client.get(f"/api/vendor-reason-cards/{card_id}")).json()
    assert kept["sample_size"] == 2 and len(kept["reasons"]) == 1


@pytest.mark.asyncio
async def test_vendors_page_hands_its_scope_to_the_reason_calls(app_client):
    from app.db import AsyncSessionLocal

    async with AsyncSessionLocal() as s:
        k = await _seed(s)
    page = (await app_client.get("/vendors", params={"vendor_category_id": k["vc"]})).text
    assert f"const _VENDOR_CATEGORY_ID = '{k['vc']}';" in page
    assert "const _VENDOR_CATEGORY_ID = '';" in (await app_client.get("/vendors")).text
