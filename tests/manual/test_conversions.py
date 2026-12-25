from datetime import date
from decimal import Decimal as D

import pytest

from cashbook_mcp.analysis.forecast import cash_forecast
from cashbook_mcp.analysis.listing import list_accounts, list_connections
from cashbook_mcp.analysis.metrics import totals
from cashbook_mcp.analysis.networth import net_worth
from cashbook_mcp.analysis.overview import finance_overview
from cashbook_mcp.analysis.recurring import find_recurring
from cashbook_mcp.analysis.review import review_classification
from cashbook_mcp.analysis.summarize import TxFilters, cash_flow, summarize_transactions
from cashbook_mcp.store.links import link_transfer, list_links, undo_link
from cashbook_mcp.store.reclassify import reclassify
from cashbook_mcp.store.reclassify import undo as undo_reclassify
from cashbook_mcp.store.rejected import Rejected

TODAY = date(2026, 3, 31)
RATES = {"2026-02-27": "5.50", "2026-03-02": "5.60", "2026-03-10": "5.70", "2026-03-31": "5.80"}
MARCH = (date(2026, 3, 1), TODAY)


@pytest.fixture
def paid(world):
    """A client pays 1,000 USD on the 2nd; it is converted on the 10th and 5,650 BRL arrives on the 11th."""
    world.rates(RATES)
    world.bank("brl-client", date(2026, 3, 3), "10000.00")
    world.bank("arrival", date(2026, 3, 11), "5650.00")
    world.load([("2026-03-02", "1000.00", "Client Inc"), ("2026-03-10", "-1000.00", "Conversion")], "200", "200")
    return world


def review(world, **kw):
    return review_classification(world.db, scope="business", min_amount=D(500), **kw)


def test_the_client_payment_counts_once(paid):
    assert paid.tx("5650.00")[1:] == ("internal_transfer", f"linked:{paid.tx('-1000.00')[0]}")
    assert paid.tx("-1000.00")[1:] == ("internal_transfer", "linked:arrival")
    t = totals(paid.db, *MARCH, "business")
    assert (t["income"], t["spending"], t["excluded_foreign"]) == (D("15600.00"), D("0.00"), 0)
    assert t["income_by_currency"] == {
        "BRL": {"amount": "10000.00"}, "USD": {"amount": "1000.00", "brl": "5600.00"},
    }  # fmt: skip
    assert "spending_by_currency" not in t
    # 1,000 USD were worth 5,700 on the day; 5,650 arrived.
    assert t["fx_result"] == D("-50.00")


def test_order_of_arrival_does_not_matter(world):
    world.rates(RATES)
    world.load([("2026-03-10", "-1000.00")])
    assert world.tx("-1000.00")[1] == "purchase"
    world.bank("arrival", date(2026, 3, 11), "5650.00")
    assert world.tx("-1000.00")[1] == "internal_transfer"


def test_tools_split_the_totals(paid):
    flow = cash_flow(paid.db, *MARCH, scope="business")
    assert flow["totals"]["income"] == "15600.00" and flow["fx_result"] == "-50.00"
    assert flow["periods"][0]["income_by_currency"] == flow["totals"]["income_by_currency"]
    assert flow["fx_rates"] == {"USD": {"rate": "5.800000", "as_of": "2026-03-31"}}
    groups = summarize_transactions(
        paid.db, TxFilters(*MARCH, direction="in"), "currency", today=TODAY, scope="business"
    )["groups"]
    assert {g["key"]: g["total"] for g in groups} == {"BRL": "10000.00", "USD": "5600.00"}
    raw = summarize_transactions(
        paid.db, TxFilters(*MARCH, kinds=["internal_transfer"], exclude_internal=False), "kind",
        today=TODAY, scope="business",
    )  # fmt: skip
    assert raw["groups"][0]["total"] == "-50.00" and "excluded_foreign" not in raw
    business = finance_overview(paid.db, TODAY)["business"]
    assert business["income_by_currency"]["USD"]["brl"] == "5600.00" and business["fx_result"] == "-50.00"


