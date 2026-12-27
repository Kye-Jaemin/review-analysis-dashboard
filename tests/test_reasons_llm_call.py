"""The reasons LLM call must cope with large samples.

The answer lists the number of every review it was given, so its length
grows with the sample. With a flat 4096-token output limit the JSON was cut
off from roughly 250 reviews up and the endpoint answered 503.
"""
from __future__ import annotations

import json
import re

import pytest

from app.services import vendor_reasons


def _sample(n, first_id=70001):
    return [
        {"id": first_id + i, "snippet": f"review text {i}", "rating": None, "sentiment": "negative"}
        for i in range(n)
    ]


async def _call(sample):
    return await vendor_reasons._call_claude(
        sample, "Vendor", "Pricing", None, "negative", "en", "claude-haiku-4-5-20251001"
    )


@pytest.fixture
def llm(monkeypatch):
    """Replace the network call; records what was sent, answers `reply`."""
    monkeypatch.setattr(vendor_reasons.settings, "ANTHROPIC_API_KEY", "test-key")
    state = {"reply": lambda numbers: ("{}", "end_turn")}

    async def fake(*, model, max_tokens, system, user_msg):
        state.update(max_tokens=max_tokens, user_msg=user_msg, system=system)
        numbers = [int(n) for n in re.findall(r"^\[(\d+)\]", user_msg, flags=re.M)]
        return state["reply"](numbers)

    monkeypatch.setattr(vendor_reasons, "_complete", fake)
    return state


@pytest.mark.asyncio
async def test_reviews_are_numbered_from_one_and_mapped_back_to_ids(llm):
    sample = _sample(600)

    def reply(numbers):
        return json.dumps({
            "reasons": [
                {"reason": "too expensive", "count": 400, "examples": ["e"], "review_ids": numbers[:400]},
                # A number that was never in the input must not become an id.
                {"reason": "renewal trap", "count": 151, "examples": ["e"], "review_ids": numbers[400:550] + [9999]},
            ],
            "simple_responses": {"count": 50, "examples": ["bad"], "review_ids": numbers[550:]},
        }), "end_turn"

    llm["reply"] = reply
    out = await _call(sample)

    # The model only ever saw 1..600 — short numbers, cheap to write back.
    assert llm["user_msg"].splitlines()[1].startswith("[1] ")
    assert "[600] " in llm["user_msg"] and "70001" not in llm["user_msg"]

    ids = [r["id"] for r in sample]
    assert out["reasons"][0]["review_ids"] == ids[:400]
    assert out["reasons"][1]["review_ids"] == ids[400:550]
    assert out["simple_responses"]["review_ids"] == ids[550:]


@pytest.mark.asyncio
@pytest.mark.parametrize("n, at_least", [(25, 4096), (600, 8000), (2000, 20000)])
async def test_output_budget_grows_with_the_sample(llm, n, at_least):
    await _call(_sample(n))
    assert at_least <= llm["max_tokens"] <= vendor_reasons.LLM_MAX_TOKENS_CEILING
    # Stays inside what the smallest allowed model can produce.
    assert llm["max_tokens"] <= 64000


@pytest.mark.asyncio
async def test_a_cut_off_answer_is_reported_as_such(llm):
    llm["reply"] = lambda numbers: ('{"reasons": [{"reason": "x", "review_ids": [1, 2, 3', "max_tokens")
    with pytest.raises(RuntimeError, match="cut off at the output limit"):
        await _call(_sample(300))


@pytest.mark.asyncio
async def test_large_sample_end_to_end_keeps_every_review(llm):
    """Through reasons_from_sample: counts add up to the sample and every id
    is a real one, for a sample far past the old cut-off."""
    sample = _sample(600)

    def reply(numbers):
        return json.dumps({
            "reasons": [{"reason": "too expensive", "count": 300, "examples": ["e"], "review_ids": numbers[:300]}],
            "simple_responses": {"count": 100, "examples": ["bad"], "review_ids": numbers[300:400]},
        }), "end_turn"

    llm["reply"] = reply
    out = await vendor_reasons.reasons_from_sample(
        sample, subject="Vendor", category_name="Pricing", category_description=None,
        band="negative", summary_lang="en", model=None,
    )
    assert out["reasons"][0]["count"] == 300
    # The 200 reviews the model left out are swept into the simple bucket.
    assert out["simple_responses"]["count"] == 300
    seen = set(out["reasons"][0]["review_ids"]) | set(out["simple_responses"]["review_ids"])
    assert seen == {r["id"] for r in sample}
