from __future__ import annotations

import asyncio
from datetime import date, datetime
from typing import AsyncIterator, Optional

from app.services.collectors.base import CollectedItem, CollectorBase, in_date_range, json_safe


class GooglePlayCollector(CollectorBase):
    @classmethod
    async def search(cls, query: str, country: str = "us", lang: str = "en", **kwargs) -> list[dict]:
        from google_play_scraper import search as gp_search

        # Bump n_hits so developer-name matches (which the scraper ranks lower
        # than title hits) still surface in the candidate list.
        def _run():
            return gp_search(query, lang=lang, country=country, n_hits=25)

        results = await asyncio.to_thread(_run)
        q_lower = (query or "").lower().strip()

        out = []
        for r in results or []:
            app_id = r.get("appId")
            if not app_id:
                # Promoted entries occasionally appear with no appId — skip.
                continue
            title = r.get("title") or app_id
            developer = r.get("developer") or ""
            # Mark whether the developer name matched, so the UI can hint at it.
            dev_match = q_lower and q_lower not in title.lower() and q_lower in developer.lower()
            subtitle = developer + (f" · {r.get('score'):.1f}★" if r.get("score") else "")
            if dev_match:
                # When the match came via developer name (not title), italicise
                # the developer prefix so it's still distinguishable.
                subtitle = f"{developer} (developer match)" + (f" · {r.get('score'):.1f}★" if r.get("score") else "")
            out.append({
                "id": app_id,
                "title": title,
                "subtitle": subtitle,
                "icon_url": r.get("icon"),
                "config": {
                    "app_id": app_id,
                    "country": country,
                    "lang": lang,
                },
            })
        return out[:15]

    def _parse_posted(self, raw) -> Optional[datetime]:
        if isinstance(raw, str):
            try:
                return datetime.fromisoformat(raw.replace("Z", "+00:00"))
            except Exception:
                return None
        return raw

    def _to_item(self, item: dict) -> CollectedItem:
        return CollectedItem(
            external_id=str(item.get("reviewId")),
            text=item.get("content") or "",
            author=item.get("userName"),
            posted_at=self._parse_posted(item.get("at")),
            rating=float(item["score"]) if item.get("score") is not None else None,
            url=None,
            raw=json_safe({k: v for k, v in item.items() if k != "userImage"}),
        )

    async def collect(
        self, from_date: Optional[date] = None, to_date: Optional[date] = None
    ) -> AsyncIterator[CollectedItem]:
        from google_play_scraper import Sort, reviews as gp_reviews

        app_id = self.config.get("app_id")
        if not app_id:
            raise RuntimeError(
                "Google Play app_id is missing from source config. "
                "Delete and re-add the source — the search result you picked had no appId."
            )
        country = self.config.get("country", "us")
        lang = self.config.get("lang", "en")
        max_count = int(self.config.get("max_count", 500))

        if from_date is None and to_date is None:
            # Original, unranged behaviour: a single newest-first call.
            def _run():
                result, _ = gp_reviews(
                    app_id, lang=lang, country=country, sort=Sort.NEWEST, count=max_count,
                )
                return result

            items = await asyncio.to_thread(_run)
            for item in items or []:
                yield self._to_item(item)
            return

        # Date-ranged: the library's reviews are newest-first, and
        # max_count alone would only ever reach the most recent window —
        # an older from_date needs us to keep paging backward via
        # continuation_token. Stop once a page's oldest review is already
        # before from_date (everything after is only older still), or a
        # safety cap is hit, so an open-ended from_date can't run away.
        #
        # max_count itself does NOT apply here — it's the user's "give me
        # the newest N" setting for the unranged flow above, and there's
        # no way to know in advance how many reviews a given date window
        # holds. The real safety bound is _MAX_PAGES × _PAGE_SIZE.
        _PAGE_SIZE = 200
        _MAX_PAGES = 25  # ~5000 reviews scanned, worst case
        token = None
        for _ in range(_MAX_PAGES):
            def _run(tok=token):
                return gp_reviews(
                    app_id, lang=lang, country=country, sort=Sort.NEWEST,
                    count=_PAGE_SIZE, continuation_token=tok,
                )

            batch, token = await asyncio.to_thread(_run)
            if not batch:
                break

            oldest_in_batch: Optional[datetime] = None
            for item in batch:
                posted = self._parse_posted(item.get("at"))
                if posted is not None and (oldest_in_batch is None or posted < oldest_in_batch):
                    oldest_in_batch = posted
                if in_date_range(posted, from_date, to_date):
                    yield self._to_item(item)

            if (
                from_date is not None
                and oldest_in_batch is not None
                and oldest_in_batch.date() < from_date
            ):
                break
            if getattr(token, "token", None) is None:
                break

