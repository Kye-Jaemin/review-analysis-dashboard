"""Saving a card again for one review-date period.

A period card points at the same sources as its original but only counts
reviews posted inside its window. Saving one must not need any new
collection or analysis: the per-card classification of the in-window
reviews (manual tags, auto categories + tags) is copied across. These
tests pin that the window reaches every panel's numbers, that the
original card is untouched, and that the copy starts out filled in.
"""
import uuid
from datetime import datetime

import pytest


async def _seed(session):
    """One source with reviews in Oct, Nov and Dec 1990 plus one undated,
    one manual card (category tags) that also has auto categories."""
    from app.models import (
        Analysis,
        AutoCategory,
        Category,
        Investigation,
        Review,
        ReviewAutoCategoryLink,
        ReviewManualCategoryLink,
        Sentiment,
        Source,
        SourceType,
        VendorCategory,
    )

    # A distinct source per seed: the test DB is shared, and /vendors groups
    # sources by name, so reusing one label would grow a single big vendor
    # that outranks the ones other tests expect to see first.
    src = Source(type=SourceType.reddit, label=f"r/period-{uuid.uuid4().hex[:8]}", config={})
    root = Category(name="period-root", description="", path="period-root")
    session.add_all([src, root])
    await session.flush()
    sync = Category(name="sync", description="", parent_id=root.id, path="period-root > sync")
    home = Category(name="home", description="", parent_id=root.id, path="period-root > home")
    session.add_all([sync, home])
    await session.flush()
    inv = Investigation(label="Period base", source_ids=[src.id], root_ids=[root.id])
    session.add(inv)
    await session.flush()
    ac_fast = AutoCategory(investigation_id=inv.id, name="Fast", display_order=0, language="en")
    ac_slow = AutoCategory(investigation_id=inv.id, name="Slow", display_order=1, language="en")
    session.add_all([ac_fast, ac_slow])
    session.add(VendorCategory(label="Period group", investigation_ids=[inv.id]))
    await session.flush()

    # (ext, posted_at, sentiment, manual category, auto category)
    # Very old dates: the test DB is shared and /reviews pages newest-first.
    plan = [
        ("oct1", datetime(1990, 10, 5), Sentiment.negative, sync, ac_slow),
        ("oct2", datetime(1990, 10, 31, 23, 59), Sentiment.positive, home, ac_fast),
        ("nov1", datetime(1990, 11, 1, 0, 0), Sentiment.negative, sync, ac_slow),
        ("nov2", datetime(1990, 11, 15), Sentiment.very_negative, sync, ac_slow),
        ("nov3", datetime(1990, 11, 30, 23, 59), Sentiment.positive, home, ac_fast),
        ("dec1", datetime(1990, 12, 1, 0, 0), Sentiment.positive, home, ac_fast),
        ("none", None, Sentiment.negative, sync, ac_slow),
    ]
    for ext, posted, sent, cat, ac in plan:
        r = Review(source_id=src.id, external_id=f"period-{ext}", text=f"text {ext}", posted_at=posted)
        session.add(r)
        await session.flush()
        session.add(Analysis(
            review_id=r.id, category_id=cat.id, sentiment=sent, sentiment_score=3,
            summary=f"summary {ext}", status="succeeded",
        ))
        await session.execute(ReviewManualCategoryLink.insert().values(
            review_id=r.id, investigation_id=inv.id, category_id=cat.id, sentiment=sent.value,
        ))
        await session.execute(ReviewAutoCategoryLink.insert().values(
            review_id=r.id, auto_category_id=ac.id, sentiment=sent.value,
        ))
    await session.commit()
    return {"inv": inv.id, "src": src.id, "root": root.id, "sync": sync.id, "home": home.id}


async def _november(app_client, k, label="Period base (Nov)"):
    r = await app_client.post(
        f"/api/investigations/{k['inv']}/period-copy",
        json={"label": label, "date_from": "1990-11-01", "date_to": "1990-11-30"},
    )
    assert r.status_code == 200, r.text
    return r.json()


def _card(listing, inv_id):
    return next(i for i in listing["investigations"] if i["id"] == inv_id)


