"""Date-range scoped review collection.

Lets a collection run be bounded to a specific posted_at window instead
of always pulling just the newest max_count items — added so trend
analysis over a specific past period doesn't require guessing how far
back max_count needs to reach.

Covers: the shared in_date_range() helper, each collector's
date-bounded fetch/filter behavior (Google Play pages backward via
continuation_token, App Store early-stops its chronological
"mostRecent" sort, Reddit early-stops its "new" listing, the custom-URL
collector is a no-op passthrough since it can't parse dates), and the
/sources/{id}/collect route's form handling + CollectionJob persistence.
"""
from datetime import date, datetime, timezone
from unittest.mock import MagicMock, patch

import pytest


# ---------------------------------------------------------------------------
# in_date_range()
# ---------------------------------------------------------------------------


def test_in_date_range_no_bounds_always_true():
    from app.services.collectors.base import in_date_range

    assert in_date_range(datetime(2024, 1, 1), None, None) is True
    assert in_date_range(None, date(2024, 1, 1), date(2024, 2, 1)) is True


def test_in_date_range_bounds():
    from app.services.collectors.base import in_date_range

    lo, hi = date(2024, 1, 1), date(2024, 1, 31)
    assert in_date_range(datetime(2024, 1, 15), lo, hi) is True
    assert in_date_range(datetime(2024, 1, 1), lo, hi) is True  # inclusive
    assert in_date_range(datetime(2024, 1, 31), lo, hi) is True  # inclusive
    assert in_date_range(datetime(2023, 12, 31), lo, hi) is False
    assert in_date_range(datetime(2024, 2, 1), lo, hi) is False


def test_in_date_range_open_ended():
    from app.services.collectors.base import in_date_range

    assert in_date_range(datetime(2020, 1, 1), date(2024, 1, 1), None) is False
    assert in_date_range(datetime(2024, 6, 1), date(2024, 1, 1), None) is True
    assert in_date_range(datetime(2024, 6, 1), None, date(2024, 1, 1)) is False


# ---------------------------------------------------------------------------
# Google Play — pages backward via continuation_token for a date range
# ---------------------------------------------------------------------------


def _gp_item(rid: str, when: datetime) -> dict:
    return {"reviewId": rid, "content": f"review {rid}", "userName": "u", "at": when, "score": 4}


@pytest.mark.asyncio
async def test_google_play_unranged_single_call_unchanged():
    from app.models import Source, SourceType
    from app.services.collectors.google_play import GooglePlayCollector

    src = Source(type=SourceType.google_play, label="s", config={"app_id": "com.x", "max_count": 50})
    collector = GooglePlayCollector(src)

    mock_reviews = MagicMock(return_value=(
        [_gp_item("r1", datetime(2024, 6, 1)), _gp_item("r2", datetime(2024, 5, 1))],
        MagicMock(token=None),
    ))
    with patch("google_play_scraper.reviews", mock_reviews):
        items = [i async for i in collector.collect()]

    assert mock_reviews.call_count == 1
    assert [i.external_id for i in items] == ["r1", "r2"]


