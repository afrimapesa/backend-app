"""Mid-market rate lookups: which stored rate counts for a pair (strategy doc §3.1).

* Pairs with a USD, EUR or GBP base come from that base's feed only: USD/xxx from Open
  Exchange Rates, EUR/xxx from ExchangeRate-API, GBP/xxx from CurrencyFreaks.
* Every other pair (CAD/NGN, NGN/KES, NGN/USD, ...) is a cross rate through USD:
  base/quote = 1/(USD/base) x (USD/quote), with USD/USD = 1.
* If the EUR or GBP feed has no fresh rate, the USD cross rate is used instead, so a
  missing key or plan limit never blanks the comparison.

Manual entries, imported history and preview sample rows count alongside the feed for
those three bases.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal

from django.conf import settings

from .models import FxMidRate

# How old a mid-market rate may be and still be used as the reference: FX_MID_MAX_AGE
# (30 minutes by default; raise it when the feed plan only refreshes hourly).
PIVOT = "USD"

Source = FxMidRate.Source
BASE_FEEDS: dict[str, str] = {
    "USD": Source.OPEN_EXCHANGE_RATES,
    "EUR": Source.EXCHANGE_RATE_API,
    "GBP": Source.CURRENCY_FREAKS,
}
ANY_FEED_SOURCES = (Source.MANUAL, Source.IMPORT, Source.SAMPLE)


def direct_sources(base: str) -> tuple[str, ...] | None:
    """Sources whose ``base``/xxx rows are used directly, or None: always cross via USD."""
    feed = BASE_FEEDS.get(base)
    return None if feed is None else (feed, *ANY_FEED_SOURCES)


@dataclass(frozen=True)
class MidRate:
    rate: Decimal
    observed_at: datetime  # the older observation, for a cross rate
    sample: bool  # any input came from preview sample data


def latest_mid(
    base: str, quote: str, *, at: datetime, max_age: timedelta | None = None
) -> MidRate | None:
    """Mid-market rate for 1 ``base`` in ``quote`` as of ``at``, or None if no fresh rate."""
    if base == quote:
        return MidRate(Decimal(1), at, sample=False)
    if max_age is None:
        max_age = settings.FX_MID_MAX_AGE
    sources = direct_sources(base)
    if sources is not None:
        direct = _latest(base, quote, at, max_age, sources)
        if direct is not None or base == PIVOT:
            return direct
    # Cross rate: base/quote = (USD/quote) / (USD/base).
    usd_base = _usd_leg(base, at, max_age)
    usd_quote = _usd_leg(quote, at, max_age)
    if usd_base is None or usd_quote is None:
        return None
    return MidRate(
        rate=usd_quote.rate / usd_base.rate,
        observed_at=min(usd_base.observed_at, usd_quote.observed_at),
        sample=usd_base.sample or usd_quote.sample,
    )


def latest_mid_rate(
    base: str, quote: str, *, at: datetime, max_age: timedelta | None = None
) -> Decimal | None:
    """Just the rate from :func:`latest_mid`."""
    mid = latest_mid(base, quote, at=at, max_age=max_age)
    return mid.rate if mid else None


def _usd_leg(code: str, at: datetime, max_age: timedelta) -> MidRate | None:
    if code == PIVOT:
        return MidRate(Decimal(1), at, sample=False)
    return _latest(PIVOT, code, at, max_age, direct_sources(PIVOT) or ())


def _latest(
    base: str, quote: str, at: datetime, max_age: timedelta, sources: tuple[str, ...]
) -> MidRate | None:
    row = (
        FxMidRate.objects.filter(
            base_id=base,
            quote_id=quote,
            source__in=sources,
            observed_at__lte=at,
            observed_at__gte=at - max_age,
        )
        .order_by("-observed_at")
        .values_list("rate", "observed_at", "source")
        .first()
    )
    if row is None:
        return None
    rate, observed_at, source = row
    return MidRate(rate, observed_at, sample=source == Source.SAMPLE)
