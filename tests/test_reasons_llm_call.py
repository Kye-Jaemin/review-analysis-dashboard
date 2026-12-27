"""The reasons analysis must cope with large samples.

It used to be one LLM call whose JSON answer also listed the id of every
review. That answer grew with the sample, and now and then the model kept
writing numbers until the output limit; either way the JSON came back cut
off and the endpoint answered 503.

Now: one call names the reasons (short answer), then every review is filed
under a reason in chunks, one line per review, read leniently.
"""
from __future__ import annotations

import asyncio
import json
import re

import pytest

from app.services import vendor_reasons

MODEL = "claude-haiku-4-5-20251001"
REASONS = json.dumps({
    "reasons": [
        {"reason": "too expensive", "examples": ["costs a lot"]},
        {"reason": "renewal trap", "examples": ["charged again"]},
        {"reason": "nobody mentions this", "examples": []},
    ],
    "simple_responses": {"examples": ["bad"]},
})


def _sample(n, first_id=70001):
    return [
        {"id": first_id + i, "snippet": f"review text {i}", "rating": None, "sentiment": "negative"}
        for i in range(n)
    ]


async def _call(sample):
    return await vendor_reasons._call_claude(
        sample, "Vendor", "Pricing", None, "negative", "en", MODEL
    )


def _by_thirds(n):
    """Reviews 1,4,7.. -> A, 2,5,8.. -> B, 3,6,9.. -> X."""
    return "ABX"[(n - 1) % 3]


@pytest.fixture
def llm(monkeypatch):
    """Stands in for the network call. Step 1 answers `reasons`; step 2
    answers `classify(numbers)` -> (text, stop_reason). Records every call."""
    monkeypatch.setattr(vendor_reasons.settings, "ANTHROPIC_API_KEY", "test-key")
    state = {
        "calls": [],
        "reasons": (REASONS, "end_turn"),
        "classify": lambda nums: ("\n".join(f"{n} {_by_thirds(n)}" for n in nums), "end_turn"),
    }

    async def fake(*, model, max_tokens, system, user_msg, stop_sequences=None):
        numbers = [int(n) for n in re.findall(r"^\[(\d+)\]", user_msg, flags=re.M)]
        step = 2 if system.startswith("You file user reviews") else 1
        state["calls"].append({"step": step, "numbers": numbers, "max_tokens": max_tokens,
                               "system": system, "user_msg": user_msg, "stop": stop_sequences})
        await asyncio.sleep(0)
        return state["reasons"] if step == 1 else state["classify"](numbers)

    monkeypatch.setattr(vendor_reasons, "_complete", fake)
    return state


def _step2(llm):
    return [c for c in llm["calls"] if c["step"] == 2]


@pytest.mark.asyncio
async def test_600_reviews_are_filed_in_chunks_and_mapped_back_to_ids(llm):
    sample = _sample(600)
    out = await _call(sample)

    ids = [r["id"] for r in sample]
    by_reason = {r["reason"]: r for r in out["reasons"]}
    assert by_reason["too expensive"]["review_ids"] == ids[0::3]
    assert by_reason["renewal trap"]["review_ids"] == ids[1::3]
    assert out["simple_responses"]["review_ids"] == ids[2::3]
    assert [r["count"] for r in out["reasons"]] == [200, 200]
    # A reason no review was filed under is dropped.
    assert "nobody mentions this" not in by_reason

    # Step 1 saw every review, numbered from 1 — never the database ids.
    first = llm["calls"][0]
    assert first["step"] == 1 and first["numbers"] == list(range(1, 601))
    assert "70001" not in first["user_msg"]
    # Step 2: five chunks of 120, each with a small, bounded answer.
    chunks = _step2(llm)
    assert sorted(len(c["numbers"]) for c in chunks) == [120] * 5
    assert sorted(n for c in chunks for n in c["numbers"]) == list(range(1, 601))
    assert all(c["max_tokens"] <= 64 + 10 * 120 for c in chunks)
    assert "A. too expensive" in chunks[0]["system"] and "X. None of the above" in chunks[0]["system"]


@pytest.mark.asyncio
async def test_no_answer_size_depends_on_the_whole_sample(llm):
    """The old failure: the output limit had to cover the whole sample."""
    await _call(_sample(2000))
    assert max(c["max_tokens"] for c in llm["calls"]) <= vendor_reasons.LLM_MAX_TOKENS
    assert len(_step2(llm)) == 17


