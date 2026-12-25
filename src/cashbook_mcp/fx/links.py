"""Find the two sides of a currency conversion between own accounts. Pure.

A clear pair is linked without asking, as equal transfers between own accounts already are. Anything
less clear is only suggested, because a payment abroad and an unrelated receipt can look alike.
"""

import re
from bisect import bisect_right
from collections import Counter
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal

from cashbook_mcp.models import Account, Transaction

BASE = "BRL"
AUTO_DAYS, AUTO_TOLERANCE = 5, Decimal("0.03")
MAX_DAYS, MAX_TOLERANCE = 10, Decimal("0.05")
# Kinds and reasons that say nothing firm about the other side, so a link may replace them.
_OPEN_REASONS = ("sign", "investment_account", "counterpart_is_owner_tax_id")
_OPEN_CATEGORIES = ("transfer", "same person transfer")


class Rates:
    """BRL per unit: the rate of a day, else the last one before it."""

    def __init__(self, rows: Iterable[tuple[str, date, Decimal]]) -> None:
        self._days: dict[str, list[date]] = {}
        self._rates: dict[str, list[Decimal]] = {}
        for currency, day, rate in sorted(rows):
            self._days.setdefault(currency, []).append(day)
            self._rates.setdefault(currency, []).append(rate)

    def at(self, currency: str, day: date) -> Decimal | None:
        if currency == BASE:
            return Decimal(1)
        i = bisect_right(self._days.get(currency, []), day)
        return self._rates[currency][i - 1] if i else None

    def latest(self, currency: str) -> tuple[date, Decimal] | None:
        days = self._days.get(currency)
        return (days[-1], self._rates[currency][-1]) if days else None


@dataclass(frozen=True, slots=True)
class Candidate:
    out: Transaction
    inn: Transaction
    days: int
    deviation: Decimal  # how far the implied rate is from the official one, as a fraction
    clear: bool


def effective_rate(out: Transaction, inn: Transaction) -> Decimal:
    """BRL per foreign unit; between two foreign currencies, units received per unit sent."""
    sent, received = abs(out.amount), abs(inn.amount)
    return sent / received if out.currency == BASE and inn.currency != BASE else received / sent


def deviation(out: Transaction, inn: Transaction, rates: Rates) -> Decimal | None:
    """|value received / value sent - 1| at the official rates of the day the money left."""
    out_rate, in_rate = rates.at(out.currency, out.date), rates.at(inn.currency, out.date)
    if out_rate is None or in_rate is None:
        return None
    return abs(inn.amount * in_rate / (abs(out.amount) * out_rate) - 1)


def _open(t: Transaction) -> bool:
    """Classified by a fallback or as a transfer to nobody in particular; never a manual kind."""
    if t.kind_reason in _OPEN_REASONS:
        return True
    category = (t.pluggy_category or "").strip().lower()
    return t.kind_reason.startswith("pluggy_category:") and category.startswith(_OPEN_CATEGORIES)


def _other_person(t: Transaction) -> bool:
    """The bank names a person who is not the owner: a conversion never goes through one."""
    digits = re.sub(r"\D", "", t.counterpart_tax_id or "")
    return len(digits) == 11 and t.kind_reason != "counterpart_is_owner_tax_id"


def candidates(
    transactions: Iterable[Transaction],
    accounts: Iterable[Account],
    roles: Mapping[str, str],
    rates: Rates,
    refused: Collection[tuple[str, str]],
) -> list[Candidate]:
    """Every plausible pair of already classified transactions, best first. `refused` holds the
    (out id, in id) pairs whose link was undone."""
    bank = {a.id for a in accounts if a.type == "BANK"}
    free = [t for t in transactions if t.account_id in bank and t.amount and _open(t)]
    foreign = [t for t in free if t.currency != BASE]
    if not foreign:
        return []
    by_day: dict[date, list[Transaction]] = {}
    for t in free:
        by_day.setdefault(t.date, []).append(t)
    pairs: dict[tuple[str, str], tuple[Transaction, Transaction]] = {}
    for f in foreign:
        # Money that left arrives later; money that arrived left before.
        step = 1 if f.amount < 0 else -1
        near = (f.date + timedelta(days=step * n) for n in range(MAX_DAYS + 1))
        for t in (t for day in near for t in by_day.get(day, ())):
            if t.currency == f.currency or t.account_id == f.account_id or (t.amount > 0) == (f.amount > 0):
                continue
            out, inn = (f, t) if f.amount < 0 else (t, f)
            pairs[out.id, inn.id] = (out, inn)
    found = []
    for key, (out, inn) in pairs.items():
        off = deviation(out, inn, rates)
        if key in refused or off is None or off > MAX_TOLERANCE:
            continue
        found.append((out, inn, (inn.date - out.date).days, off))
    # A side that also fits another pair in the short window is ambiguous.
    fits = Counter(i for out, inn, days, _ in found if days <= AUTO_DAYS for i in (out.id, inn.id))
    result = [
        Candidate(
            out, inn, days, off,
            clear=days <= AUTO_DAYS and off <= AUTO_TOLERANCE
            and fits[out.id] == 1 and fits[inn.id] == 1
            and roles.get(out.alias) == roles.get(inn.alias)
            and not _other_person(out) and not _other_person(inn),
        )
        for out, inn, days, off in found
    ]  # fmt: skip
    return sorted(result, key=lambda c: (not c.clear, c.days, c.deviation, c.out.id, c.inn.id))