def test_balances_use_the_rate_of_each_day(paid):
    out = net_worth(
        paid.db, TODAY, scope="business", date_from=date(2026, 2, 28), date_to=TODAY, granularity="month"
    )
    assert [(p["date"], p["net"]) for p in out["points"]] == [("2026-02-28", "1100.00"), ("2026-03-31", "1160.00")]
    assert out["points"][-1]["by_currency"] == {"USD": {"amount": "200.00", "brl": "1160.00"}}
    account = next(a for a in list_accounts(paid.db) if a["alias"] == "global")
    assert (account["balance"], account["balance_brl"]) == ("200.00", "1160.00")
    assert (account["balance_as_of"], account["balance_verified"]) == ("2026-03-31", True)
    assert "balance_as_of" not in next(a for a in list_accounts(paid.db) if a["alias"] == "company")
    listed = next(c for c in list_connections(paid.db) if c["alias"] == "global")
    assert (listed["source"], listed["imported_to"], listed["hint"]) == ("manual", "2026-03-31", None)


def test_manual_accounts_do_not_age_the_bank_data(paid):
    overview = finance_overview(paid.db, TODAY)
    assert overview["data_freshness"]["last_updated"] == "2026-01-01T00:00:00+00:00"
    assert overview["connections_with_problems"] == []


def test_without_rates_foreign_rows_are_counted_apart(world):
    world.load([("2026-03-02", "1000.00")], "0", "1000")
    t = totals(world.db, *MARCH, "business")
    assert (t["income"], t["excluded_foreign"]) == (D("0.00"), 1)
    assert "income_by_currency" not in t and "fx_result" not in t
    assert net_worth(world.db, TODAY, scope="business")["excluded_foreign"] == 1


def test_forecast_and_recurring_never_mix_currencies(world):
    world.rates({"2025-12-01": "5.00"})
    months = [("2025-12", "2025-12-31"), ("2026-01", "2026-01-31"), ("2026-02", "2026-02-28"), ("2026-03", "2026-03-31")]
    for i, (m, end) in enumerate(months):
        world.load([(f"{m}-05", "1000.00", "Client Inc")], str(1000 * i), str(1000 * (i + 1)), period=(f"{m}-01", end))
    [found] = find_recurring(world.db, TODAY)
    assert (found["typical_amount"], found["currency"]) == ("1000.00", "USD")
    out = cash_forecast(world.db, TODAY, scope="business", days=30)
    assert out["events"] == [] and D(out["typical_monthly_inflow"]) == 0
    assert D(out["start_balance"]) == D("1000.00")  # the BRL account alone


@pytest.mark.parametrize(
    ("day", "amount", "why"),
    [
        (date(2026, 3, 11), "5450.00", "4.4% off"),
        (date(2026, 3, 17), "5650.00", "seven days"),
    ],
)
def test_unclear_pairs_are_suggested(world, day, amount, why):
    world.rates(RATES)
    world.bank("arrival", day, amount)
    world.load([("2026-03-10", "-1000.00", "Conversion")])
    assert world.tx("-1000.00")[1] == "purchase", why
    [pair] = review(world)["possible_conversions"]
    assert (pair["out"]["id"], pair["in"]["id"]) == (world.tx("-1000.00")[0], "arrival")
    out = link_transfer(world.db, pair["out"]["id"], "arrival", now=world.now())
    assert out["official_rate"] == D("5.7000")
    assert world.tx(amount)[1] == "internal_transfer"
    assert "possible_conversions" not in review(world)


@pytest.mark.parametrize(
    ("day", "amount", "kw"),
    [
        (date(2026, 3, 9), "5650.00", {}),  # arrived before it left
        (date(2026, 3, 21), "5650.00", {}),  # eleven days
        (date(2026, 3, 11), "5300.00", {}),  # 7% off
        (date(2026, 3, 11), "-5650.00", {}),  # both out
    ],
)
def test_other_rows_are_neither_linked_nor_suggested(world, day, amount, kw):
    world.rates(RATES)
    world.bank("other", day, amount, **kw)
    world.load([("2026-03-10", "-1000.00")])
    assert world.tx("-1000.00")[1] == "purchase"
    assert "possible_conversions" not in review(world)


def test_two_possible_arrivals_are_a_question(world):
    world.rates(RATES)
    world.bank("a", date(2026, 3, 11), "5650.00")
    world.bank("b", date(2026, 3, 12), "5700.00")
    world.load([("2026-03-10", "-1000.00")])
    assert world.tx("-1000.00")[1] == "purchase"
    assert {p["in"]["id"] for p in review(world)["possible_conversions"]} == {"a", "b"}


