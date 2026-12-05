"""Fill past days of mid-market rates from Open Exchange Rates' historical data.

    python manage.py backfill_fx_history              # the last 90 days (90 requests)
    python manage.py backfill_fx_history --days 30
    python manage.py backfill_fx_history --dry-run    # list the days, call nothing

One request per day: the end-of-day USD rates for every currency in the reference table,
stored as source "openexchangerates" (the same as the live feed). Days that already have
Open Exchange Rates data are skipped, so running it again costs no extra requests.
Needs OPEN_EXCHANGE_RATES_APP_ID and a plan that includes historical data.
"""

from __future__ import annotations

import time
import urllib.parse
from datetime import UTC, date, datetime, timedelta

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from apps.fx.feeds import to_decimal
from apps.fx.models import FxMidRate
from apps.ingestion.base import TransientError
from apps.ingestion.http import FeedError, get_json
from apps.ingestion.models import IngestionRun
from apps.reference.models import Currency

URL = "https://openexchangerates.org/api/historical/{day}.json"
SOURCE = FxMidRate.Source.OPEN_EXCHANGE_RATES
MAX_DAYS = 366
ATTEMPTS = 3


class Command(BaseCommand):
    help = "Backfill daily mid-market rates from Open Exchange Rates' historical endpoint."

    def add_arguments(self, parser):
        parser.add_argument("--days", type=int, default=90, help="How many past days (max 366).")
        parser.add_argument(
            "--dry-run", action="store_true", help="Show which days would be fetched."
        )

    def handle(self, *args, days: int, dry_run: bool, **options):
        if not 1 <= days <= MAX_DAYS:
            raise CommandError(f"--days must be between 1 and {MAX_DAYS}")
        key = settings.OPEN_EXCHANGE_RATES_APP_ID
        if not key and not dry_run:
            raise CommandError("OPEN_EXCHANGE_RATES_APP_ID is not set")

        today = timezone.now().astimezone(UTC).date()
        wanted = [today - timedelta(days=n) for n in range(days, 0, -1)]  # oldest first
        have = set(
            FxMidRate.objects.filter(
                source=SOURCE, base_id="USD", observed_at__date__in=wanted
            ).dates("observed_at", "day")
        )
        todo = [d for d in wanted if d not in have]
        self.stdout.write(
            f"{len(wanted)} days from {wanted[0]} to {wanted[-1]}: "
            f"{len(have)} already stored, {len(todo)} to fetch ({len(todo)} requests)."
        )
        if dry_run or not todo:
            self.stdout.write("Dry run: nothing fetched." if dry_run else "Nothing to do.")
            return

        codes = sorted(Currency.objects.exclude(code="USD").values_list("code", flat=True))
        run = IngestionRun.objects.create(source="openexchangerates_backfill")
        stored = fetched = 0
        try:
            for n, day in enumerate(todo, start=1):
                rows = self._fetch_day(day, key, codes)
                fetched += len(rows)
                with transaction.atomic():
                    FxMidRate.objects.bulk_create(rows, ignore_conflicts=True)
                stored += len(rows)
                if n % 10 == 0 or n == len(todo):
                    self.stdout.write(f"  {n}/{len(todo)} days ({day})")
        except (FeedError, TransientError) as exc:
            run.status = IngestionRun.Status.FAILED
            run.error = f"{type(exc).__name__}: {exc}"
            raise CommandError(
                f"Stopped at {day}: {exc}. Days already fetched are kept; run it again to "
                "continue. A 403 'not_allowed' means the plan has no historical data."
            ) from exc
        else:
            run.status = IngestionRun.Status.SUCCESS
        finally:
            run.records_fetched = fetched
            run.records_stored = stored
            run.finished_at = timezone.now()
            run.save()

        self.stdout.write(
            self.style.SUCCESS(f"Stored {stored} rates for {len(todo)} days ({len(codes)} pairs).")
        )

    def _fetch_day(self, day: date, key: str, codes: list[str]) -> list[FxMidRate]:
        query = urllib.parse.urlencode({"app_id": key, "symbols": ",".join(codes)})
        url = f"{URL.format(day=day.isoformat())}?{query}"
        for attempt in range(1, ATTEMPTS + 1):
            try:
                raw = get_json(url)
                break
            except TransientError:
                if attempt == ATTEMPTS:
                    raise
                time.sleep(2**attempt)
        if raw.get("error"):
            raise FeedError(str(raw.get("description") or raw.get("message"))[:200])
        if raw.get("base", "USD") != "USD":
            raise FeedError(f"Expected base USD, got {raw.get('base')}")
        # The historical timestamp is the day's last update; keep it on that UTC day.
        observed_at = datetime.fromtimestamp(int(raw["timestamp"]), tz=UTC)
        if observed_at.date() != day:
            observed_at = datetime.combine(day, datetime.max.time(), tzinfo=UTC).replace(
                microsecond=0
            )
        rates = raw.get("rates") or {}
        rows = []
        for code in codes:
            rate = to_decimal(rates.get(code)) if code in rates else None
            if rate is not None and rate > 0:
                rows.append(
                    FxMidRate(
                        base_id="USD",
                        quote_id=code,
                        rate=rate,
                        observed_at=observed_at,
                        source=SOURCE,
                    )
                )
        return rows
