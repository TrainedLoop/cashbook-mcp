"""Fill manual accounts from statements the agent reads: preview, commit, undo.

The server receives rows, never files. A preview checks them and stores nothing; committing it
stores exactly what was previewed. A statement with its balances must add up to the cent, which is
what catches a misread amount or a skipped line. Statements overlap, so rows already stored are
recognized by the statement's own id, else by counting rows of the same date and amount. The
description is never part of the match: an agent may write the same line differently each time.
"""

import re
import secrets
import threading
from collections import Counter, defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo

from cashbook_mcp.analysis.filters import today_in
from cashbook_mcp.classify import CATEGORY_KINDS
from cashbook_mcp.content import apply_text_policy, prepare_text
from cashbook_mcp.models import Transaction
from cashbook_mcp.store.db import Database
from cashbook_mcp.store.reclassify import (
    _change_stamp,
    _day_bounds,
    _naive_utc,
    _valid_categories,
)
from cashbook_mcp.store.rejected import Rejected
from cashbook_mcp.store.sync import Syncer, manual_account_id

MAX_ROWS = 500
MAX_ROWS_PER_DAY = 5000
MAX_PREVIEWS = 10
PREVIEW_TTL = timedelta(minutes=30)
MAX_PROBLEMS = 20
MAX_LIST_LIMIT = 100
MAX_LISTED_IDS = 20
_MAX_AMOUNT = Decimal(10) ** 12
_CENT = Decimal("0.01")
_ZERO = Decimal("0.00")
_EXTERNAL_ID = re.compile(r"[\w.:/+=#-]{1,100}", re.ASCII)


@dataclass(frozen=True, slots=True)
class Row:
    date: date
    amount: Decimal
    description: str
    external_id: str | None = None
    counterpart_name: str | None = None
    category: str | None = None


@dataclass(frozen=True)
class Statement:
    alias: str
    period_from: date
    period_to: date
    opening: Decimal | None
    closing: Decimal | None
    rows: tuple[Row, ...]

    @property
    def verified(self) -> bool:
        return self.opening is not None


@dataclass
class Plan:
    """What a commit would do, computed against the store."""

    account_id: str
    currency: str
    known: dict[int, str] = field(default_factory=dict)  # row index -> stored transaction id
    warnings: list[dict] = field(default_factory=list)


def _money(value: object) -> Decimal | None:
    """An amount with at most two decimals, or None."""
    try:
        amount = Decimal(str(value))
    except InvalidOperation:
        return None
    if not amount.is_finite() or abs(amount) >= _MAX_AMOUNT or amount != amount.quantize(_CENT):
        return None
    return amount.quantize(_CENT)


def _categories(cur) -> dict[str, str]:
    """{lowercase: spelling}: the reclassification list plus the ones that decide a kind."""
    valid = _valid_categories(cur)
    for name in CATEGORY_KINDS:
        valid.setdefault(name, name.capitalize())
    return valid


def _account(cur, alias: str) -> tuple[str, str]:
    """(account id, currency) of a manual connection."""
    row = cur.execute("SELECT source FROM connections WHERE alias = ?", [alias]).fetchone()
    if row is None or row[0] != "manual":
        manual = [
            r[0]
            for r in cur.execute(
                "SELECT alias FROM connections WHERE source = 'manual' ORDER BY alias"
            ).fetchall()
        ]
        raise Rejected(
            "not_manual",
            "only manual accounts, created by the owner in /admin, take imports",
            manual_accounts=manual,
        )
    account_id = manual_account_id(alias)
    return account_id, cur.execute("SELECT currency FROM accounts WHERE id = ?", [account_id]).fetchone()[0]


