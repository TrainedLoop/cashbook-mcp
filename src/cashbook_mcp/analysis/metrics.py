"""Scopes over v_flows and the totals every aggregation shares. Totals are in BRL."""

from datetime import date
from decimal import Decimal
from typing import Literal

from cashbook_mcp.store.db import Database

Scope = Literal["personal", "business", "consolidated"]
SCOPES: tuple[Scope, ...] = ("personal", "business", "consolidated")

# Flows reported next to the totals, not as spending.
APART_FLOWS: dict[Scope, tuple[str, ...]] = {
    "personal": ("from_business", "to_business"),
    "business": ("to_personal", "from_personal"),
    "consolidated": (),
}
# Result key of each apart flow (owner draws and contributions read better).
APART_KEYS = {
    "from_business": "from_business",
    "to_business": "to_business",
    "to_personal": "owner_draws",
    "from_personal": "owner_contributions",
}
_ZERO = Decimal("0.00")
# Foreign rows are counted apart, except movements that never were spending or income.
_NOT_COUNTED_FOREIGN = ("internal_transfer", "card_bill_payment", "investment", "one_off")


def scope_clause(scope: Scope) -> tuple[str, list]:
    """Row filter for a scope: ("role = ?", [role]) or ("", []) for consolidated."""
    if scope in ("personal", "business"):
        return "role = ?", [scope]
    if scope == "consolidated":
        return "", []
    raise ValueError(f"unsupported scope: {scope}")


def metric_exprs(scope: Scope) -> dict[str, str]:
    """Aggregate SQL per result key, over the scope's v_flows rows (fixed fragments)."""
    scope_clause(scope)  # validates
    if scope == "personal":
        # Owner draws received count as income, and are also reported apart.
        income = (
            "sum(CASE WHEN flow = 'income' THEN income_amount "
            "WHEN flow = 'from_business' THEN amount_brl ELSE 0 END)"
        )
    else:
        income = "sum(income_amount)"
    exprs = {
        "income": income,
        "refunds": "sum(CASE WHEN flow = 'refund' THEN -spend_amount ELSE 0 END)",
        "spending": "sum(spend_amount)",
    }
    # Manual one_off rows: real money kept out of spending and income, reported apart.
    exprs["one_off_out"] = "sum(CASE WHEN flow = 'one_off' AND amount < 0 THEN -amount_brl ELSE 0 END)"
    exprs["one_off_in"] = "sum(CASE WHEN flow = 'one_off' AND amount > 0 THEN amount_brl ELSE 0 END)"
    for flow in APART_FLOWS[scope]:
        exprs[APART_KEYS[flow]] = f"sum(CASE WHEN flow = '{flow}' THEN abs(amount_brl) ELSE 0 END)"
    return exprs


def metric_flows(scope: Scope) -> tuple[str, ...]:
    """Flows that contribute to the scope's metrics (others only add empty periods)."""
    scope_clause(scope)  # validates
    return ("income", "spending", "refund", "one_off", *APART_FLOWS[scope])


def count_foreign(
    cur, where: str, params: list, side: Literal["in", "out"] | None = None
) -> int:
    """Foreign-currency rows without a rate matching `where` (scope included) left out of the sums; `side` keeps only outflows or inflows."""
    marks = ", ".join("?" * len(_NOT_COUNTED_FOREIGN))
    joiner = f"{where} AND" if where else "WHERE"
    sql = f"SELECT count(*) FROM v_flows {joiner} flow = 'foreign' AND kind NOT IN ({marks})"
    if side == "out":
        sql += " AND amount < 0"
    elif side == "in":
        sql += " AND amount > 0"
    return cur.execute(sql, [*params, *_NOT_COUNTED_FOREIGN]).fetchone()[0]


def order_currencies(currencies) -> list[str]:
    return sorted(currencies, key=lambda c: (c != "BRL", c))


