"""Wise quotes from Wise's public, unauthenticated quote API (T10).

    POST https://api.wise.com/v3/quotes  {"sourceCurrency", "targetCurrency", "sourceAmount"}

Wise documents this endpoint for showing prices without an account. Each corridor is
quoted at two amounts. Wise charges a flat fee plus a percentage, so the two fees give
``fee_flat`` and ``fee_pct`` exactly (within rounding) and the engine can price any
amount. The rate is the quote's ``rate`` (Wise converts at the mid-market rate).

The price used is a bank-transfer pay-in to a bank account, Wise's standard low-cost
option. Routes Wise has switched off (for example sends to Ghana) are skipped and listed
in the run's ``details["unavailable"]``; they are not failures.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from django.utils.dateparse import parse_datetime

from apps.ingestion.base import RecordRejected
from apps.ingestion.http import FeedError, post_json
from apps.ingestion.models import IngestionRun
from apps.ingestion.registry import register
from apps.reference.models import Corridor

from .ingestion import ProviderQuoteAdapter, QuoteRecord

URL = "https://api.wise.com/v3/quotes"
LOW, HIGH = Decimal(200), Decimal(2000)  # sending-currency amounts quoted per corridor
PAY_IN = "BANK_TRANSFER"
PAUSE = 0.2  # seconds between requests, to stay well clear of rate limits
FEE_PLACES = Decimal("0.0001")
PCT_PLACES = Decimal("0.00000001")
FEE_TOLERANCE = Decimal("0.05")  # how far the fitted fee may miss a quoted fee


@dataclass(frozen=True)
class Priced:
    """One Wise quote for one amount, reduced to what we use."""

    amount: Decimal
    fee: Decimal
    target_amount: Decimal
    rate: Decimal
    created: datetime
    delivery: datetime | None


@dataclass(frozen=True)
class CorridorQuotes:
    send_country: str
    receive_country: str
    send_currency: str
    receive_currency: str
    low: Priced
    high: Priced


@register
class WiseQuotes(ProviderQuoteAdapter[list[CorridorQuotes]]):
    source = "wise"
    provider_slug = "wise"

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.unavailable: list[str] = []

    def fetch(self) -> list[CorridorQuotes]:
        self.unavailable = []
        corridors = Corridor.objects.filter(providers__slug=self.provider_slug, is_active=True)
        quoted: list[CorridorQuotes] = []
        errors: list[str] = []
        for corridor in corridors.order_by("send_country_id", "receive_country_id"):
            send, receive = corridor.send_currency_id, corridor.receive_currency_id
            label = f"{corridor.send_country_id}->{corridor.receive_country_id}"
            try:
                low = self._quote(send, receive, LOW)
                high = self._quote(send, receive, HIGH)
            except Unavailable as exc:
                self.unavailable.append(f"{label}: {exc}")
                continue
            except FeedError as exc:  # TransientError propagates: the whole fetch is retried
                errors.append(f"{label}: {exc}")
                continue
            quoted.append(
                CorridorQuotes(
                    corridor.send_country_id, corridor.receive_country_id, send, receive, low, high
                )
            )
        if errors and not quoted:
            raise FeedError("; ".join(errors)[:500])
        self.unavailable.extend(errors)
        return quoted

    def _quote(self, send: str, receive: str, amount: Decimal) -> Priced:
        self._sleep(PAUSE)
        raw = post_json(
            URL,
            {"sourceCurrency": send, "targetCurrency": receive, "sourceAmount": float(amount)},
        )
        return parse_quote(raw, amount)

    def normalize(self, raw: list[CorridorQuotes]) -> Sequence[QuoteRecord]:
        records = []
        for q in raw:
            flat, pct = fit_fees(q.low, q.high)
            delivery = q.high.delivery
            records.append(
                QuoteRecord(
                    send_country=q.send_country,
                    receive_country=q.receive_country,
                    observed_at=q.high.created,
                    fx_rate=q.high.rate,
                    fee_flat=flat,
                    fee_pct=pct,
                    transfer_time=(
                        max(delivery - q.high.created, timedelta(0)) if delivery else None
                    ),
                    raw={
                        "pay_in": PAY_IN,
                        "quotes": [
                            {
                                "amount": str(p.amount),
                                "fee": str(p.fee),
                                "target_amount": str(p.target_amount),
                                "rate": str(p.rate),
                            }
                            for p in (q.low, q.high)
                        ],
                    },
                )
            )
        return records

    def validate(self, record: QuoteRecord) -> None:
        super().validate(record)
        # The fitted schedule must reproduce both fees Wise quoted.
        for quoted in record.raw["quotes"]:
            amount, fee = Decimal(quoted["amount"]), Decimal(quoted["fee"])
            fitted = record.fee_flat + amount * record.fee_pct
            if abs(fitted - fee) > FEE_TOLERANCE:
                raise RecordRejected(
                    f"Fee model {record.fee_flat} + {record.fee_pct:%} misses the quoted "
                    f"fee {fee} at {amount}"
                )

    def store(self, records: Sequence[QuoteRecord], run: IngestionRun) -> int:
        if self.unavailable:
            run.details["unavailable"] = self.unavailable
        return super().store(records, run)


class Unavailable(Exception):  # noqa: N818 - a route state, not an error
    """Wise does not offer this route right now."""


def parse_quote(raw: Any, amount: Decimal) -> Priced:
    if not isinstance(raw, dict) or "rate" not in raw:
        raise FeedError("Unexpected quote response")
    options = [
        o
        for o in raw.get("paymentOptions") or []
        if o.get("payIn") == PAY_IN and o.get("payOut") == raw.get("payOut")
    ]
    if not options:
        raise Unavailable(f"no {PAY_IN} pay-in option")
    option = options[0]
    if option.get("disabled"):
        reason = (option.get("disabledReason") or {}).get("message") or "disabled"
        raise Unavailable(str(reason)[:120])
    created = parse_datetime(str(raw.get("createdTime") or ""))
    if created is None or created.tzinfo is None:
        raise FeedError("Quote has no timezone-aware createdTime")
    delivery = parse_datetime(str(option.get("estimatedDelivery") or ""))
    try:
        return Priced(
            amount=amount,
            fee=Decimal(str(option["fee"]["total"])),
            target_amount=Decimal(str(option["targetAmount"])),
            rate=Decimal(str(raw["rate"])),
            created=created,
            delivery=delivery if delivery is not None and delivery.tzinfo else None,
        )
    except (KeyError, TypeError, ArithmeticError) as exc:
        raise FeedError(f"Malformed quote: {exc!r}"[:200]) from None


def fit_fees(low: Priced, high: Priced) -> tuple[Decimal, Decimal]:
    """Solve fee = flat + pct * amount through the two quotes (never negative)."""
    pct = (high.fee - low.fee) / (high.amount - low.amount)
    flat = low.fee - pct * low.amount
    if pct < 0:  # fee falls with amount: treat it as flat
        pct, flat = Decimal(0), high.fee
    elif flat < 0:  # purely proportional
        pct, flat = high.fee / high.amount, Decimal(0)
    return flat.quantize(FEE_PLACES), pct.quantize(PCT_PLACES)