def _statement(
    cur, alias: str, period_from: date, period_to: date, opening: object, closing: object,
    rows: list[dict], today: date,
) -> Statement:  # fmt: skip
    """The validated statement; every problem of the rows is reported at once."""
    if period_from > period_to:
        raise Rejected("bad_period", "period_from must not be after period_to")
    if period_to > today:
        raise Rejected("bad_period", "period_to must not be in the future", today=today)
    if not rows and opening is None:
        raise Rejected("empty", "an import without rows needs the opening and closing balances")
    if len(rows) > MAX_ROWS:
        raise Rejected(
            "too_many", f"at most {MAX_ROWS} rows per import, got {len(rows)}; split the period", limit=MAX_ROWS
        )
    if (opening is None) != (closing is None):
        raise Rejected("balances_incomplete", "give both opening_balance and closing_balance, or neither")
    balances = [None if v is None else _money(v) for v in (opening, closing)]
    if opening is not None and None in balances:
        raise Rejected("bad_balance", "balances must be numbers with at most two decimals")

    valid = _categories(cur)
    problems: list[dict] = []
    clean: list[Row] = []
    seen: set[str] = set()
    for i, r in enumerate(rows):
        faults = []
        amount = _money(r["amount"])
        if amount is None:
            faults.append("amount must be a number with at most two decimals")
        elif amount == 0:
            faults.append("amount is zero: leave the row out")
        if not period_from <= r["date"] <= period_to:
            faults.append("date is outside the period")
        if not (description := prepare_text(r["description"])):
            faults.append("description is empty")
        external_id = (r.get("external_id") or "").strip() or None
        if external_id is not None and not _EXTERNAL_ID.fullmatch(external_id):
            faults.append("external_id must be up to 100 letters, digits or . : / + = # _ -")
        elif external_id in seen:
            faults.append("external_id repeats in this statement")
        elif external_id is not None:
            seen.add(external_id)
        category = (r.get("category") or "").strip() or None
        if category is not None and (category := valid.get(category.lower())) is None:
            faults.append("unknown category: use one of valid_categories, or none")
        if faults:
            problems += [{"row": i, "problem": f} for f in faults]
            continue
        clean.append(
            Row(r["date"], amount, description, external_id, prepare_text(r.get("counterpart_name")), category)
        )
    if problems:
        details: dict = {"problems": problems[:MAX_PROBLEMS], "problem_count": len(problems)}
        if any("category" in p["problem"] for p in problems):
            details["valid_categories"] = sorted(valid.values())
        raise Rejected("bad_rows", "some rows are not valid; nothing was stored", **details)

    opening_d, closing_d = balances
    if opening_d is not None:
        total = opening_d + sum((r.amount for r in clean), _ZERO)
        if total != closing_d:
            raise Rejected(
                "does_not_add_up",
                "opening_balance plus the rows must equal closing_balance: an amount or a sign is wrong, or "
                "a line is missing or repeated; read the statement again",
                opening_balance=opening_d, rows_total=total - opening_d, expected_closing=total,
                closing_balance=closing_d, difference=closing_d - total,
            )  # fmt: skip
    return Statement(alias, period_from, period_to, opening_d, closing_d, tuple(clean))


def _stored_rows(cur, account_id: str, start: date, end: date) -> list[tuple[str, date, Decimal, set[str]]]:
    """Live rows of the account in the period, each with the statement ids it was seen under."""
    rows = cur.execute(
        "SELECT id, date, amount FROM v_transactions WHERE account_id = ? AND date BETWEEN ? AND ? "
        "ORDER BY date, id",
        [account_id, start, end],
    ).fetchall()
    ids: dict[str, set[str]] = defaultdict(set)
    for tid, external_id in cur.execute(
        "SELECT transaction_id, external_id FROM import_items WHERE external_id IS NOT NULL AND alias = "
        "(SELECT alias FROM accounts WHERE id = ?)",
        [account_id],
    ).fetchall():
        ids[tid].add(external_id)
    return [(tid, d, amount, ids.get(tid, set())) for tid, d, amount in rows]


