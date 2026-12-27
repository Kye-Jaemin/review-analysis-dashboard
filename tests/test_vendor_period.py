"""/vendors narrowed to a dashboard category that only holds PERIOD cards for
a vendor shows that vendor for the period: review counts, sentiment,
strengths/weaknesses, the reason analysis and its saved cards.

A category with the vendor's ordinary card in it (alone or next to a period
card) shows the vendor in full, as does the unscoped page.
"""
from __future__ import annotations

import uuid
from datetime import datetime

import pytest

NOV = "1993-11-01 ~ 1993-11-30"


async def _seed(app_client):
    """One vendor, one source, one analysed card and its November copy.

      October : 12 reviews, "Battery", positive
      November: 12 reviews, "Battery", negative
                12 reviews, "Price",   positive

    Dashboard categories: `full` holds the card, `period` holds the November
    copy, `mixed` holds both."""
    from app.db import AsyncSessionLocal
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

    stem = f"per{uuid.uuid4().hex[:8]}"
    ids = {"oct": [], "nov_battery": [], "nov_price": []}
    async with AsyncSessionLocal() as s:
        src = Source(type=SourceType.reddit, label=f"r/{stem}", config={})
        s.add(src)
        await s.flush()
        inv = Investigation(label=f"{stem} base", source_ids=[src.id], root_ids=[])
        s.add(inv)
        await s.flush()
        battery = AutoCategory(investigation_id=inv.id, name="Battery", display_order=0, language="en")
        price = AutoCategory(investigation_id=inv.id, name="Price", display_order=1, language="en")
        s.add_all([battery, price])
        await s.flush()

        async def add(bucket, month, day, cat, sentiment):
            r = Review(source_id=src.id, external_id=f"{stem}-{bucket}-{day}", text="t",
                       posted_at=datetime(1993, month, day))
            s.add(r)
            await s.flush()
            s.add(Analysis(review_id=r.id, sentiment=sentiment, sentiment_score=3,
                           summary="s", status="succeeded"))
            await s.execute(ReviewAutoCategoryLink.insert().values(
                review_id=r.id, auto_category_id=cat.id, sentiment=sentiment.value,
            ))
            ids[bucket].append(r.id)

        for d in range(1, 13):
            await add("oct", 10, d, battery, Sentiment.positive)
            await add("nov_battery", 11, d, battery, Sentiment.negative)
            await add("nov_price", 11, d + 12, price, Sentiment.positive)
        await s.commit()
        src_id, inv_id = src.id, inv.id

    r = await app_client.post(
        f"/api/investigations/{inv_id}/period-copy",
        json={"label": f"{stem} november", "date_from": "1993-11-01", "date_to": "1993-11-30"},
    )
    assert r.status_code == 200
    copy_id = r.json()["id"]

    async with AsyncSessionLocal() as s:
        vcs = {
            "full": VendorCategory(label=f"{stem} full", investigation_ids=[inv_id]),
            "period": VendorCategory(label=f"{stem} period", investigation_ids=[copy_id]),
            "mixed": VendorCategory(label=f"{stem} mixed", investigation_ids=[inv_id, copy_id]),
        }
        s.add_all(vcs.values())
        await s.commit()
        vc_ids = {name: vc.id for name, vc in vcs.items()}
    return {"key": stem, "src": src_id, "inv": inv_id, "copy": copy_id, "vc": vc_ids,
            "ids": {b: sorted(v) for b, v in ids.items()}}


async def _vendor(k, scope):
    from app.db import AsyncSessionLocal
    from app.models import VendorCategory
    from app.services.vendors import list_vendors

    async with AsyncSessionLocal() as s:
        if scope is None:
            vendors = await list_vendors(s)
        else:
            vc = await s.get(VendorCategory, k["vc"][scope])
            vendors = await list_vendors(
                s, source_ids={k["src"]}, investigation_ids=vc.investigation_ids
            )
    return next(v for v in vendors if v["key"] == k["key"])


def _cat(vendor, name):
    return next(c for c in vendor["categories"] if c["name"] == name)


def _fake_llm(seen):
    async def fake(sample, vendor_display, category_name, category_description, band, summary_lang, model):
        seen["sample"] = sorted(x["id"] for x in sample)
        return {
            "reasons": [{"reason": f"why ({len(sample)})", "count": len(sample), "examples": ["e"],
                         "review_ids": [x["id"] for x in sample]}],
            "simple_responses": {"count": 0, "examples": [], "review_ids": []},
        }
    return fake


def _reasons(app_client, k, band, scope, category="Battery"):
    params = {"vendor_key": k["key"], "category_name": category, "band": band}
    if scope:
        params["vendor_category_id"] = k["vc"][scope]
    return app_client.get("/api/vendor-reasons", params=params)


@pytest.mark.asyncio
async def test_period_only_category_shows_the_vendor_for_the_period(app_client):
    k = await _seed(app_client)

    v = await _vendor(k, "period")
    assert v["period_label"] == NOV
    assert v["review_count"] == 24 and v["analyzed_count"] == 24
    assert v["sentiments"]["positive"] == 12 and v["sentiments"]["negative"] == 12
    battery = _cat(v, "Battery")
    assert battery["total"] == 12 and battery["sentiments"]["negative"] == 12
    assert _cat(v, "Price")["total"] == 12
    assert [c["name"] for c in v["weaknesses"]][0] == "Battery"


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", [None, "full", "mixed"])
async def test_everywhere_else_the_vendor_is_shown_in_full(app_client, scope):
    k = await _seed(app_client)

    v = await _vendor(k, scope)
    assert v["period_label"] is None and v["periods"] == []
    assert v["review_count"] == 36
    battery = _cat(v, "Battery")
    # The period copy's own tags are not added on top of the original's.
    assert battery["total"] == 24
    assert battery["sentiments"]["positive"] == 12 and battery["sentiments"]["negative"] == 12


