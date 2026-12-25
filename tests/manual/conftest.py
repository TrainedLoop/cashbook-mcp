"""A company with a BRL account synced from its bank and a USD account filled by imports."""

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal as D
from zoneinfo import ZoneInfo

import pytest

from cashbook_mcp.store.db import Database
from cashbook_mcp.store.imports import Importer
from cashbook_mcp.store.sync import Syncer

KEY = "ab" * 32
TZ = ZoneInfo("America/Sao_Paulo")
SEEN = datetime(2026, 1, 1)


class World:
    def __init__(self, path):
        self.clock = datetime(2026, 3, 31, 15, 0, tzinfo=UTC)
        self.db = Database.open(path, KEY)
        self.syncer = Syncer(
            self.db, None, history_months=12, tz=TZ, now=self.now, tool_names=frozenset({"commit_import"})
        )
        self.importer = Importer(self.db, tz=TZ, now=self.now, tool_names=frozenset({"commit_import"}))
        with self.db.write() as cur:
            for alias, role in (("company", "business"), ("me", "personal")):
                cur.execute(
                    "INSERT INTO connections (alias, item_id, connector_name, created_at, status, role, "
                    "last_updated_at, last_synced_at) VALUES (?, ?, 'Bank', ?, 'UPDATED', ?, ?, ?)",
                    [alias, f"item-{alias}", SEEN, role, SEEN, SEEN],
                )
                cur.execute(
                    "INSERT INTO accounts (id, alias, item_id, type, subtype, name, balance, currency, "
                    "first_seen_at, last_seen_at) VALUES (?, ?, 'i', 'BANK', 'CHECKING_ACCOUNT', 'Checking', "
                    "1000, 'BRL', ?, ?)",
                    [f"{alias}-brl", alias, SEEN, SEEN],
                )
        self.syncer.add_manual("global", "Global account", "USD", "business")

    def now(self):
        return self.clock

    def tick(self, **kw):
        self.clock += timedelta(**(kw or {"minutes": 1}))

    def rates(self, rates: dict[str, str], currency="USD"):
        with self.db.write() as cur:
            cur.executemany(
                "INSERT OR REPLACE INTO fx_rates VALUES (?, ?, ?)",
                [[currency, date.fromisoformat(d), D(r)] for d, r in rates.items()],
            )

    def bank(self, tid, day, amount, *, account="company-brl", category=None, tax_id=None):
        """A row synced from a bank, classified as after a load."""
        with self.db.write() as cur:
            cur.execute(
                "INSERT INTO transactions (id, alias, account_id, date, amount, currency, description, "
                "pluggy_category, counterpart_tax_id, kind, kind_reason, first_seen_at, last_seen_at, changed_at) "
                "VALUES (?, ?, ?, ?, ?, 'BRL', 'row', ?, ?, 'other', '', ?, ?, ?)",
                [tid, account.removesuffix("-brl"), account, day, D(amount), category, tax_id, SEEN, SEEN, SEEN],
            )
            self.syncer._reclassify(cur, self.clock.replace(tzinfo=None))

    def preview(self, rows, opening=None, closing=None, period=("2026-03-01", "2026-03-31"), alias="global"):
        rows = [
            {"date": date.fromisoformat(r[0]), "amount": D(r[1]), "description": r[2] if len(r) > 2 else "line",
             "external_id": r[3] if len(r) > 3 else None}
            if isinstance(r, tuple) else r
            for r in rows
        ]  # fmt: skip
        return self.importer.preview(
            alias, date.fromisoformat(period[0]), date.fromisoformat(period[1]), opening, closing, rows
        )

    def load(self, *args, **kw):
        out = self.importer.commit(self.preview(*args, **kw)["preview_id"])
        self.tick()
        return out

    def q(self, sql, params=None):
        cur = self.db.read()
        try:
            return cur.execute(sql, params or []).fetchall()
        finally:
            cur.close()

    def tx(self, amount):
        """(id, kind, reason) of the live row with this amount."""
        rows = self.q("SELECT id, kind, kind_reason FROM v_transactions WHERE amount = ?", [D(amount)])
        assert len(rows) == 1, rows
        return rows[0]


@pytest.fixture
def world(tmp_path):
    w = World(tmp_path / "w.duckdb")
    yield w
    w.db.close()