def _match(statement: Statement, stored: list[tuple[str, date, Decimal, set[str]]]) -> dict[int, str]:
    """{row index: stored transaction id} of the rows the store already has."""
    known: dict[int, str] = {}
    used: set[str] = set()
    by_external = {e: s for s in stored for e in s[3]}
    for i, row in enumerate(statement.rows):
        hit = by_external.get(row.external_id) if row.external_id else None
        if hit is None:
            continue
        if (hit[1], hit[2]) != (row.date, row.amount):
            raise Rejected(
                "external_id_conflict",
                "a stored transaction has the same external_id with another date or amount",
                row=i, transaction_id=hit[0], stored_date=hit[1], stored_amount=hit[2],
            )  # fmt: skip
        known[i] = hit[0]
        used.add(hit[0])
    # The rest matches by count. Two different statement ids are two different transactions, so a
    # row with an id only takes stored rows without one; those are tried first.
    pool: dict[tuple[date, Decimal], list[tuple[str, bool]]] = defaultdict(list)
    for tid, d, amount, externals in stored:
        if tid not in used:
            pool[d, amount].append((tid, bool(externals)))
    for with_id in (True, False):
        for i, row in enumerate(statement.rows):
            if i in known or bool(row.external_id) != with_id:
                continue
            options = pool[row.date, row.amount]
            hit = next((o for o in options if not o[1]), None)
            if hit is None and not with_id and options:
                hit = options[0]
            if hit is not None:
                options.remove(hit)
                known[i] = hit[0]
    return known


def _balance_at_end_of(cur, account_id: str, day: date) -> Decimal | None:
    """The balance after `day`: the last snapshot on or before it plus the rows since, else the first
    one after it minus the rows between. None without snapshots."""
    before = cur.execute(
        "SELECT day, balance FROM balance_snapshots WHERE account_id = ? AND day <= ? ORDER BY day DESC LIMIT 1",
        [account_id, day],
    ).fetchone()
    after = before or cur.execute(
        "SELECT day, balance FROM balance_snapshots WHERE account_id = ? AND day > ? ORDER BY day LIMIT 1",
        [account_id, day],
    ).fetchone()
    if after is None:
        return None
    known_day, balance = after
    moved = cur.execute(
        "SELECT coalesce(sum(amount), 0) FROM v_transactions WHERE account_id = ? AND date > ? AND date <= ?",
        [account_id, min(day, known_day), max(day, known_day)],
    ).fetchone()[0]
    return balance + moved if before else balance - moved


def _plan(cur, statement: Statement) -> Plan:
    account_id, currency = _account(cur, statement.alias)
    stored = _stored_rows(cur, account_id, statement.period_from, statement.period_to)
    plan = Plan(account_id, currency, _match(statement, stored))
    extra = [s for s in stored if s[0] not in set(plan.known.values())]
    if extra:
        plan.warnings.append({
            "code": "stored_rows_not_in_statement",
            "message": "the store has transactions in this period that the statement does not list; one of "
            "the two is incomplete or an amount changed",
            "count": len(extra), "transaction_ids": [s[0] for s in extra[:MAX_LISTED_IDS]],
        })  # fmt: skip
    if statement.opening is not None:
        eve = statement.period_from - timedelta(days=1)
        first = cur.execute(
            "SELECT min(day) FROM balance_snapshots WHERE account_id = ?", [account_id]
        ).fetchone()[0]
        if first is not None and first <= eve:
            what, day, given = "opening_balance", eve, statement.opening
        else:  # an older statement: check that it ends where the stored history starts
            what, day, given = "closing_balance", statement.period_to, statement.closing
        expected = (
            _balance_at_end_of(cur, account_id, day)
            if first is not None and (first <= eve or first >= statement.period_to)
            else None
        )
        if expected is not None and expected != given:
            plan.warnings.append({
                "code": "balance_gap",
                "message": f"{what} differs from the stored balance on {day}: a period may be missing between "
                "this statement and the stored ones",
                "stored_balance": expected, "given": given, "difference": given - expected,
            })  # fmt: skip
    else:
        plan.warnings.append({
            "code": "unverified",
            "message": "without opening and closing balances the rows cannot be checked: a misread or "
            "skipped line would go unnoticed",
        })  # fmt: skip
    return plan