def by_currency(
    cur, where: str, params: list, scope: Scope, keys: tuple[str, ...] = ()
) -> dict[tuple, dict]:
    """Per group of `keys` (fixed SQL fragments), income and spending split by currency:
    {"income_by_currency": {"BRL": {"amount"}, "USD": {"amount", "brl"}}, "spending_by_currency": ...}.
    Each split is only there when a currency other than BRL is part of it."""
    income = "('income', 'from_business')" if scope == "personal" else "('income')"
    joiner = f"{where} AND" if where else "WHERE"
    select = "".join(f"{k}, " for k in keys)
    group = ", ".join(str(i + 1) for i in range(len(keys) + 1))
    rows = cur.execute(
        f"SELECT {select}currency, "
        f"coalesce(sum(amount) FILTER (WHERE flow IN {income}), 0), "
        f"coalesce(sum(amount_brl) FILTER (WHERE flow IN {income}), 0), "
        "coalesce(sum(-amount) FILTER (WHERE flow IN ('spending', 'refund')), 0), "
        "coalesce(sum(spend_amount), 0) "
        f"FROM v_flows {joiner} flow IN ('income', 'from_business', 'spending', 'refund') GROUP BY {group}",
        params,
    ).fetchall()
    found: dict[tuple, dict[str, dict[str, tuple]]] = {}
    for row in rows:
        currency, in_own, in_brl, out_own, out_brl = row[len(keys) :]
        splits = found.setdefault(tuple(row[: len(keys)]), {"income_by_currency": {}, "spending_by_currency": {}})
        for name, own, brl in (
            ("income_by_currency", in_own, in_brl), ("spending_by_currency", out_own, out_brl),
        ):  # fmt: skip
            if own or brl:
                splits[name][currency] = (own, brl)
    return {
        key: {
            name: {
                c: {"amount": str(split[c][0])} | ({} if c == "BRL" else {"brl": str(split[c][1])})
                for c in order_currencies(split)
            }
            for name, split in splits.items()
            if set(split) - {"BRL"}
        }
        for key, splits in found.items()
    }


def fx_result(cur, date_from: date, date_to: date, scope: Scope) -> Decimal | None:
    """BRL gained or lost on the scope's linked transfers sent in the period: what arrived minus what
    left, each at the official rate of its day (so spread and fees are a loss). None without any."""
    clause, params = scope_clause(scope)
    value = cur.execute(
        "SELECT sum(o.amount_brl + i.amount_brl) FROM transfer_links l "
        "JOIN v_flows o ON o.id = l.out_id JOIN v_flows i ON i.id = l.in_id "
        "WHERE l.undone_at IS NULL AND o.kind = 'internal_transfer' AND i.kind = 'internal_transfer' "
        "AND o.date BETWEEN ? AND ?" + (f" AND o.{clause}" if clause else ""),
        [date_from, date_to, *params],
    ).fetchone()[0]
    return None if value is None else Decimal(value).quantize(_ZERO)


def latest_rates(cur, currencies) -> dict[str, dict]:
    """{"USD": {"rate", "as_of"}} for the currencies that have a stored rate."""
    rows = cur.execute(
        "SELECT currency, max_by(rate, day), max(day) FROM fx_rates GROUP BY currency ORDER BY currency"
    ).fetchall()
    return {c: {"rate": str(rate), "as_of": day.isoformat()} for c, rate, day in rows if c in currencies}


def split_currencies(*splits: dict) -> set[str]:
    """Currencies other than BRL named in by_currency() results."""
    return {c for s in splits for split in s.values() for c in split} - {"BRL"}


def totals(
    db: Database, date_from: date, date_to: date, scope: Scope = "personal", *, base_only: bool = False
) -> dict:
    """The scope's totals in BRL, plus how much came from each currency when there is more than BRL.
    base_only leaves out rows in other currencies."""
    exprs = metric_exprs(scope)
    clause, cparams = scope_clause(scope)
    where = "WHERE date >= ? AND date <= ?" + (f" AND {clause}" if clause else "")
    if base_only:
        where += " AND currency = 'BRL'"
    params = [date_from, date_to, *cparams]
    sql = f"SELECT {', '.join(f'coalesce({e}, 0)' for e in exprs.values())} FROM v_flows {where}"
    cur = db.read()
    try:
        row = cur.execute(sql, params).fetchone()
        foreign = count_foreign(cur, where, params)
        split = by_currency(cur, where, params, scope).get((), {})
        gained = None if base_only else fx_result(cur, date_from, date_to, scope)
    finally:
        cur.close()
    result = dict(zip(exprs, row, strict=True))
    result["net"] = result["income"] - result["spending"]
    result = {k: Decimal(v).quantize(_ZERO) for k, v in result.items()}
    result["excluded_foreign"] = foreign
    result |= split
    if gained is not None:
        result["fx_result"] = gained
    return result