def test_another_role_or_another_person_is_a_question(world):
    world.rates(RATES)
    world.bank("mine", date(2026, 3, 11), "5650.00", account="me-brl")
    world.load([("2026-03-10", "-1000.00")])
    assert world.tx("5650.00")[1] == "income"
    link_transfer(world.db, world.tx("-1000.00")[0], "mine", now=world.now())
    # Money taken out of the company, in either scope.
    assert totals(world.db, *MARCH, "business")["owner_draws"] == D("5700.00")
    assert totals(world.db, *MARCH)["from_business"] == D("5650.00")


def test_a_named_person_is_never_linked_automatically(world):
    world.rates(RATES)
    world.bank("pix", date(2026, 3, 11), "5650.00", tax_id="529.982.247-25")
    world.load([("2026-03-10", "-1000.00")])
    assert world.tx("5650.00")[1] == "income"
    assert len(review(world)["possible_conversions"]) == 1


def test_an_undone_link_stays_undone(paid):
    [link] = list_links(paid.db)
    assert (link["method"], link["effective_rate"], link["fx_result"]) == ("auto", D("5.650000"), D("-50.00"))
    undo_link(paid.db, link["link_id"], now=paid.now())
    assert (paid.tx("5650.00")[1], paid.tx("-1000.00")[1]) == ("income", "purchase")
    paid.bank("later", date(2026, 3, 20), "1.00")  # any later load classifies again
    assert paid.tx("5650.00")[1] == "income"
    with pytest.raises(Rejected) as e:
        undo_link(paid.db, link["link_id"], now=paid.now())
    assert e.value.code == "already_undone"
    paid.tick()
    link_transfer(paid.db, paid.tx("-1000.00")[0], "arrival", now=paid.now())
    assert paid.tx("5650.00")[1] == "internal_transfer"


def test_a_manual_kind_breaks_the_link_until_it_is_undone(paid):
    out = reclassify(
        paid.db, ["arrival"], "income", None, now=paid.now(), tz=paid.syncer._tz, daily_cap=10
    )
    assert (paid.tx("5650.00")[1], paid.tx("-1000.00")[1]) == ("income", "purchase")
    assert totals(paid.db, *MARCH, "business").get("fx_result") is None
    undo_reclassify(paid.db, out["change_id"], now=paid.now())
    assert paid.tx("-1000.00")[1] == "internal_transfer"


def test_undoing_the_import_frees_the_other_side(paid):
    [(import_id,)] = paid.q("SELECT import_id FROM imports")
    paid.importer.undo(import_id)
    assert paid.tx("5650.00")[1] == "income"
    paid.tick()
    paid.load([("2026-03-10", "-1000.00")])
    assert paid.tx("5650.00")[1] == "internal_transfer"


async def test_disconnecting_one_side_deletes_the_link(paid):
    await paid.syncer.disconnect("global")
    assert paid.q("SELECT count(*) FROM transfer_links") == [(0,)]
    assert paid.tx("5650.00")[1] == "income"


def test_link_transfer_refusals(paid):
    out_id = paid.tx("-1000.00")[0]
    paid.bank("low", date(2026, 3, 11), "4000.00")
    paid.bank("late", date(2026, 3, 25), "5700.00")
    paid.load([("2026-03-12", "-900.00")])
    free = paid.tx("-900.00")[0]

    def code(a, b):
        with pytest.raises(Rejected) as e:
            link_transfer(paid.db, a, b, now=paid.now())
        return e.value.code

    assert code(out_id, "low") == "already_linked"
    assert code("nope", "low") == "unknown_ids"
    assert code("low", free) == "bad_sides"
    assert code(free, paid.tx("1000.00")[0]) == "bad_accounts"
    assert code(free, "late") == "too_far_apart"
    assert code(free, "low") == "rate_mismatch"
    reclassify(paid.db, [free], "fee", None, now=paid.now(), tz=paid.syncer._tz, daily_cap=10)
    assert code(free, "low") == "manual_kind"


def test_sending_money_abroad_is_linked_too(world):
    world.rates(RATES)
    world.bank("sent", date(2026, 3, 10), "-5800.00")
    world.load([("2026-03-11", "1000.00")])
    assert world.tx("-5800.00")[1] == "internal_transfer"
    [link] = list_links(world.db)
    assert link["effective_rate"] == D("5.800000")