@dataclass
class _Pending:
    statement: Statement
    known: dict[int, str]
    created: datetime


class Importer:
    """Previews live in memory only: a restart drops them, and the agent previews again."""

    def __init__(
        self, db: Database, *, tz: ZoneInfo, now: Callable[[], datetime], tool_names: frozenset[str]
    ) -> None:
        self._db = db
        self._tz = tz
        self._now = now
        self._tool_names = tool_names
        self._pending: dict[str, _Pending] = {}
        self._lock = threading.Lock()

    def _now_utc(self) -> datetime:
        return _naive_utc(self._now())

    def _drop_expired(self) -> None:
        limit = self._now_utc() - PREVIEW_TTL
        self._pending = {k: p for k, p in self._pending.items() if p.created > limit}

    def preview(
        self, alias: str, period_from: date, period_to: date, opening_balance: object,
        closing_balance: object, rows: list[dict],
    ) -> dict:  # fmt: skip
        today = today_in(self._tz, self._now())
        cur = self._db.read()
        try:
            _account(cur, alias)
            statement = _statement(
                cur, alias, period_from, period_to, opening_balance, closing_balance, rows, today
            )
            plan = _plan(cur, statement)
        finally:
            cur.close()
        created = self._now_utc()
        preview_id = secrets.token_urlsafe(9)
        with self._lock:
            self._drop_expired()
            while len(self._pending) >= MAX_PREVIEWS:
                self._pending.pop(next(iter(self._pending)))
            self._pending[preview_id] = _Pending(statement, plan.known, created)
        shown = [self._transaction(r, "", plan, alias) for r in statement.rows]
        new = [i for i in range(len(shown)) if i not in plan.known]
        amounts = [shown[i].amount for i in new]
        return {
            "preview_id": preview_id,
            "expires_at": created + PREVIEW_TTL,
            "alias": alias,
            "currency": plan.currency,
            "period_from": period_from,
            "period_to": period_to,
            "opening_balance": statement.opening,
            "closing_balance": statement.closing,
            "verified": statement.verified,
            "new_count": len(new),
            "new_in": sum((a for a in amounts if a > 0), _ZERO),
            "new_out": -sum((a for a in amounts if a < 0), _ZERO),
            "new_rows": [
                {
                    "row": i, "date": shown[i].date, "amount": shown[i].amount,
                    "description": shown[i].description,
                    **({"counterpart_name": shown[i].counterpart_name} if shown[i].counterpart_name else {}),
                    **({"category": shown[i].pluggy_category} if shown[i].pluggy_category else {}),
                }
                for i in new
            ],
            "already_stored": [{"row": i, "transaction_id": plan.known[i]} for i in sorted(plan.known)],
            "warnings": plan.warnings,
        }  # fmt: skip

    def statement_need(self, preview_id: str) -> tuple[str, date] | None:
        """(currency, first date) a pending preview will need rates for."""
        with self._lock:
            pending = self._pending.get(preview_id)
        if pending is None:
            return None
        cur = self._db.read()
        try:
            _, currency = _account(cur, pending.statement.alias)
        except Rejected:
            return None
        finally:
            cur.close()
        return currency, pending.statement.period_from

    def _transaction(self, row: Row, tid: str, plan: Plan, alias: str) -> Transaction:
        return apply_text_policy(
            Transaction(
                id=tid, alias=alias, account_id=plan.account_id, date=row.date, amount=row.amount,
                currency=plan.currency, original_amount=None, original_currency=None,
                description=row.description, counterpart_name=row.counterpart_name,
                counterpart_tax_id=None, counterpart_account_number=None, merchant_name=None,
                pluggy_category=row.category, bill_id=None,
            ),
            self._tool_names,
        )  # fmt: skip

    def commit(self, preview_id: str) -> dict:
        with self._lock:
            self._drop_expired()
            pending = self._pending.pop(preview_id, None)
        if pending is None:
            raise Rejected(
                "unknown_preview", "no such preview: it expired, was already committed, or the server restarted"
            )
        statement, now = pending.statement, self._now_utc()
        import_id = secrets.token_urlsafe(9)
        with self._db.write() as cur:
            plan = _plan(cur, statement)
            if plan.known != pending.known:
                raise Rejected(
                    "store_changed", "the stored transactions changed since the preview; preview the import again"
                )
            new = [i for i in range(len(statement.rows)) if i not in plan.known]
            if not new and not statement.verified:
                raise Rejected("nothing_new", "every row is already stored; nothing was changed")
            start, end = _day_bounds(self._now(), self._tz)
            used = cur.execute(
                "SELECT coalesce(sum(rows_new), 0) FROM imports WHERE created_at >= ? AND created_at < ?",
                [start, end],
            ).fetchone()[0]
            if used + len(new) > MAX_ROWS_PER_DAY:
                raise Rejected(
                    "daily_cap", f"daily limit of {MAX_ROWS_PER_DAY} imported rows would be exceeded",
                    cap=MAX_ROWS_PER_DAY, used=int(used), requested=len(new),
                )  # fmt: skip
            stamp = _change_stamp(cur, now)
            ids = dict(plan.known) | {i: f"manual-{secrets.token_urlsafe(12)}" for i in new}
            Syncer._upsert(
                cur, "transactions",
                [self._transaction(statement.rows[i], ids[i], plan, statement.alias) for i in new], stamp,
            )  # fmt: skip
            cur.execute(
                "INSERT INTO imports (import_id, alias, account_id, created_at, period_from, period_to, "
                "opening_balance, closing_balance, verified, rows_new, rows_known) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [import_id, statement.alias, plan.account_id, now, statement.period_from, statement.period_to,
                 statement.opening, statement.closing, statement.verified, len(new), len(plan.known)],
            )  # fmt: skip
            if ids:
                cur.executemany(
                    "INSERT INTO import_items (import_id, alias, transaction_id, external_id) VALUES (?, ?, ?, ?)",
                    [[import_id, statement.alias, ids[i], statement.rows[i].external_id] for i in sorted(ids)],
                )
            balance = _rebuild(cur, statement.alias, plan.account_id, now)
            Syncer._reclassify(cur, stamp)
            summary = _outcome(cur, [ids[i] for i in new])
        return {
            "import_id": import_id,
            "alias": statement.alias,
            "currency": plan.currency,
            "stored": len(new),
            "already_stored": len(plan.known),
            "verified": statement.verified,
            "balance": balance,
            **summary,
            "warnings": plan.warnings,
        }

    def undo(self, import_id: str) -> dict:
        now = self._now_utc()
        with self._db.write() as cur:
            row = cur.execute(
                "SELECT alias, account_id, undone_at FROM imports WHERE import_id = ?", [import_id]
            ).fetchone()
            if row is None:
                raise Rejected("unknown_import", "no such import_id")
            alias, account_id, undone_at = row
            if undone_at is not None:
                raise Rejected("already_undone", "this import was already undone")
            stamp = _change_stamp(cur, now)
            cur.execute("UPDATE imports SET undone_at = ? WHERE import_id = ?", [now, import_id])
            covered = cur.execute(
                "SELECT count(*) FROM import_items WHERE import_id = ?", [import_id]
            ).fetchone()[0]
            removed = cur.execute(
                "UPDATE transactions SET removed_at = ?, changed_at = ? WHERE removed_at IS NULL "
                "AND id IN (SELECT transaction_id FROM import_items WHERE import_id = ?) "
                "AND id NOT IN (SELECT i.transaction_id FROM import_items i "
                "JOIN imports m ON m.import_id = i.import_id WHERE m.undone_at IS NULL)",
                [now, stamp, import_id],
            ).fetchone()[0]
            balance = _rebuild(cur, alias, account_id, now)
            Syncer._reclassify(cur, stamp)
        return {"import_id": import_id, "removed": removed, "kept": covered - removed, "balance": balance}


