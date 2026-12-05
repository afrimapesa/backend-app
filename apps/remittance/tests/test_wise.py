from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from io import StringIO

import pytest
from django.core.cache import cache
from django.core.management import call_command
from django.utils import timezone

from apps.fx.models import FxMidRate
from apps.ingestion.base import TransientError
from apps.ingestion.http import FeedError
from apps.ingestion.models import IngestionRun
from apps.reference.models import Corridor, Provider
from apps.remittance import compare, wise
from apps.remittance.models import ProviderQuote

pytestmark = pytest.mark.django_db

# Mid-market rates per 1 USD, as the live FX feed would store them.
USD_TO = {
    "GBP": "0.75",
    "EUR": "0.86",
    "CAD": "1.38",
    "NGN": "1450",
    "GHS": "11.8",
    "KES": "130",
    "ZAR": "17.4",
    "EGP": "53.9",
}
FLAT, PCT = D("0.95"), D("0.0062")  # the fee schedule the fake Wise charges


@pytest.fixture(autouse=True)
def _clear_cache():
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def mids():
    now = timezone.now() - timedelta(minutes=2)  # published just before the quotes
    for code, rate in USD_TO.items():
        FxMidRate.objects.create(
            base_id="USD", quote_id=code, rate=D(rate), observed_at=now, source="manual"
        )


def mid(send, receive):
    usd = D(1) if send == "USD" else D(USD_TO[send])
    return (D(USD_TO[receive]) / usd).quantize(D("0.0001"))


