from datetime import timedelta

import pytest
from django.urls import reverse
from django.utils import timezone

from apps.ingestion.models import IngestionRun
from apps.insights import front, headlines
from apps.insights.models import Headline

pytestmark = pytest.mark.django_db

KEY = "news-key-123"


def iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def article(n, **over):
    item = {
        "source": {"id": None, "name": "BusinessDay"},
        "author": "Reporter",
        "title": f"Naira firms against the dollar {n}",
        "description": "  The naira gained   in official trading.  ",
        "url": f"https://example.com/story-{n}",
        "urlToImage": f"https://example.com/img-{n}.jpg",
        "publishedAt": iso(timezone.now() - timedelta(hours=n)),
        "content": "Full text that must not be stored...",
    }
    item.update(over)
    return item


@pytest.fixture
def served(monkeypatch, settings):
    settings.NEWS_API_KEY = KEY
    calls = []

    def serve(payload):
        def fake_get_json(url, *, headers=None):
            calls.append((url, headers))
            return payload

        monkeypatch.setattr(headlines, "get_json", fake_get_json)
        return calls

    return serve


def run():
    return headlines.NewsApiHeadlines(sleep=lambda _: None).run()


def test_stores_headlines_and_rejects_bad_ones(served):
    calls = served(
        {
            "status": "ok",
            "articles": [
                article(1),
                article(2, title="[Removed]"),
                article(3, url="not-a-link"),
                article(4, source={"name": ""}),
                article(5, publishedAt=iso(timezone.now() + timedelta(hours=2))),
                article(6, urlToImage="http://insecure.example/img.jpg"),
            ],
        }
    )
    result = run()

    assert result.status == IngestionRun.Status.PARTIAL
    assert result.records_rejected == 4
    stored = {h.url: h for h in Headline.objects.all()}
    assert set(stored) == {"https://example.com/story-1", "https://example.com/story-6"}
    first = stored["https://example.com/story-1"]
    assert first.source_name == "BusinessDay"
    assert first.description == "The naira gained in official trading."
    assert first.feed == "newsapi"
    assert stored["https://example.com/story-6"].image_url == ""  # non-https image dropped

    url, headers = calls[0]
    assert headers == {"X-Api-Key": KEY}  # key in a header, never in the URL
    assert KEY not in url and "language=en" in url
    assert "searchIn=title%2Cdescription" in url


def test_same_link_is_not_duplicated(served):
    served({"status": "ok", "articles": [article(1)]})
    run()
    run()
    assert Headline.objects.count() == 1


def test_old_headlines_are_pruned(served):
    Headline.objects.create(
        url="https://example.com/old",
        title="Old",
        source_name="X",
        published_at=timezone.now() - timedelta(days=40),
        feed="newsapi",
    )
    served({"status": "ok", "articles": [article(1)]})
    run()
    assert not Headline.objects.filter(url="https://example.com/old").exists()


def test_error_response_fails_the_run(served):
    served({"status": "error", "code": "apiKeyInvalid", "message": "Your API key is invalid."})
    result = run()
    assert result.status == IngestionRun.Status.FAILED
    assert "invalid" in result.error
    assert KEY not in result.error


def test_missing_key_fails_without_calling_out(served, settings):
    calls = served({})
    settings.NEWS_API_KEY = ""
    result = run()
    assert result.status == IngestionRun.Status.FAILED
    assert "NEWS_API_KEY is not set" in result.error
    assert calls == []


def test_front_page_lists_visible_headlines_newest_first(client):
    now = timezone.now()
    for n, hidden in [(1, False), (2, True), (3, False)]:
        Headline.objects.create(
            url=f"https://example.com/{n}",
            title=f"Story {n}",
            source_name="Nairametrics",
            published_at=now - timedelta(hours=n),
            feed="newsapi",
            is_hidden=hidden,
        )
    front.invalidate()
    body = client.get(reverse("insights-front")).json()
    assert [h["title"] for h in body["headlines"]] == ["Story 1", "Story 3"]
    assert set(body["headlines"][0]) == {
        "title",
        "description",
        "source_name",
        "url",
        "image_url",
        "published_at",
    }


def test_hiding_a_headline_drops_the_cached_front_page(client, django_capture_on_commit_callbacks):
    h = Headline.objects.create(
        url="https://example.com/x",
        title="Off-topic",
        source_name="X",
        published_at=timezone.now(),
        feed="newsapi",
    )
    front.invalidate()
    assert len(client.get(reverse("insights-front")).json()["headlines"]) == 1
    with django_capture_on_commit_callbacks(execute=True):
        h.is_hidden = True
        h.save()
    assert client.get(reverse("insights-front")).json()["headlines"] == []


def test_front_page_caps_headlines_per_source(client):
    now = timezone.now()
    for n in range(5):
        Headline.objects.create(
            url=f"https://punch.example/{n}",
            title=f"Punch {n}",
            source_name="The Punch",
            published_at=now - timedelta(minutes=n),
            feed="newsapi",
        )
    Headline.objects.create(
        url="https://other.example/1",
        title="Other",
        source_name="Nairametrics",
        published_at=now - timedelta(hours=3),
        feed="newsapi",
    )
    front.invalidate()
    titles = [h["title"] for h in client.get(reverse("insights-front")).json()["headlines"]]
    assert titles == ["Punch 0", "Punch 1", "Other"]


def test_html_in_feed_text_is_stripped():
    assert headlines.clip("<ul><li>EU &amp; Africa</li></ul>  financing", 100) == (
        "EU & Africa financing"
    )
    assert headlines.clip("x" * 20, 10) == "x" * 9 + "…"
