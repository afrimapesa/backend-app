"""Which stored rate counts for a pair (strategy doc §3.1)."""

from datetime import timedelta
from decimal import Decimal as D

import pytest
from django.utils import timezone

from apps.fx.history import daily_history
from apps.fx.models import FxMidRate
from apps.fx.services import latest_mid, latest_mid_rate

pytestmark = pytest.mark.django_db

OXR, ERAPI, FREAKS = "openexchangerates", "exchangerate_api", "currencyfreaks"


@pytest.fixture
def now():
    return timezone.now()


def add(base, quote, rate, source, observed_at):
    FxMidRate.objects.create(
        base_id=base, quote_id=quote, rate=D(rate), source=source, observed_at=observed_at
    )


@pytest.fixture
def usd_legs(now):
    t = now - timedelta(minutes=1)
    for code, rate in [("NGN", "1450"), ("KES", "130"), ("CAD", "1.4"), ("EUR", "0.86")]:
        add("USD", code, rate, OXR, t)
    add("USD", "GBP", "0.75", OXR, t)


def mid(base, quote, now):
    return latest_mid_rate(base, quote, at=now)


class TestFeedPerBase:
    def test_eur_pairs_come_from_exchangerate_api(self, usd_legs, now):
        add("EUR", "NGN", "1700", ERAPI, now - timedelta(minutes=2))
        add("EUR", "NGN", "1999", FREAKS, now - timedelta(minutes=1))  # wrong feed: ignored
        assert mid("EUR", "NGN", now) == D("1700")

    def test_gbp_pairs_come_from_currencyfreaks(self, usd_legs, now):
        add("GBP", "NGN", "1940", FREAKS, now - timedelta(minutes=2))
        add("GBP", "NGN", "1111", ERAPI, now - timedelta(minutes=1))  # wrong feed: ignored
        assert mid("GBP", "NGN", now) == D("1940")

    def test_usd_pairs_come_from_open_exchange_rates(self, usd_legs, now):
        add("USD", "NGN", "9999", ERAPI, now)  # wrong feed: ignored
        assert mid("USD", "NGN", now) == D("1450")

    def test_eur_falls_back_to_the_usd_cross_without_its_feed(self, usd_legs, now):
        assert mid("EUR", "NGN", now) == D("1450") / D("0.86")
        assert latest_mid("EUR", "NGN", at=now).sample is False

    def test_manual_entries_still_count(self, usd_legs, now):
        add("GBP", "KES", "170", "manual", now)
        assert mid("GBP", "KES", now) == D("170")


class TestUsdCrossRates:
    def test_cad_pairs_are_usd_cross_rates(self, usd_legs, now):
        # CAD/NGN = 1/(USD/CAD) x (USD/NGN), even if some feed stored a direct CAD rate.
        add("CAD", "NGN", "5", FREAKS, now)
        assert mid("CAD", "NGN", now) == D("1450") / D("1.4")

    def test_african_cross_rate(self, usd_legs, now):
        assert mid("NGN", "KES", now) == D("130") / D("1450")

    def test_into_usd(self, usd_legs, now):
        assert mid("CAD", "USD", now) == D(1) / D("1.4")
        assert mid("NGN", "USD", now) == D(1) / D("1450")

    def test_missing_leg_means_no_rate(self, usd_legs, now):
        assert mid("CAD", "TZS", now) is None
        assert mid("USD", "TZS", now) is None


class TestDailyHistory:
    def test_cad_history_is_the_usd_cross(self, now):
        today = now.date()
        for n in range(3):
            day = now - timedelta(days=n)
            add("USD", "CAD", "1.4", OXR, day)
            add("USD", "NGN", str(1400 + n), OXR, day)
        series = daily_history("CAD", "NGN", days=3, today=today)
        assert [r for _, r in series.points] == [
            D(1402) / D("1.4"),
            D(1401) / D("1.4"),
            D(1400) / D("1.4"),
        ]
        assert series.derived

    def test_eur_history_uses_its_feed_where_it_has_days(self, now):
        today = now.date()
        for n in range(3):
            day = now - timedelta(days=n)
            add("USD", "EUR", "0.8", OXR, day)
            add("USD", "NGN", "1400", OXR, day)
        add("EUR", "NGN", "1700", ERAPI, now)  # the feed only started today
        series = daily_history("EUR", "NGN", days=3, today=today)
        assert [r for _, r in series.points] == [D(1750), D(1750), D(1700)]