@pytest.mark.asyncio
async def test_overlapping_period_cards_count_each_review_once(app_client):
    from app.db import AsyncSessionLocal
    from app.models import VendorCategory

    k = await _seed(app_client)
    r = await app_client.post(
        f"/api/investigations/{k['inv']}/period-copy",
        json={"label": "late november", "date_from": "1993-11-10", "date_to": "1993-11-30"},
    )
    assert r.status_code == 200
    async with AsyncSessionLocal() as s:
        vc = await s.get(VendorCategory, k["vc"]["period"])
        # period-copy puts the new card next to its source card, so the
        # `period` category does not get it by itself.
        vc.investigation_ids = [k["copy"], r.json()["id"]]
        await s.commit()

    v = await _vendor(k, "period")
    assert v["period_label"] == f"{NOV}, 1993-11-10 ~ 1993-11-30"
    assert v["review_count"] == 24
    assert _cat(v, "Battery")["total"] == 12
    assert _cat(v, "Price")["total"] == 12


@pytest.mark.asyncio
async def test_page_marks_the_period(app_client):
    k = await _seed(app_client)

    page = (await app_client.get("/vendors", params={"vendor_category_id": k["vc"]["period"]})).text
    assert f"📅 {NOV}" in page and f'data-period="{NOV}"' in page
    page = (await app_client.get("/vendors", params={"vendor_category_id": k["vc"]["full"]})).text
    assert "vendor-period" not in page and 'data-period=""' in page


@pytest.mark.asyncio
async def test_reason_analysis_reads_only_the_period(app_client, monkeypatch):
    from app.services import vendor_reasons

    k = await _seed(app_client)
    seen = {}
    monkeypatch.setattr(vendor_reasons, "_call_claude", _fake_llm(seen))

    data = (await _reasons(app_client, k, "negative", "period")).json()
    assert data["period"] == NOV and data["sample_size"] == 12
    assert seen["sample"] == k["ids"]["nov_battery"]

    # October's praise is outside the period...
    data = (await _reasons(app_client, k, "positive", "period")).json()
    assert data["sample_size"] == 0 and data["message"] == "no_reviews_in_band"

    # ...and is what the full view analyses.
    data = (await _reasons(app_client, k, "positive", "full")).json()
    assert data["period"] is None and data["sample_size"] == 12
    assert seen["sample"] == k["ids"]["oct"]


def _saved_id(page, band):
    """data-saved-id of the Battery row for `band` on a rendered /vendors page."""
    for chunk in page.split("data-vendor-key=")[1:]:
        head = chunk[:1200]
        if 'data-category="Battery"' in head and f'data-band="{band}"' in head:
            return head.split('data-saved-id="')[1].split('"')[0]
    raise AssertionError("row not on the page")


@pytest.mark.asyncio
async def test_saved_cards_belong_to_the_period_they_were_made_for(app_client, monkeypatch):
    from app.services import vendor_reasons

    k = await _seed(app_client)
    monkeypatch.setattr(vendor_reasons, "_call_claude", _fake_llm({}))

    async def save(scope):
        live = (await _reasons(app_client, k, "negative", scope)).json()
        r = await app_client.post("/api/vendor-reason-cards", json={"result": live})
        assert r.status_code == 200
        return str(r.json()["id"])

    async def page(scope):
        return (await app_client.get("/vendors", params={"vendor_category_id": k["vc"][scope]})).text

    async def export():
        return (await app_client.get("/vendors/export.csv", params={
            "vendor_keys": k["key"], "include": "both", "include_reasons": 1,
        })).text

    period_card = await save("period")
    assert (await app_client.get(f"/api/vendor-reason-cards/{period_card}")).json()["period"] == NOV
    assert _saved_id(await page("period"), "negative") == period_card
    assert _saved_id(await page("full"), "negative") == ""
    # The export lists vendors over every review; a period card is not its.
    assert "why (" not in await export()

    full_card = await save("full")
    assert (await app_client.get(f"/api/vendor-reason-cards/{full_card}")).json()["period"] is None
    assert _saved_id(await page("period"), "negative") == period_card
    assert _saved_id(await page("full"), "negative") == full_card
    assert "why (12)" in await export()


@pytest.mark.asyncio
async def test_reanalysing_a_period_card_stays_in_its_period(app_client, monkeypatch):
    from app.db import AsyncSessionLocal
    from app.models import VendorCategory
    from app.services import vendor_reasons

    k = await _seed(app_client)
    seen = {}
    monkeypatch.setattr(vendor_reasons, "_call_claude", _fake_llm(seen))

    live = (await _reasons(app_client, k, "negative", "period")).json()
    card = (await app_client.post("/api/vendor-reason-cards", json={"result": live})).json()["id"]

    # Re-run from a page that is not the period view (no scope, or the full
    # one): the card's own period is found again.
    for params in ({}, {"vendor_category_id": k["vc"]["full"]}):
        seen.clear()
        r = await app_client.post(f"/api/vendor-reason-cards/{card}/reanalyze", params=params)
        assert r.status_code == 200 and r.json()["period"] == NOV
        assert seen["sample"] == k["ids"]["nov_battery"]

    # No category shows that period any more: refuse instead of quietly
    # replacing the card with an all-reviews analysis.
    async with AsyncSessionLocal() as s:
        await s.delete(await s.get(VendorCategory, k["vc"]["period"]))
        await s.commit()
    r = await app_client.post(f"/api/vendor-reason-cards/{card}/reanalyze")
    assert r.status_code == 404
    kept = (await app_client.get(f"/api/vendor-reason-cards/{card}")).json()
    assert kept["period"] == NOV and kept["sample_size"] == 12