def _rebuild(cur, alias: str, account_id: str, now: datetime) -> Decimal | None:
    """Recompute the account's daily balances from its standing imports; returns the current one
    (None when no statement gave a balance). The newest import wins where two disagree."""
    cur.execute("DELETE FROM balance_snapshots WHERE account_id = ?", [account_id])
    imports = cur.execute(
        "SELECT import_id, period_from, period_to, opening_balance, closing_balance FROM imports "
        "WHERE alias = ? AND undone_at IS NULL ORDER BY created_at, rowid",
        [alias],
    ).fetchall()
    days: dict[date, Decimal] = {}
    for import_id, period_from, period_to, opening, closing in imports:
        if opening is None:
            continue
        balance = opening
        days.setdefault(period_from - timedelta(days=1), opening)
        for day, moved in cur.execute(
            "SELECT t.date, sum(t.amount) FROM import_items i JOIN transactions t ON t.id = i.transaction_id "
            "WHERE i.import_id = ? GROUP BY t.date ORDER BY t.date",
            [import_id],
        ).fetchall():
            balance += moved
            days[day] = balance
        days[period_to] = closing
    currency = cur.execute("SELECT currency FROM accounts WHERE id = ?", [account_id]).fetchone()[0]

    def store(rows: dict[date, Decimal]) -> None:
        if rows:
            cur.executemany(
                "INSERT OR REPLACE INTO balance_snapshots (day, account_id, alias, balance, currency) "
                "VALUES (?, ?, ?, ?, ?)",
                [[d, account_id, alias, b, currency] for d, b in rows.items()],
            )

    store(days)
    imported_to = max((i[2] for i in imports), default=None)
    current = None
    if days:
        # Periods without balances count from the last known one.
        ends = {i[2] for i in imports if i[3] is None and i[2] not in days and i[2] > min(days)}
        store({d: _balance_at_end_of(cur, account_id, d) for d in ends})
        current = _balance_at_end_of(cur, account_id, imported_to)
    shown = current
    if shown is None:
        shown = cur.execute(
            "SELECT coalesce(sum(amount), 0) FROM v_transactions WHERE account_id = ?", [account_id]
        ).fetchone()[0]
    cur.execute("UPDATE accounts SET balance = ?, last_seen_at = ? WHERE id = ?", [shown, now, account_id])
    cur.execute("UPDATE connections SET imported_to = ? WHERE alias = ?", [imported_to, alias])
    return current


