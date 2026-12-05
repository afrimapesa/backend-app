"""Headlines from other publishers ("Around the web"), collected by news feed adapters.

NewsAPI.org (``/v2/everything``) is the first feed. Its free Developer plan is for
development only: the terms forbid staging or production use, so set NEWS_API_KEY only
locally unless the account is on a paid plan. Another feed (a paid API, publisher RSS) can
be added as one more adapter writing the same Headline rows; the site doesn't change.
"""

from __future__ import annotations

import html
import re
import urllib.parse
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from apps.ingestion.base import Adapter, RecordRejected
from apps.ingestion.http import FeedError, get_json
from apps.ingestion.models import IngestionRun
from apps.ingestion.registry import register

from . import front
from .models import Headline

CLOCK_SKEW = timedelta(minutes=5)
KEEP_FOR = timedelta(days=30)  # older headlines are deleted after each run
REMOVED = "[Removed]"  # NewsAPI's placeholder for withdrawn stories


@dataclass(frozen=True)
class HeadlineRecord:
    url: str
    title: str
    description: str
    source_name: str
    image_url: str
    published_at: datetime


TAG = re.compile(r"<[^>]*>")


def clip(text: Any, limit: int) -> str:
    """Plain text: HTML tags removed, entities decoded, whitespace collapsed, clipped."""
    value = " ".join(html.unescape(TAG.sub(" ", str(text or ""))).split())
    return value if len(value) <= limit else value[: limit - 1].rstrip() + "…"


@register
class NewsApiHeadlines(Adapter[dict[str, Any], HeadlineRecord]):
    """https://newsapi.org/docs/endpoints/everything"""

    source = "newsapi"
    url = "https://newsapi.org/v2/everything"
    page_size = 50

    def fetch(self) -> dict[str, Any]:
        key = settings.NEWS_API_KEY
        if not key:
            raise FeedError("NEWS_API_KEY is not set")
        query = urllib.parse.urlencode(
            {
                "q": settings.NEWS_API_QUERY,
                # Match the terms in the headline or summary, not anywhere in the story.
                "searchIn": "title,description",
                "language": "en",
                "sortBy": "publishedAt",
                "pageSize": self.page_size,
            }
        )
        # The key goes in a header, so it never appears in a URL or a log line.
        return get_json(f"{self.url}?{query}", headers={"X-Api-Key": key})

    def normalize(self, raw: dict[str, Any]) -> Sequence[HeadlineRecord]:
        if raw.get("status") != "ok":
            raise FeedError(str(raw.get("message") or raw.get("code") or "status not ok")[:200])
        records = []
        for item in raw.get("articles") or []:
            published = item.get("publishedAt") or ""
            try:
                published_at = datetime.fromisoformat(published.replace("Z", "+00:00"))
            except ValueError:
                published_at = None  # rejected in validate
            records.append(
                HeadlineRecord(
                    url=str(item.get("url") or "").strip(),
                    title=clip(item.get("title"), 300),
                    description=clip(item.get("description"), 500),
                    source_name=clip((item.get("source") or {}).get("name"), 120),
                    image_url=str(item.get("urlToImage") or "").strip()[:1000],
                    published_at=published_at,  # type: ignore[arg-type]
                )
            )
        return records

    def validate(self, record: HeadlineRecord) -> None:
        if not record.url.startswith(("https://", "http://")) or len(record.url) > 1000:
            raise RecordRejected("Missing or invalid link")
        if not record.title or record.title == REMOVED:
            raise RecordRejected("Missing or removed title")
        if not record.source_name:
            raise RecordRejected("Missing source name")
        if record.published_at is None or record.published_at.tzinfo is None:
            raise RecordRejected("Missing or invalid publication time")
        if record.published_at > timezone.now() + CLOCK_SKEW:
            raise RecordRejected("Publication time is in the future")

    def store(self, records: Sequence[HeadlineRecord], run: IngestionRun) -> int:
        image_ok = ("https://",)  # only https images; others are dropped
        Headline.objects.bulk_create(
            [
                Headline(
                    url=r.url,
                    title=r.title,
                    description=r.description,
                    source_name=r.source_name,
                    image_url=r.image_url if r.image_url.startswith(image_ok) else "",
                    published_at=r.published_at,
                    feed=self.source,
                    ingestion_run=run,
                )
                for r in records
            ],
            ignore_conflicts=True,  # a story already collected (same link) is kept as is
        )
        Headline.objects.filter(published_at__lt=timezone.now() - KEEP_FOR).delete()
        transaction.on_commit(front.invalidate)
        return len(records)

    def describe(self, record: HeadlineRecord) -> str:
        return f"{record.source_name}: {record.title[:80]}"