@pytest.mark.asyncio
async def test_google_play_ranged_pages_backward_and_filters():
    from app.models import Source, SourceType
    from app.services.collectors.google_play import GooglePlayCollector

    src = Source(type=SourceType.google_play, label="s", config={"app_id": "com.x", "max_count": 100})
    collector = GooglePlayCollector(src)

    # Page 1: newest, all after the range. Page 2: straddles the range
    # boundary (one in, one before from_date) — should stop after this page.
    page1 = [_gp_item("r1", datetime(2024, 6, 10)), _gp_item("r2", datetime(2024, 6, 5))]
    page2 = [_gp_item("r3", datetime(2024, 5, 20)), _gp_item("r4", datetime(2024, 4, 1))]
    token1 = MagicMock(token="tok1")
    token2 = MagicMock(token=None)

    calls = {"n": 0}

    def _fake_reviews(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            assert kwargs.get("continuation_token") is None
            return page1, token1
        assert kwargs.get("continuation_token") is token1
        return page2, token2

    with patch("google_play_scraper.reviews", MagicMock(side_effect=_fake_reviews)):
        items = [
            i async for i in collector.collect(from_date=date(2024, 5, 1), to_date=date(2024, 6, 7))
        ]

    # r1 (6/10) and r4 (4/1) are out of range; r2 (6/5) and r3 (5/20) are in.
    assert sorted(i.external_id for i in items) == ["r2", "r3"]
    assert calls["n"] == 2  # stopped after page2 — its oldest (4/1) < from_date


@pytest.mark.asyncio
async def test_google_play_ranged_ignores_max_count():
    """max_count is the "give me the newest N" setting for an unranged
    pull — once a date range is set there's no way to know in advance
    how many reviews fall in it, so the small per-source default must
    not silently truncate a ranged collection."""
    from app.models import Source, SourceType
    from app.services.collectors.google_play import GooglePlayCollector

    src = Source(type=SourceType.google_play, label="s", config={"app_id": "com.x", "max_count": 1})
    collector = GooglePlayCollector(src)
    page1 = [_gp_item("r1", datetime(2024, 6, 1)), _gp_item("r2", datetime(2024, 6, 2))]

    with patch("google_play_scraper.reviews", MagicMock(return_value=(page1, MagicMock(token=None)))):
        items = [i async for i in collector.collect(from_date=date(2024, 1, 1))]

    assert len(items) == 2


# ---------------------------------------------------------------------------
# App Store — chronological early-stop on sortBy=mostRecent
# ---------------------------------------------------------------------------


def _as_entry(ext_id: str, when: str, content: str = "good") -> dict:
    return {
        "id": {"label": ext_id},
        "im:rating": {"label": "5"},
        "content": {"label": content},
        "author": {"name": {"label": "u"}, "uri": {"label": "http://x"}},
        "updated": {"label": when},
    }


class _FakeResp:
    def __init__(self, payload):
        self._payload = payload
        self.status_code = 200

    def json(self):
        return self._payload


@pytest.mark.asyncio
async def test_app_store_most_recent_early_stop_on_date_range():
    from app.models import Source, SourceType
    from app.services.collectors.app_store import AppStoreCollector

    src = Source(type=SourceType.app_store, label="s", config={"app_id": 123, "max_count": 100})
    collector = AppStoreCollector(src)

    # mostRecent page 1: one in-range, one before from_date -> should stop
    # mostRecent before reaching page 2. mostHelpful never called with
    # anything new (empty) just to keep the fixture small.
    page1 = {"feed": {"entry": [
        _as_entry("a1", "2024-06-05T00:00:00-00:00"),
        _as_entry("a2", "2024-04-01T00:00:00-00:00"),
    ]}}
    empty = {"feed": {}}

    calls = []

    async def _fake_get(self, url, *a, **kw):
        calls.append(url)
        if "mostRecent" in url and "page=1" in url:
            return _FakeResp(page1)
        return _FakeResp(empty)

    with patch("httpx.AsyncClient.get", _fake_get):
        items = [
            i async for i in collector.collect(from_date=date(2024, 5, 1), to_date=date(2024, 6, 30))
        ]

    assert [i.external_id for i in items] == ["a1"]
    # Only page 1 of mostRecent (early-stopped) + page 1 of mostHelpful
    # (empty, so it stops immediately too) — never reaches mostRecent page 2.
    assert not any("mostRecent" in u and "page=2" in u for u in calls)


@pytest.mark.asyncio
async def test_app_store_ranged_ignores_max_count():
    from app.models import Source, SourceType
    from app.services.collectors.app_store import AppStoreCollector

    src = Source(type=SourceType.app_store, label="s", config={"app_id": 123, "max_count": 1})
    collector = AppStoreCollector(src)
    page1 = {"feed": {"entry": [
        _as_entry("a1", "2024-06-05T00:00:00-00:00"),
        _as_entry("a2", "2024-06-04T00:00:00-00:00"),
    ]}}
    empty = {"feed": {}}

    async def _fake_get(self, url, *a, **kw):
        if "mostRecent" in url and "page=1" in url:
            return _FakeResp(page1)
        return _FakeResp(empty)

    with patch("httpx.AsyncClient.get", _fake_get):
        items = [
            i async for i in collector.collect(from_date=date(2024, 6, 1), to_date=date(2024, 6, 30))
        ]

    # Both reviews are in range; max_count=1 must not truncate a ranged pull.
    assert sorted(i.external_id for i in items) == ["a1", "a2"]


# ---------------------------------------------------------------------------
# Reddit — early-stop on sort="new"
# ---------------------------------------------------------------------------


def _fake_submission(sid: str, created: datetime):
    sub = MagicMock()
    sub.id = sid
    sub.title = f"title {sid}"
    sub.selftext = ""
    sub.author = "u"
    sub.created_utc = created.replace(tzinfo=timezone.utc).timestamp()
    sub.permalink = f"/r/x/{sid}/"
    sub.score = 1
    sub.num_comments = 0
    sub.comments.replace_more = MagicMock()
    sub.comments.list = MagicMock(return_value=[])
    return sub


@pytest.mark.asyncio
async def test_reddit_new_sort_early_stops_past_from_date():
    from app.models import Source, SourceType
    from app.services.collectors.reddit import RedditCollector

    src = Source(
        type=SourceType.reddit, label="s",
        config={"subreddit": "x", "sort": "new", "include_comments": False, "max_submissions": 500},
    )
    collector = RedditCollector(src)

    subs = [
        _fake_submission("s1", datetime(2024, 6, 10)),
        _fake_submission("s2", datetime(2024, 5, 15)),
        _fake_submission("s3", datetime(2024, 3, 1)),  # before from_date -> stop here
        _fake_submission("s4", datetime(2024, 1, 1)),  # should never be reached
    ]

    fake_reddit = MagicMock()
    fake_reddit.subreddit.return_value.new.return_value = iter(subs)

    with patch("app.services.collectors.reddit._make_reddit", return_value=fake_reddit):
        items = [
            i async for i in collector.collect(from_date=date(2024, 5, 1), to_date=date(2024, 6, 30))
        ]

    assert [i.external_id for i in items] == ["t3_s1", "t3_s2"]


@pytest.mark.asyncio
async def test_web_collector_ignores_date_range_params():
    from app.models import Source, SourceType
    from app.services.collectors.web import WebCollector

    src = Source(type=SourceType.web, label="s", config={"urls": []})
    collector = WebCollector(src)
    # Just confirm the signature accepts the kwargs without error.
    items = [i async for i in collector.collect(from_date=date(2024, 1, 1), to_date=date(2024, 2, 1))]
    assert items == []


# ---------------------------------------------------------------------------
# Route: /sources/{id}/collect form handling + CollectionJob persistence
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_collect_route_stores_date_range_on_job(app_client, monkeypatch):
    from app.db import AsyncSessionLocal
    from app.models import CollectionJob, Source, SourceType

    async def _fake_collect(self, from_date=None, to_date=None):
        return
        yield  # pragma: no cover

    monkeypatch.setattr(
        "app.services.collectors.web.WebCollector.collect", _fake_collect
    )

    async with AsyncSessionLocal() as s:
        src = Source(type=SourceType.web, label="s", config={"urls": []})
        s.add(src)
        await s.commit()
        src_id = src.id

    r = await app_client.post(
        f"/sources/{src_id}/collect",
        data={"from_date": "2024-01-01", "to_date": "2024-03-31"},
    )
    assert r.status_code == 200

    async with AsyncSessionLocal() as s:
        from sqlalchemy import select
        job = (
            await s.execute(
                select(CollectionJob).where(CollectionJob.source_id == src_id)
            )
        ).scalar_one()
        assert job.from_date == date(2024, 1, 1)
        assert job.to_date == date(2024, 3, 31)


@pytest.mark.asyncio
async def test_collect_route_rejects_inverted_range(app_client):
    from app.db import AsyncSessionLocal
    from app.models import Source, SourceType

    async with AsyncSessionLocal() as s:
        src = Source(type=SourceType.web, label="s", config={"urls": []})
        s.add(src)
        await s.commit()
        src_id = src.id

    r = await app_client.post(
        f"/sources/{src_id}/collect",
        data={"from_date": "2024-06-01", "to_date": "2024-01-01"},
    )
    assert r.status_code == 422


@pytest.mark.asyncio
async def test_collect_route_blank_dates_are_optional(app_client, monkeypatch):
    from app.db import AsyncSessionLocal
    from app.models import CollectionJob, Source, SourceType

    async def _fake_collect(self, from_date=None, to_date=None):
        return
        yield  # pragma: no cover

    monkeypatch.setattr(
        "app.services.collectors.web.WebCollector.collect", _fake_collect
    )

    async with AsyncSessionLocal() as s:
        src = Source(type=SourceType.web, label="s", config={"urls": []})
        s.add(src)
        await s.commit()
        src_id = src.id

    # HTML <input type="date"> left empty submits "" — must not 422.
    r = await app_client.post(f"/sources/{src_id}/collect", data={"from_date": "", "to_date": ""})
    assert r.status_code == 200

    async with AsyncSessionLocal() as s:
        from sqlalchemy import select
        job = (
            await s.execute(
                select(CollectionJob).where(CollectionJob.source_id == src_id)
            )
        ).scalar_one()
        assert job.from_date is None
        assert job.to_date is None