def fake_response(send, receive, amount, *, created=None, ghana_open=False):
    created = created or timezone.now() - timedelta(seconds=5)
    fee = (FLAT + amount * PCT).quantize(D("0.01"))
    rate = mid(send, receive)
    disabled = receive == "GHS" and not ghana_open
    option = {
        "payIn": "BANK_TRANSFER",
        "payOut": "BANK_TRANSFER",
        "disabled": disabled,
        "fee": {"total": float(fee)},
        "targetAmount": float(((amount - fee) * rate).quantize(D("0.01"))),
        "estimatedDelivery": (created + timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    if disabled:
        option["disabledReason"] = {"message": "Sorry, you can't make transfers to GHS"}
    return {
        "rate": float(rate),
        "payOut": "BANK_TRANSFER",
        "createdTime": created.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "paymentOptions": [
            {**option, "payIn": "DEBIT", "fee": {"total": 99.0}},  # ignored: card pay-in
            option,
        ],
    }


@pytest.fixture
def wise_api(monkeypatch):
    """Fake POST /v3/quotes. Returns the list of request bodies it received."""
    calls = []

    def fake_post_json(url, body, *, headers=None):
        assert url == wise.URL
        calls.append(body)
        return fake_response(
            body["sourceCurrency"], body["targetCurrency"], D(str(body["sourceAmount"]))
        )

    monkeypatch.setattr(wise, "post_json", fake_post_json)
    return calls


def run_wise():
    return wise.WiseQuotes(sleep=lambda _: None).run()


def test_stores_a_quote_per_open_route(mids, wise_api):
    run = run_wise()
    assert run.status == IngestionRun.Status.SUCCESS
    assert len(wise_api) == 36  # 16 open corridors x 2 amounts + 1 per closed one
    quotes = ProviderQuote.objects.filter(provider__slug="wise", ingestion_run=run)
    assert quotes.count() == 16  # Ghana is switched off from all four senders
    assert not quotes.filter(corridor__receive_country="GH").exists()
    assert sorted(run.details["unavailable"]) == [
        f"{s}->GH: Sorry, you can't make transfers to GHS" for s in ("CA", "EU", "GB", "US")
    ]
    assert {q.source for q in quotes} == {ProviderQuote.Source.ADAPTER}


def test_fee_schedule_and_rate_are_recovered(mids, wise_api):
    run_wise()
    q = ProviderQuote.objects.get(
        provider__slug="wise", corridor__send_country="GB", corridor__receive_country="KE"
    )
    assert q.fx_rate == mid("GBP", "KES")
    assert abs(q.fee_flat - FLAT) <= D("0.01")
    assert abs(q.fee_pct - PCT) <= D("0.00001")
    assert q.transfer_time == timedelta(hours=2)
    assert [p["amount"] for p in q.raw["quotes"]] == ["200", "2000"]


def test_compare_prices_wise_like_wise_does(mids, wise_api):
    run_wise()
    corridor = Corridor.objects.select_related("send_currency", "receive_currency").get(
        send_country="US", receive_country="NG"
    )
    amount = D(750)
    [result] = compare.compare(corridor, amount, now=timezone.now()).results
    expected = fake_response("USD", "NGN", amount)["paymentOptions"][1]["targetAmount"]
    assert abs(result.net_payout - D(str(expected))) < D(1)  # within a naira of Wise's own quote


def test_real_wise_quote_beats_a_newer_sample_one(mids, wise_api):
    run_wise()
    corridor = Corridor.objects.get(send_country="GB", receive_country="NG")
    ProviderQuote.objects.create(
        provider=Provider.objects.get(slug="wise"),
        corridor=corridor,
        observed_at=timezone.now(),
        fx_rate=D("1"),
        source=ProviderQuote.Source.SAMPLE,
    )
    cache.clear()
    snap = compare.snapshot(corridor, now=timezone.now() + timedelta(seconds=1))
    [quote] = [q for q in snap.quotes if q.provider == "wise"]
    assert quote.fx_rate == mid("GBP", "NGN")
    assert "wise" not in snap.sample_providers


def test_sampler_leaves_wise_alone_once_it_is_live(mids, wise_api):
    run_wise()
    call_command("seed_sample_quotes", "--quotes-only", stdout=StringIO())
    assert not ProviderQuote.objects.filter(provider__slug="wise", source="sample").exists()
    assert ProviderQuote.objects.filter(provider__slug="remitly", source="sample").exists()


def test_route_errors_are_skipped_not_fatal(mids, monkeypatch):
    def flaky(url, body, *, headers=None):
        if body["targetCurrency"] == "EGP":
            raise FeedError("HTTP 422: unsupported route")
        return fake_response(
            body["sourceCurrency"], body["targetCurrency"], D(str(body["sourceAmount"]))
        )

    monkeypatch.setattr(wise, "post_json", flaky)
    run = run_wise()
    assert run.records_stored == 12
    assert "US->EG: HTTP 422: unsupported route" in run.details["unavailable"]


def test_every_route_failing_fails_the_run(mids, monkeypatch):
    def broken(url, body, *, headers=None):
        raise FeedError("HTTP 400: bad request")

    monkeypatch.setattr(wise, "post_json", broken)
    run = run_wise()
    assert run.status == IngestionRun.Status.FAILED
    assert "HTTP 400" in run.error


def test_network_errors_retry_the_fetch(mids, monkeypatch):
    attempts = []

    def down(url, body, *, headers=None):
        attempts.append(1)
        raise TransientError("Network error: timed out")

    monkeypatch.setattr(wise, "post_json", down)
    run = run_wise()
    assert run.status == IngestionRun.Status.FAILED
    assert run.attempts == 3


def test_quote_far_from_mid_market_is_rejected(mids, monkeypatch):
    def off(url, body, *, headers=None):
        raw = fake_response(
            body["sourceCurrency"], body["targetCurrency"], D(str(body["sourceAmount"]))
        )
        if body["targetCurrency"] == "ZAR":
            raw["rate"] *= 0.5  # e.g. a parsing or unit error
        return raw

    monkeypatch.setattr(wise, "post_json", off)
    run = run_wise()
    assert run.status == IngestionRun.Status.PARTIAL
    assert run.records_rejected == 4


class TestFitFees:
    def priced(self, amount, fee):
        return wise.Priced(D(amount), D(fee), D(0), D(1), datetime.now(UTC), None)

    def test_flat_plus_percentage(self):
        assert wise.fit_fees(self.priced(200, "2.19"), self.priced(2000, "13.35")) == (
            D("0.9500"),
            D("0.00620000"),
        )

    def test_never_negative(self):
        assert wise.fit_fees(self.priced(200, "5"), self.priced(2000, "4")) == (D("4.0000"), 0)
        flat, pct = wise.fit_fees(self.priced(200, "0.5"), self.priced(2000, "20"))
        assert flat == 0 and pct == D("0.01")


def test_parse_rejects_a_response_without_a_rate():
    with pytest.raises(FeedError):
        wise.parse_quote({"error": "nope"}, D(200))