@pytest.mark.asyncio
async def test_an_answer_that_runs_on_past_the_last_review_is_harmless(llm):
    """What broke production: the model keeps counting until the limit."""
    def runaway(nums):
        lines = [f"{n} {_by_thirds(n)}" for n in nums]
        lines += [f"{n} A" for n in range(nums[-1] + 1, nums[-1] + 400)]
        return "\n".join(lines) + "\n99", "max_tokens"

    llm["classify"] = runaway
    sample = _sample(137)
    out = await _call(sample)
    assert sum(r["count"] for r in out["reasons"]) + out["simple_responses"]["count"] == 137
    assert out["reasons"][0]["review_ids"] == [r["id"] for r in sample][0::3]


@pytest.mark.asyncio
async def test_reviews_missing_from_a_cut_off_answer_are_asked_for_again(llm):
    def half_then_all(nums):
        first_round = len(_step2(llm)) == 1
        kept = nums[: len(nums) // 2] if first_round else nums
        return "\n".join(f"{n} {_by_thirds(n)}" for n in kept), "max_tokens" if first_round else "end_turn"

    llm["classify"] = half_then_all
    out = await _call(_sample(100))
    rounds = _step2(llm)
    assert [len(c["numbers"]) for c in rounds] == [100, 50]
    assert rounds[1]["numbers"] == list(range(51, 101))
    assert sum(r["count"] for r in out["reasons"]) + out["simple_responses"]["count"] == 100


@pytest.mark.asyncio
async def test_line_formats_the_model_might_use_are_all_read(llm):
    llm["classify"] = lambda nums: (
        "Here you go:\n[1] A\n2: b\n3. X\n4 - B\n5) (A)\n6 A because it is pricey\n7 Q\n", "end_turn"
    )
    sample = _sample(7)
    out = await _call(sample)
    ids = [r["id"] for r in sample]
    by_reason = {r["reason"]: r["review_ids"] for r in out["reasons"]}
    assert by_reason == {"too expensive": [ids[0], ids[4], ids[5]], "renewal trap": [ids[1], ids[3]]}
    assert out["simple_responses"]["review_ids"] == [ids[2]]
    # 7 (no such letter) is asked for again and, still unanswered, left unfiled.
    assert _step2(llm)[-1]["numbers"] == [7]


@pytest.mark.asyncio
async def test_too_many_unfiled_reviews_is_an_error_not_a_wrong_result(llm):
    llm["classify"] = lambda nums: ("I cannot do that.", "end_turn")
    with pytest.raises(RuntimeError, match="did not sort 50 of 50 reviews"):
        await _call(_sample(50))


def _many_reasons(n):
    """A pretty-printed step-1 answer with n reasons, the way the model
    writes it — as seen in production, where it went on well past 6."""
    return json.dumps({
        "simple_responses": {"examples": ["별로예요"]},
        "reasons": [
            {"n": i, "reason": f"원인 {i}", "examples": [f"예시 {i}-1", f"예시 {i}-2"]}
            for i in range(1, n + 1)
        ],
    }, ensure_ascii=False, indent=2)


@pytest.mark.asyncio
async def test_step_one_is_stopped_where_a_ninth_reason_would_begin(llm):
    """With the stop sequence the API ends the answer at `"n": 9`."""
    full = _many_reasons(30)
    llm["reasons"] = (full[: full.index('"n": 9')], "stop_sequence")
    llm["classify"] = lambda nums: ("\n".join(f"{n} {'ABCDEFGH'[n % 8]}" for n in nums), "end_turn")
    out = await _call(_sample(222))

    assert llm["calls"][0]["stop"] == ['"n": 9', '"n":9']
    assert sorted(r["reason"] for r in out["reasons"]) == [f"원인 {i}" for i in range(1, 9)]
    assert sum(r["count"] for r in out["reasons"]) == 222
    assert out["simple_responses"]["examples"] == ["별로예요"]
    assert "H. 원인 8" in _step2(llm)[0]["system"] and "원인 9" not in _step2(llm)[0]["system"]


@pytest.mark.asyncio
async def test_a_step_one_cut_off_mid_reason_keeps_the_finished_reasons(llm):
    """What production did for 222 reviews: reason after reason until the
    output limit, ending in the middle of one."""
    full = _many_reasons(30)
    llm["reasons"] = (full[: full.index("예시 5-2")], "max_tokens")   # mid-way through reason 5
    out = await _call(_sample(222))
    assert sorted(r["reason"] for r in out["reasons"]) == ["원인 1", "원인 2"]   # A and B get reviews
    assert "D. 원인 4" in _step2(llm)[0]["system"] and "원인 5" not in _step2(llm)[0]["system"]
    assert sum(r["count"] for r in out["reasons"]) + out["simple_responses"]["count"] == 222


@pytest.mark.asyncio
async def test_a_complete_answer_with_too_many_reasons_uses_the_first_eight(llm):
    llm["reasons"] = ("```json\n" + _many_reasons(12) + "\n```", "end_turn")
    await _call(_sample(40))
    assert "H. 원인 8" in _step2(llm)[0]["system"] and "원인 9" not in _step2(llm)[0]["system"]


@pytest.mark.asyncio
async def test_a_cut_off_step_one_is_reported_as_such(llm):
    """Only when not even one reason was finished."""
    llm["reasons"] = ('{"reasons": [{"reason": "x", "examples": ["a', "max_tokens")
    with pytest.raises(RuntimeError, match="cut off at the output limit"):
        await _call(_sample(300))
    assert not _step2(llm)


@pytest.mark.asyncio
async def test_no_causal_reason_means_no_filing_calls(llm):
    llm["reasons"] = (json.dumps({"reasons": [], "simple_responses": {"examples": ["meh"]}}), "end_turn")
    out = await _call(_sample(30))
    assert out == {"reasons": [], "simple_responses": {"count": 0, "examples": ["meh"], "review_ids": []}}
    assert not _step2(llm)


@pytest.mark.asyncio
async def test_large_sample_end_to_end_keeps_every_review(llm):
    """Through reasons_from_sample: every review is counted exactly once,
    including the ones the model never filed."""
    llm["classify"] = lambda nums: (
        "\n".join(f"{n} {_by_thirds(n)}" for n in nums if n % 10), "end_turn"
    )
    sample = _sample(600)
    out = await vendor_reasons.reasons_from_sample(
        sample, subject="Vendor", category_name="Pricing", category_description=None,
        band="negative", summary_lang="en", model=None,
    )
    counted = [i for r in out["reasons"] for i in r["review_ids"]] + out["simple_responses"]["review_ids"]
    assert sorted(counted) == [r["id"] for r in sample]
    assert sum(r["count"] for r in out["reasons"]) + out["simple_responses"]["count"] == 600
    # The 60 never-filed reviews count as simple responses.
    assert out["simple_responses"]["count"] == 180 + 60


# ---------------------------------------------------------------------------
# One analysis per key at a time
# ---------------------------------------------------------------------------
@pytest.fixture
def clean_state():
    vendor_reasons._cache.clear()
    vendor_reasons._failures.clear()
    yield
    vendor_reasons._cache.clear()
    vendor_reasons._failures.clear()


@pytest.mark.asyncio
@pytest.mark.parametrize("force", [False, True])
async def test_identical_requests_at_the_same_time_run_once(clean_state, force):
    runs = 0

    async def compute():
        nonlocal runs
        runs += 1
        await asyncio.sleep(0.05)
        result = {"reasons": ["r"], "cached": False}
        vendor_reasons._set_cached("k", result)
        return result

    results = await asyncio.gather(*(
        vendor_reasons.single_flight("k", force=force, compute=compute) for _ in range(5)
    ))
    assert runs == 1
    assert [r["reasons"] for r in results] == [["r"]] * 5
    assert sorted(r["cached"] for r in results) == [False, True, True, True, True]
    assert not vendor_reasons._running

    # Later: a plain request is served from the cache, a forced one runs again.
    await vendor_reasons.single_flight("k", force=force, compute=compute)
    assert runs == (2 if force else 1)


@pytest.mark.asyncio
async def test_requests_waiting_on_a_failed_analysis_get_its_error(clean_state):
    runs = 0

    async def compute():
        nonlocal runs
        runs += 1
        await asyncio.sleep(0.05)
        raise RuntimeError("the AI service returned an error (529); try again")

    results = await asyncio.gather(
        *(vendor_reasons.single_flight("k", force=False, compute=compute) for _ in range(3)),
        return_exceptions=True,
    )
    assert runs == 1
    assert [str(r) for r in results] == ["the AI service returned an error (529); try again"] * 3
    assert not vendor_reasons._running

    # A later attempt is a fresh one.
    with pytest.raises(RuntimeError):
        await vendor_reasons.single_flight("k", force=False, compute=compute)
    assert runs == 2


@pytest.mark.asyncio
async def test_different_keys_do_not_wait_for_each_other(clean_state):
    order = []

    async def compute(name, delay):
        await asyncio.sleep(delay)
        order.append(name)
        return {"name": name}

    await asyncio.gather(
        vendor_reasons.single_flight("slow", force=False, compute=lambda: compute("slow", 0.05)),
        vendor_reasons.single_flight("fast", force=False, compute=lambda: compute("fast", 0)),
    )
    assert order == ["fast", "slow"]
