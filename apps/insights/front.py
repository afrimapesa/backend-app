"""The news front page, assembled in one pass and cached in Redis.

Any change to an article, author or advertisement drops the cache (see ``signals``), so
editors see their changes at once; otherwise the page is rebuilt at most every
``CACHE_TTL`` seconds, which is also how late a scheduled article can appear.
"""

from __future__ import annotations

from datetime import datetime

from django.core.cache import cache

from .models import Advertisement, Article, Headline
from .serializers import AdvertisementSerializer, ArticleCardSerializer, HeadlineSerializer

CACHE_KEY = "insights:front:v1"
CACHE_TTL = 60
POOL = 200  # most recent live articles considered for the page

TOP_COUNT = 4
LATEST_COUNT = 15
SECTION_COUNT = 4
COMMENTARY_COUNT = 4
EXPLAINER_COUNT = 5
HEADLINE_COUNT = 12
HEADLINES_PER_SOURCE = 2  # so one busy outlet can't fill the list
HEADLINE_POOL = 100


def invalidate() -> None:
    cache.delete(CACHE_KEY)


def front_page(*, now: datetime) -> dict:
    page = cache.get(CACHE_KEY)
    if page is None:
        page = build(now=now)
        cache.set(CACHE_KEY, page, CACHE_TTL)
    return page


def build(*, now: datetime) -> dict:
    articles = list(
        Article.objects.live(now).select_related("author").prefetch_related("countries")[:POOL]
    )
    cards = {a.pk: dict(ArticleCardSerializer(a).data) for a in articles}

    def pick(items, limit, *, exclude=frozenset()):
        return [cards[a.pk] for a in items if a.pk not in exclude][:limit]

    featured = [a for a in articles if a.is_featured]
    lead = featured[0] if featured else (articles[0] if articles else None)
    # Top stories: other featured pieces first, then the newest of the rest.
    top_pool = featured[1:] + [a for a in articles if not a.is_featured]
    top = [a for a in top_pool if a is not lead][:TOP_COUNT]
    on_top = {a.pk for a in top} | ({lead.pk} if lead else set())

    sections = []
    for section in Article.Section:
        in_section = [a for a in articles if a.section == section]
        chosen = pick(in_section, SECTION_COUNT, exclude=on_top) or pick(in_section, SECTION_COUNT)
        if chosen:
            sections.append({"key": section.value, "label": section.label, "articles": chosen})

    commentary_kinds = {Article.Kind.OPINION, Article.Kind.ANALYSIS}
    ads = {}
    for placement in Advertisement.Placement:
        ad = Advertisement.objects.running(now).filter(placement=placement).first()
        ads[placement.value] = dict(AdvertisementSerializer(ad).data) if ad else None

    return {
        "sample": any(a.sample for a in articles),
        "lead": cards[lead.pk] if lead else None,
        "top": [cards[a.pk] for a in top],
        "latest": pick(articles, LATEST_COUNT),
        "sections": sections,
        "commentary": pick([a for a in articles if a.kind in commentary_kinds], COMMENTARY_COUNT),
        "explainers": pick(
            [a for a in articles if a.kind == Article.Kind.EXPLAINER], EXPLAINER_COUNT
        ),
        "ads": ads,
        # Other publishers' stories, newest first (links out; see models.Headline).
        "headlines": [dict(HeadlineSerializer(h).data) for h in _headlines()],
    }


def _headlines() -> list[Headline]:
    """Newest visible headlines, at most HEADLINES_PER_SOURCE from any one publisher."""
    chosen: list[Headline] = []
    per_source: dict[str, int] = {}
    for h in Headline.objects.visible()[:HEADLINE_POOL]:
        if per_source.get(h.source_name, 0) >= HEADLINES_PER_SOURCE:
            continue
        per_source[h.source_name] = per_source.get(h.source_name, 0) + 1
        chosen.append(h)
        if len(chosen) == HEADLINE_COUNT:
            break
    return chosen