def _outcome(cur, ids: list[str]) -> dict:
    """How the new rows were classified, and the conversions linked among them."""
    if not ids:
        return {"kinds": {}, "linked": []}
    marks = ", ".join("?" for _ in ids)
    rows = cur.execute(f"SELECT id, kind, kind_reason FROM transactions WHERE id IN ({marks})", ids).fetchall()
    return {
        "kinds": dict(sorted(Counter(r[1] for r in rows).items())),
        "linked": [
            {"transaction_id": r[0], "linked_to": r[2].removeprefix("linked:")}
            for r in rows if (r[2] or "").startswith("linked:")
        ],
    }  # fmt: skip


def list_imports(db: Database, alias: str | None = None, limit: int = 20) -> list[dict]:
    limit = max(1, min(int(limit), MAX_LIST_LIMIT))
    names = (
        "import_id", "alias", "created_at", "period_from", "period_to", "opening_balance", "closing_balance",
        "verified", "rows_new", "rows_known", "undone_at",
    )  # fmt: skip
    cur = db.read()
    try:
        rows = cur.execute(
            f"SELECT {', '.join(names)} FROM imports WHERE ? IS NULL OR alias = ? "
            "ORDER BY created_at DESC, rowid DESC LIMIT ?",
            [alias, alias, limit],
        ).fetchall()
    finally:
        cur.close()
    return [dict(zip(names, r, strict=True)) for r in rows]