@pytest.mark.asyncio
async def test_preview_counts_the_window_and_reports_the_available_span(app_client):
    from app.db import AsyncSessionLocal

    async with AsyncSessionLocal() as s:
        k = await _seed(s)

    r = await app_client.get(f"/api/investigations/{k['inv']}/period-preview")
    assert r.status_code == 200
    d = r.json()
    assert (d["total"], d["undated"], d["count"]) == (7, 1, None)
    assert (d["first_date"], d["last_date"]) == ("1990-10-05", "1990-12-01")

    # Both end days are inclusive: 11-01 00:00 and 11-30 23:59 are in,
    # 10-31 23:59 and 12-01 00:00 are out.
    r = await app_client.get(
        f"/api/investigations/{k['inv']}/period-preview",
        params={"date_from": "1990-11-01", "date_to": "1990-11-30"},
    )
    assert r.json()["count"] == 3
    # Open-ended on either side.
    r = await app_client.get(f"/api/investigations/{k['inv']}/period-preview", params={"date_from": "1990-11-01"})
    assert r.json()["count"] == 4
    r = await app_client.get(f"/api/investigations/{k['inv']}/period-preview", params={"date_to": "1990-10-31"})
    assert r.json()["count"] == 2


@pytest.mark.asyncio
async def test_period_copy_is_a_new_card_and_leaves_the_original_alone(app_client):
    from app.db import AsyncSessionLocal

    async with AsyncSessionLocal() as s:
        k = await _seed(s)
    new = await _november(app_client, k)
    assert new["id"] != k["inv"]
    assert (new["date_from"], new["date_to"], new["review_count"]) == ("1990-11-01", "1990-11-30", 3)

    listing = (await app_client.get("/api/investigations")).json()
    copy, base = _card(listing, new["id"]), _card(listing, k["inv"])
    assert copy["label"] == "Period base (Nov)"
    assert (copy["source_ids"], copy["root_ids"]) == (base["source_ids"], base["root_ids"])
    assert (copy["date_from"], copy["date_to"]) == ("1990-11-01", "1990-11-30")
    # The tile shows the reviews inside the window, the original its full count.
    assert (copy["review_count"], copy["sources"][0]["review_count"]) == (3, 3)
    assert (base["review_count"], base["date_from"], base["date_to"]) == (7, None, None)

    # The copy sits in the same dashboard category as its original.
    vcs = (await app_client.get("/api/vendor-categories")).json()["vendor_categories"]
    group = next(v for v in vcs if v["label"] == "Period group")
    assert set(group["investigation_ids"]) >= {k["inv"], new["id"]}


@pytest.mark.asyncio
async def test_dashboard_numbers_follow_the_window_without_reanalysis(app_client):
    from app.db import AsyncSessionLocal

    async with AsyncSessionLocal() as s:
        k = await _seed(s)
    new = await _november(app_client, k)
    scope = {"source_ids": k["src"], "root_ids": k["root"]}

    stats = (await app_client.get("/api/stats", params={**scope, "investigation_id": new["id"]})).json()
    assert stats["total"] == 3 and stats["analyzed_total"] == 3
    assert stats["sentiment_distribution"]["negative"] == 1
    assert stats["sentiment_distribution"]["very_negative"] == 1
    assert stats["sentiment_distribution"]["positive"] == 1
    assert stats["by_source"][0]["count"] == 3
    # Manual categories arrive already classified — copied, not re-run.
    by_cat = {c["id"]: c["total"] for c in stats["by_category"]}
    assert by_cat == {k["sync"]: 2, k["home"]: 1}
    assert stats["by_root_sentiment"][0]["total"] == 3
    assert len(stats["recent"]) == 3

    full = (await app_client.get("/api/stats", params={**scope, "investigation_id": k["inv"]})).json()
    assert full["total"] == 7
    assert {c["id"]: c["total"] for c in full["by_category"]} == {k["sync"]: 4, k["home"]: 3}

    trend = (await app_client.get(
        "/api/stats/trend", params={**scope, "mode": "distribution", "period": "month", "investigation_id": new["id"]}
    )).json()
    assert [p["bucket"] for p in trend["points"]] == ["1990-11"]
    full_trend = (await app_client.get(
        "/api/stats/trend", params={**scope, "mode": "distribution", "period": "month", "investigation_id": k["inv"]}
    )).json()
    assert [p["bucket"] for p in full_trend["points"]] == ["1990-10", "1990-11", "1990-12"]

    # The category drill-down lists only in-window reviews.
    r = await app_client.get(f"/api/categories/{k['sync']}/reviews", params={"investigation_id": new["id"]})
    assert r.json()["total"] == 2
    assert all(rv["posted_at"].startswith("1990-11") for rv in r.json()["reviews"])
    r = await app_client.get(f"/api/categories/{k['sync']}/reviews", params={"investigation_id": k["inv"]})
    assert r.json()["total"] == 4


