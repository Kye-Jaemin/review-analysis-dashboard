"""Per-(vendor, category, sentiment band) "why?" analysis.

When the user clicks a strength or weakness on /vendors, this service:

  1. Resolves the vendor → source_ids and the category → AutoCategory ids
     using the SAME single-vendor, non-hidden filter as list_vendors().
  2. Pulls up to SAMPLE_LIMIT unique review snippets within that scope,
     scoped to the sentiment band the user clicked (positive band for
     strengths = {positive, very_positive}; negative for weaknesses).
  3. Asks Claude to identify 4–6 distinct REASONS the users gave, with
     per-reason counts and 2–3 short example quotes per reason.
  4. Overrides each reason's count with the truthful sample-side count
     (themes.py pattern) so the chart doesn't drift from sample reality.
  5. Optionally persists the result as a VendorReasonCard so the next
     click loads instantly with no Claude call.

Same temperature=0 + deterministic-count pattern we settled on for the
competitive service and the themes mindmap.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from datetime import datetime
from typing import Any, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models import (
    Analysis,
    Review,
    ReviewAutoCategoryLink,
    Sentiment,
    VendorCategory,
    VendorReasonCard,
)
from app.services.vendor_categories import resolve_vendor_category_source_ids
from app.services.vendors import (
    _NEG_BAND,
    _POS_BAND,
    list_vendors,
    period_clause,
)

logger = logging.getLogger(__name__)


# Effectively the FULL set of reviews for this (vendor, cat, band)
# triple. Positive-only or negative-only slices for a single category
# rarely exceed a few hundred; 2000 is a hard cap that protects against
# pathological cases without truncating real workloads. Combined with
# SNIPPET_CHARS below the worst case is ~2000 × 250 chars ≈ 500K chars,
# well under Haiku 4.5's 200K-token context window.
#
# (Previous value was 100, which was a "themes mindmap" carryover — the
# user explicitly asked for full coverage since positive-only categories
# are usually small enough that capping made every chart look identical
# regardless of the underlying corpus size.)
SAMPLE_LIMIT = 2000

# Per-review character cap for the snippet sent to the LLM. Shorter than
# the themes-mindmap 400-char cap because we're now sending many more
# reviews per call.
SNIPPET_CHARS = 250

# Per-reason example cap. Three short quotes are enough to ground the
# reason in real review text without making the modal scroll forever.
EXAMPLES_PER_REASON = 3

# The analysis is two kinds of LLM call (see _call_claude):
#   1. one call that names the 4–6 reasons, with quotes — a short answer;
#   2. calls that file every review under one of those reasons, a chunk of
#      reviews each, answering one short line per review.
# It used to be a single call that also wrote out the id of every review
# per reason, as one JSON document, and the endpoint answered 503 whenever
# that document came back cut off at the output limit — for 137 reviews
# as readily as for 423. What production logs showed once the answer was
# logged: asked for 4–6 reasons, the model sometimes does not stop there
# and lists reason after reason until the limit. So nothing here depends
# on an answer being complete:
#   - step 1 is stopped after MAX_REASONS reasons (a stop sequence on the
#     reason numbering), and from an answer that was cut off anyway every
#     finished reason is kept (_loose_reasons);
#   - step 2's answers are read line by line: one that stops early or runs
#     on loses a few lines, not the whole result.
LLM_MAX_TOKENS = 4096            # step 1 output ceiling
CLASSIFY_CHUNK = 120             # reviews per step-2 call
CLASSIFY_CONCURRENCY = 4         # step-2 calls in flight at once
CLASSIFY_TOKENS_PER_REVIEW = 10  # step-2 output ceiling; "123 B\n" is 3–4
# Reviews may come back unfiled (they count as simple responses), but past
# this share of the sample — small samples get a few for free — the result
# would misrepresent it: fail instead.
MAX_UNFILED_SHARE = 0.2
MAX_UNFILED_FREE = 3

_REASON_LETTERS = "ABCDEFGH"
MAX_REASONS = len(_REASON_LETTERS)
_NO_REASON = "X"
# "12 B", "[12] B", "12: b", "12. B", "12 - B", "12) (B)", "12 B (pricing)"
_LABEL_LINE = re.compile(r"^\s*\[?(\d+)\]?\s*[:.)\-–—]*\s*\(?([A-Za-z])(?![A-Za-z])")


def _loose_reasons(text: str) -> tuple[list, dict, bool]:
    """Read a step-1 answer that may stop mid-document.

    -> (reason objects, simple_responses object, whether it was complete).
    From a cut-off answer, every reason object that was finished is kept."""
    try:
        doc = json.loads(text)
    except json.JSONDecodeError:
        doc = None
    if isinstance(doc, dict):
        reasons, simple = doc.get("reasons"), doc.get("simple_responses")
        return (
            reasons if isinstance(reasons, list) else [],
            simple if isinstance(simple, dict) else {},
            True,
        )
    decoder = json.JSONDecoder()

    def after(key: str, opener: str) -> int:
        at = text.find(f'"{key}"')
        return text.find(opener, at) if at >= 0 else -1

    simple: dict = {}
    at = after("simple_responses", "{")
    if at >= 0:
        try:
            obj, _ = decoder.raw_decode(text, at)
            simple = obj if isinstance(obj, dict) else {}
        except json.JSONDecodeError:
            pass
    reasons: list = []
    at = after("reasons", "[")
    if at >= 0:
        at += 1
        while True:
            at = re.compile(r"[\s,]*").match(text, at).end()
            if at >= len(text) or text[at] != "{":
                break
            try:
                obj, at = decoder.raw_decode(text, at)
            except json.JSONDecodeError:
                break
            reasons.append(obj)
    return reasons, simple, False


async def _complete(
    *, model: str, max_tokens: int, system: str, user_msg: str,
    stop_sequences: Optional[list[str]] = None,
) -> tuple[str, Optional[str]]:
    """One Claude call -> (text, stop_reason).

    Streamed, with the SDK assembling the final message, so a slow answer
    is not dropped as an idle connection. API failures come back as
    RuntimeError, which the routes turn into a 503 with the message."""
    import anthropic

    client = anthropic.AsyncAnthropic(api_key=settings.ANTHROPIC_API_KEY)
    try:
        async with client.messages.stream(
            model=model,
            max_tokens=max_tokens,
            temperature=0.0,
            system=system,
            messages=[{"role": "user", "content": user_msg}],
            **({"stop_sequences": stop_sequences} if stop_sequences else {}),
        ) as stream:
            resp = await stream.get_final_message()
    except anthropic.RateLimitError as e:
        logger.warning("reasons call rate limited: model=%s %s", model, e)
        raise RuntimeError("the AI service is rate limiting requests; try again in a minute")
    except anthropic.APIStatusError as e:
        logger.warning("reasons call failed: model=%s status=%s %s", model, e.status_code, e)
        raise RuntimeError(f"the AI service returned an error ({e.status_code}); try again")
    except anthropic.APIConnectionError as e:
        logger.warning("reasons call could not reach the AI service: model=%s %s", model, e)
        raise RuntimeError("could not reach the AI service; try again")
    text = "".join(getattr(b, "text", "") for b in resp.content)
    return text, resp.stop_reason

# In-memory cache: same (vendor, category, band, lang) → result.
# 30-min TTL so re-clicks within a session don't burn LLM, but Render
# redeploys (which clear the dict) still trigger re-analysis. Persistent
# storage is the VendorReasonCard table for that purpose.
_CACHE_TTL_SECONDS = 30 * 60
_cache: dict[str, tuple[float, dict]] = {}


def _strip_fences(s: str) -> str:
    s = s.strip()
    if s.startswith("```"):
        s = re.sub(r"^```(?:json)?\s*", "", s)
        s = re.sub(r"\s*```\s*$", "", s)
    return s.strip()


def _cache_key(
    vendor_key: str, category_name: str, band: str, lang: str,
    vendor_category_id: Optional[int] = None,
) -> str:
    return f"{vendor_key}|{category_name.lower()}|{band}|{lang}|vc:{vendor_category_id or ''}"


def _get_cached(key: str) -> Optional[dict]:
    entry = _cache.get(key)
    if not entry:
        return None
    ts, data = entry
    if time.time() - ts > _CACHE_TTL_SECONDS:
        _cache.pop(key, None)
        return None
    return data


def _set_cached(key: str, data: dict) -> None:
    _cache[key] = (time.time(), data)


# One analysis per key at a time. A second identical request that arrives
# while the first is still running (a double click, two tabs) waits for it
# and gets its outcome — result or error — instead of paying for the same
# LLM calls again. In-process, like the cache: the app runs one worker.
_running: dict[str, list] = {}               # key -> [lock, requests holding or waiting]
_failures: dict[str, tuple[float, str]] = {}  # key -> (when, message)


async def single_flight(key: str, *, force: bool, compute) -> dict:
    """`compute()` (which stores its result with _set_cached) run at most
    once at a time per key. `force` skips results cached before this
    request, but still shares one that was produced while it waited."""
    if not force:
        hit = _get_cached(key)
        if hit:
            return {**hit, "cached": True}
    asked_at = time.time()
    entry = _running.setdefault(key, [asyncio.Lock(), 0])
    entry[1] += 1
    try:
        async with entry[0]:
            done = _cache.get(key)
            if done and done[0] >= asked_at:
                return {**done[1], "cached": True}
            failed = _failures.get(key)
            if failed and failed[0] >= asked_at:
                raise RuntimeError(failed[1])
            try:
                result = await compute()
            except RuntimeError as e:
                _failures[key] = (time.time(), str(e))
                raise
            _failures.pop(key, None)
            return result
    finally:
        entry[1] -= 1
        if not entry[1]:
            _running.pop(key, None)


async def _resolve_vendor_category(
    session: AsyncSession,
    vendor_key: str,
    category_name: str,
    vendor_category_id: Optional[int] = None,
) -> Optional[dict]:
    """Find the vendor row (display, source_ids) and the AutoCategory ids
    matching the given category name. Returns None if vendor unknown or
    no matching category.

    vendor_category_id is the dashboard category /vendors is narrowed to.
    The same vendor can have sources in several of those, each with its own
    auto categories, so the row the user clicked has to be looked up in the
    scope it was drawn in. Without a scope (or when the scope no longer
    holds the vendor) the whole workspace is searched.
    """
    if vendor_category_id is not None:
        scope_source_ids, active_vc = await resolve_vendor_category_source_ids(
            session, vendor_category_id
        )
        if active_vc is not None:
            found = _find_category(
                await list_vendors(
                    session,
                    source_ids=scope_source_ids,
                    investigation_ids=active_vc.investigation_ids,
                ),
                vendor_key, category_name,
            )
            if found:
                return found
    return _find_category(await list_vendors(session), vendor_key, category_name)


def _find_category(
    vendors: list[dict], vendor_key: str, category_name: str
) -> Optional[dict]:
    vendor = next((v for v in vendors if v.get("key") == vendor_key), None)
    if not vendor:
        return None
    target = category_name.strip().lower()
    cat_ids: list[int] = []
    cat_display = category_name
    cat_description: Optional[str] = None
    # "categories" is every ranked category of the vendor and always carries
    # the real name/description — the caller sends the real category name
    # (see data-category in vendors.html), and the extraction LLM should
    # reason over that, not a user-facing alias. Searching only the two
    # Top-5s would lose any category that ranks lower in this scope than in
    # the one the user is looking at.
    for s in vendor.get("categories", []):
        if (s.get("name") or "").strip().lower() == target:
            cat_ids.extend(s.get("cat_ids") or [])
            cat_display = s.get("name") or cat_display
            cat_description = s.get("description") or cat_description
    # Dedup while preserving order.
    seen: set[int] = set()
    deduped_ids: list[int] = []
    for cid in cat_ids:
        if cid not in seen:
            seen.add(cid)
            deduped_ids.append(cid)
    if not deduped_ids:
        return None
    return {
        "vendor": vendor,
        "cat_ids": deduped_ids,
        "category_name": cat_display,
        "category_description": cat_description,
    }


async def _fetch_review_sample(
    session: AsyncSession,
    cat_ids: list[int],
    source_ids: list[int],
    band: str,
    *,
    limit: int = SAMPLE_LIMIT,
    within=None,
) -> list[dict]:
    """Pull up to `limit` unique reviews for (cats, sources, sentiment band).

    `within` is an extra WHERE clause — the review-date windows of a vendor
    shown for a period (vendors.period_clause).

    Strongest-first ordering: for positive band, most positive
    sentiment_score first; for negative band, most negative first.
    Stable tiebreak by review id.
    """
    sentiments = _POS_BAND if band == "positive" else _NEG_BAND
    sent_values = [Sentiment(s) for s in sentiments]
    desc = band == "positive"
    order_col = (
        Analysis.sentiment_score.desc().nullslast()
        if desc
        else Analysis.sentiment_score.asc().nullsfirst()
    )
    stmt = (
        select(
            Review.id,
            Review.text,
            Review.rating,
            Analysis.sentiment,
            Analysis.summary,
        )
        .join(Analysis, Analysis.review_id == Review.id)
        .join(
            ReviewAutoCategoryLink,
            ReviewAutoCategoryLink.c.review_id == Review.id,
        )
        .where(ReviewAutoCategoryLink.c.auto_category_id.in_(cat_ids))
        .where(Review.source_id.in_(source_ids))
        .where(Analysis.sentiment.in_(sent_values))
    )
    if within is not None:
        stmt = stmt.where(within)
    rows = (
        await session.execute(
            # Over-fetch because dedup happens in Python.
            stmt.order_by(order_col, Review.id.desc()).limit(limit * 2)
        )
    ).all()

    seen: set[int] = set()
    out: list[dict] = []
    for rid, text, rating, sent, summary in rows:
        if rid in seen:
            continue
        seen.add(rid)
        snippet = (summary if summary else (text or "")).strip().replace("\n", " ")
        out.append({
            "id": int(rid),
            "snippet": snippet[:SNIPPET_CHARS],
            "rating": int(rating) if rating is not None else None,
            "sentiment": sent.value if hasattr(sent, "value") else str(sent),
        })
        if len(out) >= limit:
            break
    return out


def _band_label(band: str, lang: str) -> str:
    if band == "positive":
        return "positive" if lang != "ko" else "긍정적"
    return "negative" if lang != "ko" else "부정적"


async def _call_claude(
    sample: list[dict],
    vendor_display: str,
    category_name: str,
    category_description: Optional[str],
    band: str,
    summary_lang: str,
    model: str,
) -> dict:
    """Ask Claude for 4–6 causal reasons + a separate simple-response
    bucket, then which of them each review belongs to. Returns
      {"reasons": [{reason, count, examples, review_ids}, ...],
       "simple_responses": {count, examples, review_ids}}
    with reasons ordered biggest first. Reviews the model left unfiled are
    in neither list (the caller counts them as simple responses)."""
    if not settings.ANTHROPIC_API_KEY:
        raise RuntimeError("ANTHROPIC_API_KEY is not set")

    lang_label = {"ko": "Korean", "en": "English"}.get(summary_lang, "English")
    polarity = "POSITIVE (praise / what's working)" if band == "positive" else "NEGATIVE (complaints / what's broken)"
    sub_polarity = "positive" if band == "positive" else "negative"
    description_line = (
        f"Category description: {category_description}\n" if category_description else ""
    )
    # Polarity-aware examples for the "outcome vs cause" rule. For positive
    # reviews simple = "X 했어요" / "lost N pounds"; for negative simple =
    # "별로예요" / "doesn't work". The LLM gets concrete pattern matches
    # for both languages so it doesn't have to guess.
    if band == "positive":
        outcome_examples = (
            '       BAD  (outcome statement):  "100파운드 감량 성공", '
            '"lost 20kg in a year", "체중이 빠졌어요", "great results"\n'
            '       GOOD (causal mechanism):  "포인트 시스템이 칼로리를 의식하게 만들어줌", '
            '"AI coach kept me accountable", "커뮤니티 응원이 동기 부여"'
        )
        phrasing_rule = (
            f"CRITICAL — POSITIVE PHRASING (strength band):\n"
            f"  Every reason MUST describe what the product DOES WELL,\n"
            f"  NOT what is missing / lacking / broken / absent. Even a\n"
            f"  review that is overall positive often contains a wish or\n"
            f"  a complaint about a missing feature — those sentences\n"
            f"  are SUGGESTIONS, not positive reasons.\n"
            f"  Examples — these MUST NOT appear as positive reasons:\n"
            f"    ✗ '특정 미량 영양소 추적기능 부재'  (mentions absence)\n"
            f"    ✗ '특정 음식 인식 부족'             (mentions lack)\n"
            f"    ✗ '광고 차단 미흡'                  (mentions inadequacy)\n"
            f"    ✗ '~기능이 아쉬움' / '~을 추가했으면'\n"
            f"    ✗ 'missing X', 'lack of Y', 'wish it had Z', 'no support for'\n"
            f"  Re-frame as the POSITIVE feature that IS present:\n"
            f"    ✓ '포괄적 영양소 추적'              (the feature working)\n"
            f"    ✓ '폭넓은 음식 데이터베이스'        (the strength)\n"
            f"    ✓ '광고 없는 깔끔한 UX'             (positive presence)\n"
            f"    ✓ 'reliable barcode scanner', 'rich nutrient data'\n"
            f"  Reviews that ONLY describe missing/broken aspects go into\n"
            f"  simple_responses, NOT into the main reasons list. The user\n"
            f"  is reading this panel to learn what the product is GOOD\n"
            f"  at — wish-list items belong elsewhere.\n\n"
        )
    else:
        outcome_examples = (
            '       BAD  (outcome statement):  "별로예요", "doesn\'t work for me", '
            '"실망", "useless"\n'
            '       GOOD (causal mechanism):  "동기화 오류로 데이터 손실", '
            '"광고가 너무 잦아 사용 흐름 끊김", "AI 인식이 부정확해 매번 수정 필요"'
        )
        phrasing_rule = (
            f"CRITICAL — NEGATIVE PHRASING (weakness band):\n"
            f"  Every reason MUST describe a PROBLEM, friction point, or\n"
            f"  broken behavior. Praise framed as 'X is great' does NOT\n"
            f"  belong here — even when the review is overall negative,\n"
            f"  isolated praise is not a complaint reason. Reframe any\n"
            f"  positive aside back into the underlying problem.\n\n"
        )

    context = (
        f"Vendor: {vendor_display}\n"
        f"Category: {category_name}\n"
        f"{description_line}"
        f"All reviews below share {polarity} sentiment about this category.\n\n"
    )
    # Step 1 — WHAT the reasons are. The answer names no review numbers, so
    # it stays short however many reviews go in.
    system = (
        f"You analyze user reviews to surface the REASONS behind a specific "
        f"sentiment about a specific product category.\n\n"
        f"{context}"
        f"{phrasing_rule}"
        f"CRITICAL — CAUSE vs OUTCOME:\n"
        f"  A review that only STATES the outcome (\"I lost weight!\", "
        f"\"앱이 별로\") is NOT a reason. A causal reason explains the\n"
        f"  MECHANISM — what specifically about the product produced that\n"
        f"  outcome, or what specifically went wrong.\n"
        f"  Examples (study both lines):\n"
        f"{outcome_examples}\n\n"
        f"  Outcome-only reviews belong to the SEPARATE `simple_responses`\n"
        f"  bucket, NOT to the main reasons list. The user explicitly\n"
        f"  wants to see causal mechanisms, with outcome-only reviews\n"
        f"  surfaced separately as a meta signal.\n\n"
        f"For simple_responses:\n"
        f"  - examples: 3–5 SHORT (<60 chars) representative quotes from\n"
        f"              reviews that only stated the outcome or gave generic\n"
        f"              {sub_polarity} feedback without explaining why.\n\n"
        f"For the main reasons:\n"
        f"  Identify the 4–6 MOST COMMON distinct CAUSAL REASONS the users\n"
        f"  gave for their {sub_polarity} feedback — NEVER more than 6.\n"
        f"  Merge closely related points into one reason. A point made by\n"
        f"  only one or two reviews is NOT a reason: leave it out.\n"
        f"  For each reason:\n"
        f"  - n: 1, 2, 3, … in order\n"
        f"  - reason: short label in {lang_label} (3–8 words, NOUN PHRASE,\n"
        f"            describe the CAUSAL MECHANISM, not the outcome)\n"
        f"  - examples: 2–3 SHORT (<60 chars) representative quotes,\n"
        f"              preserve the original review language.\n"
        f"  Order reasons from the most to the least common. Skip vague\n"
        f"  catch-all reasons (\"users liked it\", \"it works\") — reasons\n"
        f"  must be SUBSTANTIVE and DISTINCT.\n\n"
        f"Do NOT list review numbers or counts.\n\n"
        f"Output JSON only, no prose, no markdown fences, in this order:\n"
        f"{{\n"
        f'  "simple_responses": {{"examples": ["..."]}},\n'
        f'  "reasons": [\n'
        f'    {{"n": 1, "reason": "...", "examples": ["..."]}},\n'
        f'    {{"n": 2, "reason": "...", "examples": ["..."]}}\n'
        f"  ]\n"
        f"}}"
    )
    # Reviews are shown numbered 1..N rather than by database id: short
    # numbers are cheaper to write back in step 2.
    numbered = list(enumerate(sample, start=1))

    def _review_lines(rows) -> str:
        return "Reviews:\n" + "\n".join(
            f"[{n}] (★{r['rating'] or '-'}) {r['snippet']}" for n, r in rows
        )

    # The model is told to stop at 6 reasons and sometimes keeps going: the
    # stop sequences end the answer where reason MAX_REASONS + 1 would begin.
    nxt = MAX_REASONS + 1
    raw_text, stop_reason = await _complete(
        model=model,
        max_tokens=LLM_MAX_TOKENS,
        system=system,
        user_msg=_review_lines(numbered),
        stop_sequences=[f'"n": {nxt}', f'"n":{nxt}'],
    )
    text = _strip_fences(raw_text)
    raw_reasons, raw_simple, complete = _loose_reasons(text)
    if stop_reason == "max_tokens":
        logger.warning(
            "reasons step 1 hit the output limit: model=%s reviews=%d kept=%d head=%r tail=%r",
            model, len(sample), len(raw_reasons), text[:200], text[-300:],
        )
    if not complete and not raw_reasons:
        # Nothing usable: not one finished reason in the answer.
        logger.warning(
            "reasons step 1 returned nothing usable: model=%s reviews=%d stop=%s head=%r tail=%r",
            model, len(sample), stop_reason, text[:200], text[-300:],
        )
        if stop_reason == "max_tokens":
            raise RuntimeError(
                f"the AI answer was cut off at the output limit ({len(sample)} reviews); try again"
            )
        raise RuntimeError(f"failed to parse LLM JSON; raw={text[:200]!r}")

    def _quotes(raw, limit: int) -> list[str]:
        out: list[str] = []
        for e in (raw if isinstance(raw, list) else [])[:limit]:
            ex = str(e).strip() if e is not None else ""
            if ex:
                out.append(ex[:120])
        return out

    reasons_out: list[dict] = []
    for item in raw_reasons[:MAX_REASONS]:
        if not isinstance(item, dict):
            continue
        reason = str(item.get("reason") or "").strip()
        if not reason:
            continue
        reasons_out.append({
            "reason": reason[:120],
            "count": 0,
            "examples": _quotes(item.get("examples"), EXAMPLES_PER_REASON),
            "review_ids": [],
        })
    simple_out = {
        "count": 0,
        "examples": _quotes(raw_simple.get("examples"), 5),
        "review_ids": [],
    }
    if not reasons_out:
        # Nothing causal found: reasons_from_sample files every review
        # under simple responses.
        return {"reasons": [], "simple_responses": simple_out}

    # Step 2 — WHICH reason each review belongs to, a chunk at a time. One
    # short line per review, so an answer that stops early (or runs on
    # past the last review) costs a few lines instead of the whole result.
    letters = _REASON_LETTERS[:len(reasons_out)]
    reason_lines = "\n".join(
        f"{letter}. {r['reason']}"
        + (f"   (e.g. {' / '.join(r['examples'])})" if r["examples"] else "")
        for letter, r in zip(letters, reasons_out)
    )
    none_rule = (
        f"{_NO_REASON}. None of the above — the review only states an outcome or "
        f"gives generic {sub_polarity} feedback without explaining why"
        + (", or only describes something missing or broken" if band == "positive" else "")
        + "."
    )
    classify_system = (
        f"You file user reviews under reasons that were already identified.\n\n"
        f"{context}"
        f"Reasons:\n{reason_lines}\n{none_rule}\n\n"
        f"For EVERY review choose the ONE letter of its PRIMARY reason — the\n"
        f"mechanism it mainly describes. Use {_NO_REASON} when no listed reason\n"
        f"clearly applies; do not force a fit.\n\n"
        f"Output exactly one line per review, in the order given: the review\n"
        f"number, a space, the letter. Like this:\n"
        f"12 B\n13 {_NO_REASON}\n14 A\n"
        f"No other text."
    )
    labels: dict[int, str] = {}
    gate = asyncio.Semaphore(CLASSIFY_CONCURRENCY)

    async def _classify(rows) -> None:
        wanted = {n for n, _ in rows}
        async with gate:
            answer, stop = await _complete(
                model=model,
                max_tokens=64 + CLASSIFY_TOKENS_PER_REVIEW * len(rows),
                system=classify_system,
                user_msg=_review_lines(rows),
            )
        for line in answer.splitlines():
            m = _LABEL_LINE.match(line)
            if not m:
                continue
            n, letter = int(m.group(1)), m.group(2).upper()
            if n in wanted and n not in labels and (letter in letters or letter == _NO_REASON):
                labels[n] = letter
        if stop == "max_tokens":
            logger.warning(
                "reasons step 2 hit the output limit: model=%s chunk=%d labelled=%d tail=%r",
                model, len(rows), len(wanted & labels.keys()), answer[-200:],
            )

    def _chunks(rows):
        return [rows[i:i + CLASSIFY_CHUNK] for i in range(0, len(rows), CLASSIFY_CHUNK)]

    await asyncio.gather(*(_classify(c) for c in _chunks(numbered)))
    missed = [(n, r) for n, r in numbered if n not in labels]
    if missed:
        # One more go for the reviews that came back without a letter.
        await asyncio.gather(*(_classify(c) for c in _chunks(missed)))
        missed = [(n, r) for n, r in numbered if n not in labels]
    if not labels or len(missed) > max(MAX_UNFILED_FREE, len(sample) * MAX_UNFILED_SHARE):
        logger.warning(
            "reasons step 2 left reviews unfiled: model=%s reviews=%d unfiled=%d",
            model, len(sample), len(missed),
        )
        raise RuntimeError(
            f"the AI did not sort {len(missed)} of {len(sample)} reviews; try again"
        )

    by_letter = dict(zip(letters, reasons_out))
    for n, r in numbered:
        letter = labels.get(n)
        if letter in by_letter:
            by_letter[letter]["review_ids"].append(r["id"])
        elif letter == _NO_REASON:
            simple_out["review_ids"].append(r["id"])
        # no letter at all: reasons_from_sample sweeps it into simple responses
    for r in reasons_out:
        r["count"] = len(r["review_ids"])
    simple_out["count"] = len(simple_out["review_ids"])
    # A reason nobody was filed under is not a reason; biggest first.
    reasons_out = sorted(
        (r for r in reasons_out if r["count"]), key=lambda r: -r["count"]
    )
    return {"reasons": reasons_out, "simple_responses": simple_out}


# Substrings that almost always signal a negation / wish / absence
# phrasing, regardless of whether the surrounding review is positive
# overall. When the LLM produces a positive-band reason whose text
# matches any of these, it gets pulled out of the reasons list and its
# review_ids are reassigned to simple_responses (those reviews really
# are positive overall — they just don't describe a working strength,
# so they shouldn't appear under "이 업체가 잘 하는 것").
#
# Kept deliberately tight — words like "없음" are ambiguous (광고 없음
# = positive presence-of-absence), so they're NOT in the list. Add a
# substring here only when it's a near-unambiguous polarity flip.
_POS_REASON_NEGATION_SUBSTRINGS = [
    "부재",           # absence
    "결핍",           # deficiency
    "미흡",           # inadequate
    "부족",           # lack / insufficient
    "아쉽",           # 아쉽다 / 아쉬움 / 아쉬운 — wishful regret stem
    "아쉬워",
    "추가했으면",     # "wish they added"
    "있었으면",       # "wish it had"
    "미지원",         # not supported
    "안 됨",          # doesn't work
    "안됨",
    "되지 않",        # doesn't (work / function)
    "missing",
    "lack of",
    "lacks ",
    "absent",
    "absence",
    "wish it had",
    "wish there",
    "no support for",
    "needs ",         # "needs more X" wish framing
    "would be nice",
    "would love",
]


def _looks_like_pos_negation_reason(text: str) -> bool:
    """True if the reason text reads like a wish / absence / complaint
    rather than a positive feature description. Used only for positive
    band reasons; negative band naturally welcomes these phrasings."""
    if not text:
        return False
    low = str(text).lower()
    return any(needle.lower() in low for needle in _POS_REASON_NEGATION_SUBSTRINGS)


def _strip_negation_reasons_from_positive(
    reasons: list[dict], simple: dict
) -> tuple[list[dict], dict]:
    """Filter positive-band reasons: any whose label matches a negation
    substring is removed; its review_ids merge into simple_responses
    (those reviews still belong to the positive sample — they just
    don't justify being shown as a working strength). Counts get
    re-synced from the resulting review_ids lengths.

    Returns the surviving (reasons, simple)."""
    kept: list[dict] = []
    sim_ids = list(simple.get("review_ids") or [])
    sim_examples = list(simple.get("examples") or [])
    moved = 0
    for r in reasons:
        if _looks_like_pos_negation_reason(r.get("reason") or ""):
            ids = list(r.get("review_ids") or [])
            sim_ids.extend(ids)
            # Borrow a couple of examples so the "단순 결과" tooltip stays
            # informative — capped at 5 to match the simple-bucket budget.
            for ex in (r.get("examples") or [])[:2]:
                if ex and ex not in sim_examples and len(sim_examples) < 5:
                    sim_examples.append(ex)
            moved += 1
        else:
            kept.append(r)
    if moved:
        simple["review_ids"] = sim_ids
        simple["count"] = len(sim_ids)
        simple["examples"] = sim_examples
    return kept, simple


def _sanitize_review_ids(
    reasons: list[dict], simple: dict, sample_ids: set[int]
) -> tuple[list[dict], dict]:
    """Server-side defense against LLM hallucination on review_ids.

      - Drop IDs that weren't in the original sample (the LLM might invent).
      - Dedup across reasons AND simple — every review can belong to one
        bucket at most (matches the prompt rule).
      - First-occurrence wins (preserves the ordering the model produced).
    """
    seen: set[int] = set()
    for r in reasons:
        deduped: list[int] = []
        for rid in r.get("review_ids", []):
            if rid in sample_ids and rid not in seen:
                seen.add(rid)
                deduped.append(rid)
        r["review_ids"] = deduped
    simple_deduped: list[int] = []
    for rid in simple.get("review_ids", []):
        if rid in sample_ids and rid not in seen:
            seen.add(rid)
            simple_deduped.append(rid)
    simple["review_ids"] = simple_deduped
    return reasons, simple


def _cap_counts(reasons: list[dict], simple: dict, sample_size: int) -> tuple[list[dict], dict]:
    """Re-cap reason counts + simple_responses count so the running sum
    stays ≤ sample_size. Reasons are reduced first (in display order);
    if there's still budget left, simple_responses keeps its count.

    Same defensive pattern as the themes.py / competitive.py truth
    override — LLM occasionally over-reports counts in either bucket.
    """
    running = 0
    for r in reasons:
        c = r.get("count", 0)
        if running + c > sample_size:
            r["count"] = max(0, sample_size - running)
        running += r.get("count", 0)
    # Simple bucket eats whatever budget is left.
    simple_count = simple.get("count", 0)
    if running + simple_count > sample_size:
        simple["count"] = max(0, sample_size - running)
    return reasons, simple


# ============================================================================
# Public entry points
# ============================================================================


async def reasons_from_sample(
    sample: list[dict],
    *,
    subject: str,
    category_name: str,
    category_description: Optional[str],
    band: str,
    summary_lang: str,
    model: Optional[str],
) -> dict:
    """LLM call + cleanup for one already-fetched review sample.

    Shared by the vendor strength/weakness flow below and the manual
    category flow (app/services/category_reviews.py) so both get the
    same count/ID invariants. `subject` is whatever the reviews are
    about (a vendor name, an investigation card label).

    Returns {"reasons", "simple_responses", "model"}.
    """
    chosen_model = (model or settings.ANTHROPIC_MODEL).strip()
    if chosen_model not in settings.allowed_models:
        chosen_model = settings.ANTHROPIC_MODEL

    llm_out = await _call_claude(
        sample,
        vendor_display=subject,
        category_name=category_name,
        category_description=category_description,
        band=band,
        summary_lang=summary_lang,
        model=chosen_model,
    )
    # Drop hallucinated review_ids + dedup across buckets BEFORE cap so
    # the counts we trust match the IDs we'll later expand against.
    sample_ids = {r["id"] for r in sample}
    san_reasons, san_simple = _sanitize_review_ids(
        llm_out["reasons"], llm_out["simple_responses"], sample_ids
    )
    # Sweep up the LEFTOVER: reviews the LLM didn't slot into any causal
    # reason OR the simple bucket. The prompt asks for "every review at
    # most once" (≤ sample_size) — in practice the model leaves a small
    # remainder behind, which made the on-screen totals not add up
    # (표본 74 = 인과 44 + 단순 26 + 잉여 4). By definition these are
    # outcome-only reviews — the LLM saw them but couldn't extract a
    # causal mechanism — so they belong in simple_responses. Iterate
    # the original sample (not the set) to preserve display order.
    assigned_ids: set[int] = set()
    for r in san_reasons:
        assigned_ids.update(r.get("review_ids", []))
    assigned_ids.update(san_simple.get("review_ids", []))
    leftover = [r["id"] for r in sample if r["id"] not in assigned_ids]
    if leftover:
        san_simple["review_ids"] = list(san_simple.get("review_ids", [])) + leftover
    # POSITIVE-BAND POLARITY GUARD: even after the prompt rule, the LLM
    # occasionally surfaces reasons whose own LABEL is a negation /
    # wish / absence phrase (e.g. "특정 미량 영양소 추적기능 부재" —
    # technically a "positive sentiment" review mentioning a missing
    # feature, but absolutely not a working strength). Strip those out
    # and bucket their reviews into simple_responses. Skip for negative
    # band — that band welcomes the same vocabulary.
    if band == "positive":
        san_reasons, san_simple = _strip_negation_reasons_from_positive(
            san_reasons, san_simple
        )
    # Truth override (bidirectional): the chart bar, the simple-box
    # badge, and the "전체 리뷰 보기 (N)" button MUST agree on the same
    # N. Sanitize already dropped duplicates and hallucinated IDs, so
    # the surviving review_ids list IS the truth. Snap count to its
    # length whenever the LLM declared anything different.
    #
    # Edge case: when sanitize returned 0 valid IDs (older runs / model
    # didn't include any), we leave count alone — falling back to the
    # LLM's self-reported count is better than rewriting it to 0.
    for r in san_reasons:
        ids_n = len(r.get("review_ids", []))
        if ids_n:
            r["count"] = ids_n
    if san_simple.get("review_ids"):
        san_simple["count"] = len(san_simple["review_ids"])
    # Final cap against sample_size — defense against pathological LLMs
    # that still over-report after sanitize.
    capped_reasons, capped_simple = _cap_counts(
        san_reasons, san_simple, len(sample)
    )
    # Hard invariant: count == len(review_ids) for every bucket.
    # _cap_counts can reduce a `count` without trimming review_ids when
    # the running total bumps against sample_size, which leaves the
    # expand button ("N reviews") and the chart bar ("N") disagreeing.
    # Truncate ids to count if count is now smaller. If count somehow
    # ended up larger than ids (shouldn't after sync above, but
    # defensive), trust ids.
    for r in capped_reasons:
        ids = r.get("review_ids", []) or []
        cnt = int(r.get("count") or 0)
        if cnt < len(ids):
            r["review_ids"] = ids[:cnt]
        elif cnt > len(ids):
            r["count"] = len(ids)
    sids = capped_simple.get("review_ids", []) or []
    cnt = int(capped_simple.get("count") or 0)
    if cnt < len(sids):
        capped_simple["review_ids"] = sids[:cnt]
    elif cnt > len(sids) and sids:
        capped_simple["count"] = len(sids)

    return {
        "reasons": capped_reasons,
        "simple_responses": capped_simple,
        "model": chosen_model,
    }


async def extract_reasons(
    session: AsyncSession,
    *,
    vendor_key: str,
    category_name: str,
    band: str,
    summary_lang: str = "en",
    model: Optional[str] = None,
    force: bool = False,
    vendor_category_id: Optional[int] = None,
) -> dict:
    """Live extraction (LLM call, with in-memory cache).

    Does NOT touch the DB. The route layer is responsible for checking
    for a persisted VendorReasonCard before calling this — if found and
    not force, it returns that instead.

    Returns:
      {
        "vendor_key", "vendor_display", "category_name",
        "category_description", "band",
        "source_ids", "sample_size",
        "reasons": [{reason, count, examples}, ...],
        "model", "cached": bool,
        "generated_at",
      }
    """
    band = band.lower()
    if band not in ("positive", "negative"):
        raise ValueError("band must be 'positive' or 'negative'")
    vendor_key = (vendor_key or "").strip()
    category_name = (category_name or "").strip()
    if not vendor_key or not category_name:
        raise ValueError("vendor_key and category_name are required")

    ckey = _cache_key(vendor_key, category_name, band, summary_lang, vendor_category_id)
    return await single_flight(
        ckey,
        force=force,
        compute=lambda: _extract_live(
            session, ckey, vendor_key, category_name, band, summary_lang, model,
            vendor_category_id,
        ),
    )


async def _extract_live(
    session: AsyncSession,
    ckey: str,
    vendor_key: str,
    category_name: str,
    band: str,
    summary_lang: str,
    model: Optional[str],
    vendor_category_id: Optional[int],
) -> dict:
    resolved = await _resolve_vendor_category(
        session, vendor_key, category_name, vendor_category_id
    )
    if not resolved:
        return {
            "vendor_key": vendor_key,
            "vendor_display": vendor_key,
            "category_name": category_name,
            "category_description": None,
            "band": band,
            "source_ids": [],
            "sample_size": 0,
            "reasons": [],
            "error": "vendor or category not found",
            "cached": False,
        }
    vendor = resolved["vendor"]
    source_ids = vendor.get("source_ids") or []
    # None, or the window(s) the vendor is shown for in this scope.
    period = vendor.get("period_label")

    sample = await _fetch_review_sample(
        session,
        cat_ids=resolved["cat_ids"],
        source_ids=source_ids,
        band=band,
        limit=SAMPLE_LIMIT,
        within=period_clause(vendor),
    )
    if not sample:
        result = {
            "vendor_key": vendor_key,
            "vendor_display": vendor.get("display") or vendor_key,
            "category_name": resolved["category_name"],
            "category_description": resolved["category_description"],
            "band": band,
            "period": period,
            "source_ids": source_ids,
            "sample_size": 0,
            "reasons": [],
            "simple_responses": {"count": 0, "examples": []},
            "model": None,
            "cached": False,
            "generated_at": None,
            "message": "no_reviews_in_band",
        }
        _set_cached(ckey, result)
        return result

    out = await reasons_from_sample(
        sample,
        subject=vendor.get("display") or vendor_key,
        category_name=resolved["category_name"],
        category_description=resolved["category_description"],
        band=band,
        summary_lang=summary_lang,
        model=model,
    )
    capped_reasons = out["reasons"]
    capped_simple = out["simple_responses"]
    chosen_model = out["model"]

    result = {
        "vendor_key": vendor_key,
        "vendor_display": vendor.get("display") or vendor_key,
        "category_name": resolved["category_name"],
        "category_description": resolved["category_description"],
        "band": band,
        "period": period,
        "source_ids": source_ids,
        "sample_size": len(sample),
        "reasons": capped_reasons,
        "simple_responses": capped_simple,
        "model": chosen_model,
        "cached": False,
        "generated_at": time.time(),
    }
    _set_cached(ckey, result)
    return result


# ============================================================================
# Saved-card CRUD (mirrors competitive_card pattern)
# ============================================================================


async def list_saved_cards(
    session: AsyncSession, *, include_hidden: bool = False
) -> list[dict]:
    stmt = select(VendorReasonCard)
    if not include_hidden:
        stmt = stmt.where(VendorReasonCard.hidden.is_(False))
    stmt = stmt.order_by(VendorReasonCard.updated_at.desc())
    rows = (await session.execute(stmt)).scalars().all()
    def _reason_count(stored) -> int:
        # Old shape: list, new shape: {reasons: [...], simple_responses: {...}}
        if isinstance(stored, list):
            return len(stored)
        if isinstance(stored, dict):
            return len(stored.get("reasons") or [])
        return 0
    return [
        {
            "id": c.id,
            "vendor_key": c.vendor_key,
            "vendor_display": c.vendor_display,
            "category_name": c.category_name,
            "band": c.band,
            "period": c.period,
            "label": c.label,
            "sample_size": c.sample_size,
            "reasons_count": _reason_count(c.reasons),
            "hidden": c.hidden,
            "created_at": c.created_at.isoformat() if c.created_at else None,
            "updated_at": c.updated_at.isoformat() if c.updated_at else None,
        }
        for c in rows
    ]


async def find_card_lookup(
    session: AsyncSession,
) -> dict[tuple[str, str, str, str], int]:
    """Return {(vendor_key, category_name_lower, band, period): card_id} for
    every visible card ('' = the card covers every review). Used by the
    /vendors page to render 📌 indicators on strengths/weaknesses the user
    has saved — a card only marks the row of the period it was made for."""
    rows = (
        await session.execute(
            select(
                VendorReasonCard.id,
                VendorReasonCard.vendor_key,
                VendorReasonCard.category_name,
                VendorReasonCard.band,
                VendorReasonCard.period,
            ).where(VendorReasonCard.hidden.is_(False))
        )
    ).all()
    return {
        (vk, (cn or "").strip().lower(), b, period or ""): cid
        for cid, vk, cn, b, period in rows
    }


async def get_card(session: AsyncSession, card_id: int) -> Optional[VendorReasonCard]:
    return await session.get(VendorReasonCard, card_id)


async def save_card(
    session: AsyncSession,
    *,
    result: dict,
    label: Optional[str] = None,
) -> VendorReasonCard:
    """Persist a fresh extract_reasons() output as a new card row.

    `simple_responses` is stored alongside the `reasons` list inside the
    same JSON column (we wrap into {"reasons": [...], "simple_responses":
    {...}} on save). Older cards saved before this change have a bare
    list as their reasons column; the load path tolerates both shapes.
    """
    vendor_key = (result.get("vendor_key") or "").strip()
    category_name = (result.get("category_name") or "").strip()
    band = (result.get("band") or "").strip()
    if not vendor_key or not category_name or band not in ("positive", "negative"):
        raise ValueError("result is missing vendor_key / category_name / band")
    # Wrap to preserve simple_responses without a schema migration.
    reasons_payload = {
        "reasons": result.get("reasons") or [],
        "simple_responses": result.get("simple_responses") or {"count": 0, "examples": []},
    }
    card = VendorReasonCard(
        vendor_key=vendor_key[:100],
        vendor_display=(result.get("vendor_display") or vendor_key)[:200],
        category_name=category_name[:200],
        band=band,
        period=((result.get("period") or "").strip()[:100] or None),
        label=(label or category_name)[:200],
        model_used=(result.get("model") or "")[:100] or None,
        sample_size=int(result.get("sample_size") or 0),
        source_ids_snapshot=list(result.get("source_ids") or []),
        reasons=reasons_payload,
        hidden=False,
    )
    session.add(card)
    await session.commit()
    await session.refresh(card)
    return card


async def update_card_label(
    session: AsyncSession, card_id: int, label: str
) -> Optional[VendorReasonCard]:
    card = await session.get(VendorReasonCard, card_id)
    if not card:
        return None
    label = (label or "").strip()
    if not label:
        raise ValueError("label cannot be empty")
    card.label = label[:200]
    await session.commit()
    await session.refresh(card)
    return card


async def toggle_card_hidden(
    session: AsyncSession, card_id: int, hidden: bool
) -> Optional[VendorReasonCard]:
    card = await session.get(VendorReasonCard, card_id)
    if not card:
        return None
    card.hidden = bool(hidden)
    await session.commit()
    await session.refresh(card)
    return card


async def delete_card(session: AsyncSession, card_id: int) -> bool:
    card = await session.get(VendorReasonCard, card_id)
    if not card:
        return False
    await session.delete(card)
    await session.commit()
    return True


async def reanalyze_card(
    session: AsyncSession,
    card_id: int,
    *,
    summary_lang: str = "en",
    model: Optional[str] = None,
    vendor_category_id: Optional[int] = None,
) -> Optional[VendorReasonCard]:
    """Re-run LLM analysis using the card's saved (vendor_key, category,
    band) and overwrite this row's reasons + sample_size + source snapshot.
    """
    card = await session.get(VendorReasonCard, card_id)
    if not card:
        return None
    # The card has to be re-run over the period it was made for. The page's
    # own scope normally is that view; when it isn't (the card was opened
    # from another view), look for a dashboard category that still shows
    # this vendor for the card's period, then the whole workspace.
    scope_ids: list[Optional[int]] = [vendor_category_id] if vendor_category_id is not None else []
    scope_ids += [
        vc_id for (vc_id,) in (
            await session.execute(select(VendorCategory.id).order_by(VendorCategory.id))
        ).all()
        if vc_id != vendor_category_id
    ] if card.period else []
    scope_ids.append(None)
    for scope_id in scope_ids:
        resolved = await _resolve_vendor_category(
            session, card.vendor_key, card.category_name, scope_id
        )
        if resolved and (resolved["vendor"].get("period_label") or None) == (card.period or None):
            vendor_category_id = scope_id
            break
    else:
        raise LookupError("vendor or category not found")
    fresh = await extract_reasons(
        session,
        vendor_key=card.vendor_key,
        category_name=card.category_name,
        band=card.band,
        summary_lang=summary_lang,
        model=model,
        force=True,
        vendor_category_id=vendor_category_id,
    )
    # The category is gone (card deleted, re-analysed under new names):
    # keep what the card holds instead of overwriting it with nothing.
    if fresh.get("error"):
        raise LookupError(fresh["error"])
    card.reasons = {
        "reasons": fresh.get("reasons") or [],
        "simple_responses": fresh.get("simple_responses") or {"count": 0, "examples": []},
    }
    card.sample_size = int(fresh.get("sample_size") or 0)
    card.source_ids_snapshot = list(fresh.get("source_ids") or [])
    if fresh.get("model"):
        card.model_used = fresh["model"][:100]
    card.vendor_display = (fresh.get("vendor_display") or card.vendor_display)[:200]
    card.updated_at = datetime.utcnow()
    await session.commit()
    await session.refresh(card)
    return card
