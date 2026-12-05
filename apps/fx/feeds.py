"""Live mid-market FX feeds (strategy doc §3.1; plan T07).

* Open Exchange Rates: USD pairs (USD/NGN, USD/CAD, ...).
* ExchangeRate-API: EUR pairs (EUR/NGN, ...).
* CurrencyFreaks: GBP pairs (GBP/NGN, ...), computed from its free-plan USD rates.

Each feed fetches every currency in the reference table, so adding a currency row is all it
takes to start collecting it. Pairs a feed doesn't return are skipped. Other pairs are
derived through USD at lookup time (apps.fx.services), e.g. CAD/NGN.

A feed is scheduled only when its key is set (config.settings.base). API keys are sent in
the request but never written to logs, errors or ingestion_runs.
"""

from __future__ import annotations

import re
import urllib.parse
import urllib.request  # noqa: F401  (tests patch feeds.urllib.request)
from collections.abc import Sequence
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Any, ClassVar

from django.conf import settings

from apps.ingestion.http import FeedError, get_json
from apps.ingestion.registry import register
from apps.reference.models import Currency

from .ingestion import FxRateAdapter, RateRecord
from .models import FxMidRate

RATE_PLACES = Decimal("0.0000000001")  # the 10 decimal places FxMidRate stores

__all__ = ["FeedError", "get_json"]


def to_decimal(value: Any) -> Decimal | None:
    try:
        rate = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return rate if rate.is_finite() else None


class JsonFeed(FxRateAdapter[dict[str, Any]]):
    """Shared shape: one request returns {currency: rate} for one base currency."""

    key_setting: ClassVar[str]

    @property
    def key(self) -> str:
        """The API key; a missing key fails the run (recorded in ingestion_runs)."""
        key = str(getattr(settings, self.key_setting, "") or "")
        if not key:
            raise FeedError(f"{self.key_setting} is not set")
        return key

    @property
    def base(self) -> str:
        return "USD"

    def wanted(self) -> list[str]:
        """Every currency in the reference table except the base."""
        return sorted(Currency.objects.exclude(code=self.base).values_list("code", flat=True))

    def records(self, base: str, observed_at: datetime, rates: dict[str, Any]) -> list[RateRecord]:
        out = []
        for code in self.wanted():
            rate = to_decimal(rates.get(code)) if code in rates else None
            if rate is not None:
                out.append(RateRecord(base, code, observed_at, rate))
        return out


@register
class OpenExchangeRates(JsonFeed):
    """https://docs.openexchangerates.org/reference/latest-json (USD base on every plan)."""

    source = "openexchangerates"
    fx_source = FxMidRate.Source.OPEN_EXCHANGE_RATES
    key_setting = "OPEN_EXCHANGE_RATES_APP_ID"
    url = "https://openexchangerates.org/api/latest.json"

    def fetch(self) -> dict[str, Any]:
        query = urllib.parse.urlencode({"app_id": self.key, "symbols": ",".join(self.wanted())})
        return get_json(f"{self.url}?{query}")

    def normalize(self, raw: dict[str, Any]) -> Sequence[RateRecord]:
        if raw.get("error"):
            raise FeedError(str(raw.get("description") or raw.get("message"))[:200])
        base = raw.get("base", "USD")
        if base != self.base:
            raise FeedError(f"Expected base {self.base}, got {base}")
        observed_at = datetime.fromtimestamp(int(raw["timestamp"]), tz=UTC)
        return self.records(base, observed_at, raw.get("rates") or {})


@register
class ExchangeRateApi(JsonFeed):
    """https://www.exchangerate-api.com/docs/standard-requests (v6, any base)."""

    source = "exchangerate_api"
    fx_source = FxMidRate.Source.EXCHANGE_RATE_API
    key_setting = "EXCHANGE_RATE_API_KEY"
    url = "https://v6.exchangerate-api.com/v6"

    @property
    def base(self) -> str:
        return "EUR"

    def fetch(self) -> dict[str, Any]:
        key = urllib.parse.quote(self.key, safe="")
        return get_json(f"{self.url}/{key}/latest/{self.base}")

    def normalize(self, raw: dict[str, Any]) -> Sequence[RateRecord]:
        if raw.get("result") != "success":
            raise FeedError(str(raw.get("error-type") or "result was not success"))
        base = raw.get("base_code")
        if base != self.base:
            raise FeedError(f"Expected base {self.base}, got {base}")
        observed_at = datetime.fromtimestamp(int(raw["time_last_update_unix"]), tz=UTC)
        return self.records(base, observed_at, raw.get("conversion_rates") or {})


@register
class CurrencyFreaks(JsonFeed):
    """https://currencyfreaks.com/documentation.html: GBP pairs, on the free plan.

    The free plan only serves a USD base, so the feed fetches USD rates and stores GBP
    pairs computed from CurrencyFreaks' own figures: GBP/xxx = (USD/xxx) / (USD/GBP),
    and GBP/USD = 1 / (USD/GBP). Every stored row is GBP-based, source "currencyfreaks".
    """

    source = "currencyfreaks"
    fx_source = FxMidRate.Source.CURRENCY_FREAKS
    key_setting = "CURRENCY_FREAKS_API_KEY"
    url = "https://api.currencyfreaks.com/v2.0/rates/latest"
    fetched_base = "USD"

    @property
    def base(self) -> str:
        return "GBP"

    def fetch(self) -> dict[str, Any]:
        # No base or symbols: the free plan's default (USD, all currencies).
        return get_json(f"{self.url}?{urllib.parse.urlencode({'apikey': self.key})}")

    def normalize(self, raw: dict[str, Any]) -> Sequence[RateRecord]:
        if raw.get("success") is False or "error" in raw:
            raise FeedError(str(raw.get("error") or raw.get("message"))[:200])
        base = raw.get("base")
        if base != self.fetched_base:
            raise FeedError(f"Expected base {self.fetched_base}, got {base}")
        usd_to = raw.get("rates") or {}
        usd_gbp = to_decimal(usd_to.get(self.base))
        if usd_gbp is None or usd_gbp <= 0:
            raise FeedError(f"No usable USD/{self.base} rate in the response")
        gbp_to: dict[str, Decimal] = {self.fetched_base: Decimal(1) / usd_gbp}
        for code, value in usd_to.items():
            rate = to_decimal(value)
            if rate is not None and rate > 0 and code != self.base:
                gbp_to[code] = rate / usd_gbp
        rates = {code: rate.quantize(RATE_PLACES) for code, rate in gbp_to.items()}
        return self.records(self.base, parse_freaks_date(str(raw["date"])), rates)


def parse_freaks_date(value: str) -> datetime:
    """CurrencyFreaks dates look like '2026-11-25 12:00:00+00'."""
    value = re.sub(r"([+-]\d{2})$", r"\1:00", value.strip())
    parsed = datetime.fromisoformat(value)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
