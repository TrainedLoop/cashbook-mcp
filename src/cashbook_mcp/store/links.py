"""Links between the two sides of a transfer the amounts alone cannot pair, mostly conversions."""

from datetime import datetime
from decimal import Decimal

from cashbook_mcp.fx.links import MAX_DAYS, Candidate, Rates, deviation, effective_rate
from cashbook_mcp.models import Account, Transaction
from cashbook_mcp.store.db import Database
from cashbook_mcp.store.reclassify import _change_stamp, _naive_utc
from cashbook_mcp.store.rejected import Rejected
from cashbook_mcp.store.sync import (
    Syncer,
    active_links,
    insert_link,
    link_candidates,
    live_rows,
    load_rates,
)

# A looser bound than any suggestion: past it the ids are more likely wrong than the rate bad.
LINK_TOLERANCE = Decimal("0.10")
MAX_LIST_LIMIT = 100
_CENT = Decimal("0.01")
_RATE = Decimal("0.0001")


def _official(out: Transaction, inn: Transaction, rates: Rates) -> Decimal | None:
    """The official counterpart of effective_rate, on the day the money left."""
    a, b = rates.at(out.currency, out.date), rates.at(inn.currency, out.date)
    if a is None or b is None:
        return None
    return b if out.currency == "BRL" and inn.currency != "BRL" else a / b


def _side(t: Transaction) -> dict:
    return {
        "id": t.id, "date": t.date, "amount": t.amount, "currency": t.currency, "alias": t.alias,
        "description": t.description,
    }  # fmt: skip


def link_transfer(db: Database, out_id: str, in_id: str, *, now: datetime) -> dict:
    created = _naive_utc(now)
    with db.write() as cur:
        by_id = {t.id: t for t in live_rows(cur, Transaction, "transactions") if t.id in (out_id, in_id)}
        if out_id not in by_id or in_id not in by_id:
            raise Rejected("unknown_ids", "both ids must be live transactions; nothing was changed")
        out, inn = by_id[out_id], by_id[in_id]
        bank = {a.id for a in live_rows(cur, Account, "accounts") if a.type == "BANK"}
        if out.amount >= 0 or inn.amount <= 0:
            raise Rejected("bad_sides", "out_id must be money out and in_id money in")
        if out.account_id == inn.account_id or not {out.account_id, inn.account_id} <= bank:
            raise Rejected("bad_accounts", "the two sides must be in two different bank accounts")
        if abs((inn.date - out.date).days) > MAX_DAYS:
            raise Rejected("too_far_apart", f"the two sides must be at most {MAX_DAYS} days apart")
        linked = {i: link for link, *sides in active_links(cur) for i in sides}
        if taken := {i: linked[i] for i in (out_id, in_id) if i in linked}:
            raise Rejected("already_linked", "undo the existing link first", links=taken)
        for t in (out, inn):
            if t.kind_reason.startswith("manual:") and t.kind != "internal_transfer":
                raise Rejected(
                    "manual_kind", "the owner set this transaction's kind; undo that reclassification first",
                    transaction_id=t.id, kind=t.kind, change_id=t.kind_reason.removeprefix("manual:"),
                )  # fmt: skip
        rates = load_rates(cur)
        off = deviation(out, inn, rates)
        if off is not None and off > LINK_TOLERANCE:
            raise Rejected(
                "rate_mismatch",
                "the amounts are more than 10% away from the official rate: these are probably not the two "
                "sides of one transfer",
                implied_rate=effective_rate(out, inn).quantize(_RATE),
                official_rate=_official(out, inn, rates).quantize(_RATE),
            )
        stamp = _change_stamp(cur, created)
        link_id = insert_link(cur, out, inn, "manual", created)
        Syncer._reclassify(cur, stamp)
    return {"link_id": link_id, "out": _side(out), "in": _side(inn), **_rates(out, inn, rates)}


def _rates(out: Transaction, inn: Transaction, rates: Rates) -> dict:
    official = _official(out, inn, rates)
    return {
        "effective_rate": effective_rate(out, inn).quantize(_RATE),
        "official_rate": official.quantize(_RATE) if official is not None else None,
    }


def undo_link(db: Database, link_id: str, *, now: datetime) -> dict:
    when = _naive_utc(now)
    with db.write() as cur:
        row = cur.execute("SELECT undone_at FROM transfer_links WHERE link_id = ?", [link_id]).fetchone()
        if row is None:
            raise Rejected("unknown_link", "no such link_id")
        if row[0] is not None:
            raise Rejected("already_undone", "this link was already undone")
        cur.execute("UPDATE transfer_links SET undone_at = ? WHERE link_id = ?", [when, link_id])
        Syncer._reclassify(cur, _change_stamp(cur, when))
    return {"link_id": link_id, "undone": True}


def list_links(db: Database, limit: int = 20) -> list[dict]:
    """Links, newest first. fx_result is in BRL: what arrived minus what left, both at the official
    rate of their day; null without a rate or when a side was removed."""
    limit = max(1, min(int(limit), MAX_LIST_LIMIT))
    names = (
        "link_id", "method", "created_at", "undone_at", "effective_rate", "out_id", "in_id", "out_alias",
        "in_alias", "out_date", "in_date", "out_amount", "out_currency", "in_amount", "in_currency", "fx_result",
    )  # fmt: skip
    cur = db.read()
    try:
        rows = cur.execute(
            "SELECT l.link_id, l.method, l.created_at, l.undone_at, l.effective_rate, l.out_id, l.in_id, "
            "l.out_alias, l.in_alias, o.date, i.date, o.amount, o.currency, i.amount, i.currency, "
            "o.amount_brl + i.amount_brl "
            "FROM transfer_links l LEFT JOIN v_flows o ON o.id = l.out_id LEFT JOIN v_flows i ON i.id = l.in_id "
            "ORDER BY l.created_at DESC, l.rowid DESC LIMIT ?",
            [limit],
        ).fetchall()
    finally:
        cur.close()
    return [dict(zip(names, r, strict=True)) for r in rows]


def suggestions(db: Database) -> list[Candidate]:
    """Pairs that may be conversions but were not clear enough to link."""
    cur = db.read()
    try:
        return link_candidates(
            cur, live_rows(cur, Transaction, "transactions"), live_rows(cur, Account, "accounts")
        )
    finally:
        cur.close()


def suggestion_row(c: Candidate) -> dict:
    return {
        "out": _side(c.out), "in": _side(c.inn), "days_apart": c.days,
        "implied_rate": effective_rate(c.out, c.inn).quantize(_RATE),
        "off_official_by": f"{(c.deviation * 100).quantize(_CENT)}%",
    }  # fmt: skip
