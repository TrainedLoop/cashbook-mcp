"""Keep fx_rates covering the foreign currencies in the store."""

import asyncio
import logging
from collections.abc import Callable
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from cashbook_mcp.analysis.filters import today_in
from cashbook_mcp.fx.ptax import CURRENCIES, PtaxClient, RateError
from cashbook_mcp.store.db import Database
from cashbook_mcp.store.sync import Syncer, _utc_naive

log = logging.getLogger("cashbook-mcp")
# Days read before the first date needed, so a weekend or holiday finds the rate before it.
_MARGIN = timedelta(days=10)


class RateKeeper:
    def __init__(
        self, db: Database, client: PtaxClient, *, tz: ZoneInfo, now: Callable[[], datetime]
    ) -> None:
        self._db = db
        self._client = client
        self._tz = tz
        self._now = now
        self._lock = asyncio.Lock()
        # Per currency: the first date asked for and the day of the last successful request.
        self._asked: dict[str, tuple[date, date]] = {}

    async def refresh(self, extra: dict[str, date] | None = None) -> bool:
        """Read the missing rates, at most once a day per currency; True when all are in place.
        `extra` adds {currency: first date} about to be stored. A failure keeps the stored rates."""
        async with self._lock:
            today = today_in(self._tz, self._now())
            ok = True
            fetched: list[list] = []
            needs = await asyncio.to_thread(self._needs, extra or {})
            for currency, (first, stored_from, stored_to) in sorted(needs.items()):
                asked = self._asked.get(currency)
                if asked and asked[0] <= first and asked[1] == today:
                    continue
                # Read again from the last stored day; from the start when older dates are missing.
                known = asked is not None and asked[0] <= first
                complete = stored_from is not None and (known or stored_from <= first + _MARGIN)
                start = stored_to if complete else first
                try:
                    rates = await self._client.closing_rates(currency, start, today)
                except RateError as e:
                    log.warning("%s currency=%s", e, currency)
                    ok = False
                    continue
                self._asked[currency] = (first, today)
                fetched += [[currency, day, rate] for day, rate in rates.items()]
            if fetched:
                await asyncio.to_thread(self._store, fetched)
            return ok

    def _needs(self, extra: dict[str, date]) -> dict[str, tuple[date, date | None, date | None]]:
        """{currency: (first date to cover, first stored rate, last stored rate)}."""
        cur = self._db.read()
        try:
            first = dict(
                cur.execute(
                    "SELECT currency, min(day) FROM ("
                    "SELECT currency, date AS day FROM v_transactions "
                    "UNION ALL SELECT currency, day FROM balance_snapshots "
                    "UNION ALL SELECT currency, day FROM investment_snapshots "
                    "UNION ALL SELECT currency, first_seen_at::DATE FROM v_loans) GROUP BY currency"
                ).fetchall()
            )
            stored = {
                c: (a, b)
                for c, a, b in cur.execute(
                    "SELECT currency, min(day), max(day) FROM fx_rates GROUP BY currency"
                ).fetchall()
            }
        finally:
            cur.close()
        for currency, day in extra.items():
            first[currency] = min(day, first.get(currency, day))
        return {
            c: (day - _MARGIN, *stored.get(c, (None, None))) for c, day in first.items() if c in CURRENCIES
        }

    def _store(self, rows: list[list]) -> None:
        with self._db.write() as cur:
            before = cur.execute("SELECT count(*) FROM fx_rates").fetchone()[0]
            cur.executemany(
                "INSERT OR REPLACE INTO fx_rates (currency, day, rate) VALUES (?, ?, ?)", rows
            )
            if cur.execute("SELECT count(*) FROM fx_rates").fetchone()[0] != before:
                # New rates can make a conversion recognizable.
                Syncer._reclassify(cur, _utc_naive(self._now()))
