from datetime import UTC, datetime, time, timedelta
from decimal import Decimal as D
from io import StringIO

import pytest
from django.core.management import CommandError, call_command
from django.urls import reverse
from django.utils import timezone

from apps.fx.management.commands import backfill_fx_history as cmd
from apps.fx.models import FxMidRate
from apps.ingestion.http import FeedError
from apps.ingestion.models import IngestionRun

pytestmark = pytest.mark.django_db


@pytest.fixture
def oxr(monkeypatch, settings):
    """Fake historical endpoint: NGN climbs by 1 a day; records which days were asked for."""
    settings.OPEN_EXCHANGE_RATES_APP_ID = "key"
    asked = []

    def fake_get_json(url, *, headers=None):
        day = datetime.strptime(url.split("/historical/")[1][:10], "%Y-%m-%d").date()
        asked.append(day)
        end_of_day = datetime.combine(day, time(23, 59, 58), tzinfo=UTC)
        return {
            "timestamp": int(end_of_day.timestamp()),
            "base": "USD",
            "rates": {"NGN": 1400 + day.toordinal() % 100, "KES": 129.1, "XYZ": 1},
        }

    monkeypatch.setattr(cmd, "get_json", fake_get_json)
    return asked


def run(*args):
    out = StringIO()
    call_command("backfill_fx_history", *args, stdout=out)
    return out.getvalue()


def test_backfills_one_row_per_currency_per_day(oxr):
    run("--days", "5")
    today = timezone.now().astimezone(UTC).date()
    assert oxr == [today - timedelta(days=n) for n in range(5, 0, -1)]
    rows = FxMidRate.objects.filter(source="openexchangerates")
    assert rows.filter(quote_id="NGN").count() == 5
    assert rows.filter(quote_id="KES").count() == 5
    assert not rows.filter(quote_id="XYZ").exists()  # unknown codes ignored
    assert {r.observed_at.date() for r in rows} == set(oxr)
    run_row = IngestionRun.objects.get(source="openexchangerates_backfill")
    assert run_row.status == IngestionRun.Status.SUCCESS
    assert run_row.records_stored == 10


def test_running_again_skips_stored_days(oxr):
    run("--days", "5")
    oxr.clear()
    out = run("--days", "7")
    assert len(oxr) == 2
    assert "5 already stored" in out


def test_chart_history_has_every_backfilled_day(oxr, client):
    run("--days", "30")
    body = client.get(reverse("fx-history"), {"base": "USD", "quote": "NGN", "days": 30}).json()
    assert len(body["points"]) == 29  # 30-day window: 29 past days (today not backfilled)
    assert body["sample"] is False


def test_dry_run_calls_nothing(oxr):
    out = run("--days", "10", "--dry-run")
    assert oxr == []
    assert "10 to fetch" in out
    assert not FxMidRate.objects.exists()


def test_plan_without_historical_data_stops_cleanly(monkeypatch, settings):
    settings.OPEN_EXCHANGE_RATES_APP_ID = "key"

    def denied(url, *, headers=None):
        raise FeedError("HTTP 403: not_allowed")

    monkeypatch.setattr(cmd, "get_json", denied)
    with pytest.raises(CommandError, match="not_allowed"):
        run("--days", "3")
    assert IngestionRun.objects.get(source="openexchangerates_backfill").status == "failed"


def test_needs_the_key(settings):
    settings.OPEN_EXCHANGE_RATES_APP_ID = ""
    with pytest.raises(CommandError, match="OPEN_EXCHANGE_RATES_APP_ID"):
        run("--days", "3")


def test_rates_are_decimals(oxr):
    run("--days", "1")
    assert FxMidRate.objects.get(quote_id="KES").rate == D("129.1")