@pytest.mark.asyncio
async def test_auto_categories_are_copied_with_their_in_window_tags(app_client):
    from app.db import AsyncSessionLocal

    async with AsyncSessionLocal() as s:
        k = await _seed(s)
    new = await _november(app_client, k)

    base = (await app_client.get("/api/auto-categories", params={"investigation_id": k["inv"]})).json()
    copy = (await app_client.get("/api/auto-categories", params={"investigation_id": new["id"]})).json()
    assert {c["name"]: c["review_count"] for c in base["categories"]} == {"Fast": 3, "Slow": 4}
    assert {c["name"]: c["review_count"] for c in copy["categories"]} == {"Fast": 1, "Slow": 2}
    # Its own category rows, not the original's.
    assert not {c["id"] for c in base["categories"]} & {c["id"] for c in copy["categories"]}
    assert copy["totals"]["all"] == 3 and copy["other"]["count"] == 0
    assert base["totals"]["all"] == 7

    slow = next(c for c in copy["categories"] if c["name"] == "Slow")
    rv = (await app_client.get(f"/api/auto-categories/{slow['id']}/reviews")).json()["reviews"]
    assert sorted(x["text"] for x in rv) == ["text nov1", "text nov2"]

    # Deleting the copy takes its categories and tags with it, not the original's.
    assert (await app_client.delete(f"/api/investigations/{new['id']}")).status_code == 200
    again = (await app_client.get("/api/auto-categories", params={"investigation_id": k["inv"]})).json()
    assert {c["name"]: c["review_count"] for c in again["categories"]} == {"Fast": 3, "Slow": 4}


@pytest.mark.asyncio
async def test_mind_map_sample_is_limited_to_the_window(app_client, monkeypatch):
    from app.db import AsyncSessionLocal
    from app.services import themes

    async with AsyncSessionLocal() as s:
        k = await _seed(s)
    new = await _november(app_client, k)

    seen = []

    async def fake_call(sample, sentiment, summary_lang, model):
        seen.append(sorted(x["snippet"] for x in sample))
        return {"categories": []}

    monkeypatch.setattr(themes, "_call_claude", fake_call)
    q = {"sentiment": "negative", "source_ids": k["src"], "root_ids": k["root"], "force": "true"}
    r = await app_client.post("/api/themes", params={**q, "investigation_id": new["id"]})
    assert r.status_code == 200 and not r.json().get("error"), r.text
    r = await app_client.post("/api/themes", params={**q, "investigation_id": k["inv"]})
    assert r.status_code == 200 and not r.json().get("error"), r.text
    assert seen == [["summary nov1"], ["summary none", "summary nov1", "summary oct1"]]


@pytest.mark.asyncio
async def test_period_copy_validation(app_client):
    from app.db import AsyncSessionLocal

    async with AsyncSessionLocal() as s:
        k = await _seed(s)
    url = f"/api/investigations/{k['inv']}/period-copy"
    ok = {"label": "x", "date_from": "1990-11-01", "date_to": "1990-11-30"}

    assert (await app_client.post(url, json={**ok, "label": "  "})).status_code == 400
    assert (await app_client.post(url, json={"label": "x"})).status_code == 400
    assert (await app_client.post(url, json={**ok, "date_from": "1990-12-01"})).status_code == 400
    assert (await app_client.post(url, json={**ok, "date_to": "not-a-date"})).status_code == 400
    assert (await app_client.post("/api/investigations/999999/period-copy", json=ok)).status_code == 404
    assert (await app_client.get("/api/investigations/999999/period-preview")).status_code == 404

    # Nothing was created by the rejected calls.
    labels = [i["label"] for i in (await app_client.get("/api/investigations")).json()["investigations"]]
    assert "x" not in labels


