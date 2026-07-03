"""Vendor category aliases — display-only rename of a strength/weakness
Top-5 card, independent per band, without touching the underlying
AutoCategory (see app/models/vendor_category_alias.py for the why).

Covers: CRUD roundtrip via the API, band-independence (setting a
strength alias must not leak into the weakness card for the same
category), revert-to-original on delete, the reason-extraction lookup
still resolving against the real category name after aliasing, and a
registration guard (app/db.py's init_db() import list — a model missing
there turns this into a 500 on a fresh DB).
"""
from datetime import datetime

import pytest


def _band_segment(html: str, band: str) -> str:
    """Isolate the rendered <li> block for a given band's card so
    assertions about its content can't accidentally match the other
    band's card (each card repeats its name/description a few times
    across data-* attributes, title=, and the visible text). Assumes
    strengths render before weaknesses (true in vendors.html) and only
    one card of interest per band — bounds the segment to [this card's
    data-band marker, the next card's data-reasons-trigger)."""
    marker = f'data-band="{band}"'
    marker_pos = html.index(marker)
    start = html.rfind("<li ", 0, marker_pos)
    end = html.find("<li ", marker_pos)
    if end == -1:
        end = len(html)
    return html[start:end]


async def _seed_vendor_with_split_category(session):
    """One vendor, one AutoCategory with a genuine split (26.3% positive /
    73.7% negative) so it ranks into BOTH the strength and weakness Top-5
    — the exact scenario where band-independence matters."""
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

    src = Source(
        type=SourceType.google_play, label="s", display_name="AliasTestVendor", config={}
    )
    session.add(src)
    await session.flush()

    inv = Investigation(label="inv", source_ids=[src.id], root_ids=[], display_order=1)
    session.add(inv)
    await session.flush()

    cat = AutoCategory(
        investigation_id=inv.id,
        name="고객 서비스",
        description="문의 이메일에 답장이 없거나 고객 지원이 매우 느리고 비효율적이라는 경험을 다루는 리뷰",
        review_count=38,
        display_order=1,
        language="ko",
    )
    session.add(cat)
    await session.flush()

    score_map = {"positive": 4, "negative": 2}
    for i in range(38):
        sentiment = Sentiment.positive if i < 10 else Sentiment.negative
        r = Review(
            source_id=src.id,
            external_id=f"cs-{i}",
            text=f"review {i}",
            posted_at=datetime(2024, 1, 1),
        )
        session.add(r)
        await session.flush()
        session.add(
            Analysis(
                review_id=r.id,
                sentiment=sentiment,
                sentiment_score=score_map[sentiment.value],
                status="succeeded",
            )
        )
        await session.flush()
        await session.execute(
            ReviewAutoCategoryLink.insert().values(
                review_id=r.id, auto_category_id=cat.id, sentiment=sentiment.value
            )
        )
    await session.commit()
    return "aliastestvendor"  # _vendor_key() lowercases the display name


@pytest.mark.asyncio
async def test_alias_is_independent_per_band(app_client):
    from app.db import AsyncSessionLocal

    async with AsyncSessionLocal() as s:
        vendor_key = await _seed_vendor_with_split_category(s)

    original_desc = "문의 이메일에 답장이 없거나 고객 지원이 매우 느리고 비효율적이라는 경험을 다루는 리뷰"

    # Before aliasing: both cards show the real (negative-framed) description.
    r = await app_client.get("/vendors")
    assert original_desc in _band_segment(r.text, "positive")
    assert original_desc in _band_segment(r.text, "negative")

    # Alias only the STRENGTH card.
    r = await app_client.put(
        "/api/vendor-category-alias",
        json={
            "vendor_key": vendor_key,
            "category_name": "고객 서비스",
            "band": "positive",
            "display_name": "고객 서비스 (일부 만족)",
            "display_description": "일부 사용자는 고객 지원에 만족했다는 긍정 후기",
        },
    )
    assert r.status_code == 200

    r = await app_client.get("/vendors")
    assert r.status_code == 200
    pos_segment = _band_segment(r.text, "positive")
    neg_segment = _band_segment(r.text, "negative")
    assert "고객 서비스 (일부 만족)" in pos_segment
    assert "일부 사용자는 고객 지원에 만족했다는 긍정 후기" in pos_segment
    assert original_desc not in pos_segment
    # The weakness card's original name/description must be untouched.
    assert original_desc in neg_segment
    assert "고객 서비스 (일부 만족)" not in neg_segment
    # And the real category name always survives as data-category (used
    # for reason extraction / saved-card lookups), regardless of alias.
    assert 'data-category="고객 서비스"' in pos_segment

    # Reset removes the alias; both cards revert to the original text.
    r = await app_client.delete(
        "/api/vendor-category-alias",
        params={
            "vendor_key": vendor_key,
            "category_name": "고객 서비스",
            "band": "positive",
        },
    )
    assert r.status_code == 200
    r = await app_client.get("/vendors")
    assert "고객 서비스 (일부 만족)" not in r.text
    assert original_desc in _band_segment(r.text, "positive")
    assert original_desc in _band_segment(r.text, "negative")


@pytest.mark.asyncio
async def test_alias_reset_without_existing_alias_404s(app_client):
    r = await app_client.delete(
        "/api/vendor-category-alias",
        params={"vendor_key": "nope", "category_name": "nope", "band": "positive"},
    )
    assert r.status_code == 404


@pytest.mark.asyncio
async def test_alias_rejects_invalid_band(app_client):
    r = await app_client.put(
        "/api/vendor-category-alias",
        json={
            "vendor_key": "v",
            "category_name": "c",
            "band": "sideways",
            "display_name": "x",
        },
    )
    assert r.status_code == 422


@pytest.mark.asyncio
async def test_reason_extraction_resolves_real_category_after_alias(app_client):
    """_resolve_vendor_category() must match on the real category name
    even when a display alias is set — the extraction LLM should reason
    over the actual category/description, not a UI-only relabeling."""
    from app.db import AsyncSessionLocal
    from app.services.vendor_reasons import _resolve_vendor_category

    async with AsyncSessionLocal() as s:
        vendor_key = await _seed_vendor_with_split_category(s)

    await app_client.put(
        "/api/vendor-category-alias",
        json={
            "vendor_key": vendor_key,
            "category_name": "고객 서비스",
            "band": "positive",
            "display_name": "완전히 다른 별칭",
            "display_description": "완전히 다른 설명",
        },
    )

    async with AsyncSessionLocal() as s:
        resolved = await _resolve_vendor_category(s, vendor_key, "고객 서비스")
    assert resolved is not None
    assert resolved["cat_ids"]
    # Fed to the extraction LLM as context — must stay the real
    # name/description, not the alias.
    assert resolved["category_name"] == "고객 서비스"
    assert "느리고 비효율적" in (resolved["category_description"] or "")


@pytest.mark.asyncio
async def test_registration_guard_fresh_db_accepts_creation(app_client):
    r = await app_client.put(
        "/api/vendor-category-alias",
        json={
            "vendor_key": "v",
            "category_name": "c",
            "band": "positive",
            "display_name": "x",
        },
    )
    assert r.status_code == 200