@pytest.mark.asyncio
async def test_export_and_import_keep_the_window(app_client):
    from app.db import AsyncSessionLocal

    async with AsyncSessionLocal() as s:
        k = await _seed(s)
    new = await _november(app_client, k, label="Period export")

    exported = await app_client.get(f"/api/investigations/{new['id']}/export")
    assert exported.status_code == 200
    assert exported.json()["investigation"]["date_from"] == "1990-11-01"

    r = await app_client.post(
        "/api/investigations/import",
        files={"file": ("card.json", exported.content, "application/json")},
    )
    assert r.status_code == 200, r.text
    listing = (await app_client.get("/api/investigations")).json()
    imported = _card(listing, r.json()["id"])
    assert (imported["date_from"], imported["date_to"]) == ("1990-11-01", "1990-11-30")


@pytest.mark.asyncio
async def test_period_copy_does_not_count_reviews_twice_in_vendor_analysis(app_client):
    """/vendors sums same-named auto categories across a vendor's cards. A
    period card repeats its original's categories and tags, so it has to
    stay out of that sum."""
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
    )
    from app.services.vendors import list_vendors

    async with AsyncSessionLocal() as s:
        src = Source(type=SourceType.reddit, label=f"r/twice-{uuid.uuid4().hex[:8]}", config={})
        s.add(src)
        await s.flush()
        inv = Investigation(label="Twice base", source_ids=[src.id], root_ids=[])
        s.add(inv)
        await s.flush()
        cat = AutoCategory(investigation_id=inv.id, name="Battery", display_order=0, language="en")
        s.add(cat)
        await s.flush()
        for i in range(12):  # enough to clear the vendor ranking's minimum sample
            r = Review(source_id=src.id, external_id=f"twice-{i}", text="t", posted_at=datetime(1991, 3, 1 + i))
            s.add(r)
            await s.flush()
            s.add(Analysis(review_id=r.id, sentiment=Sentiment.positive, sentiment_score=4, status="succeeded"))
            await s.execute(ReviewAutoCategoryLink.insert().values(
                review_id=r.id, auto_category_id=cat.id, sentiment="positive",
            ))
        await s.commit()
        src_id, inv_id = src.id, inv.id

    async def battery_total():
        async with AsyncSessionLocal() as s:
            (vendor,) = await list_vendors(s, source_ids={src_id})
        return next(c["total"] for c in vendor["strengths"] if c["name"] == "Battery")

    assert await battery_total() == 12
    r = await app_client.post(
        f"/api/investigations/{inv_id}/period-copy",
        json={"label": "Twice (first week)", "date_from": "1991-03-01", "date_to": "1991-03-07"},
    )
    assert r.status_code == 200 and r.json()["review_count"] == 7
    assert await battery_total() == 12


@pytest.mark.asyncio
async def test_reviews_page_and_export_follow_the_window(app_client):
    from app.db import AsyncSessionLocal

    async with AsyncSessionLocal() as s:
        k = await _seed(s)
    new = await _november(app_client, k)

    page = (await app_client.get("/reviews", params={"investigation_id": new["id"]})).text
    assert all(f"text {x}" in page for x in ("nov1", "nov2", "nov3"))
    assert not any(f"text {x}" in page for x in ("oct1", "oct2", "dec1", "none"))

    rows = (await app_client.get("/export", params={"format": "json", "investigation_id": new["id"]})).json()
    assert len(rows) == 3
    rows = (await app_client.get("/export", params={"format": "json", "investigation_id": k["inv"]})).json()
    assert len(rows) == 7
