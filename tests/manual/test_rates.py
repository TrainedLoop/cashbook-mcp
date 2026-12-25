from datetime import date, timedelta
from decimal import Decimal as D

import httpx
import pytest

from cashbook_mcp.fx.ptax import PtaxClient, RateError
from cashbook_mcp.store.rates import RateKeeper


def client(handler):
    return PtaxClient(transport=httpx.MockTransport(handler))


async def test_request_carries_only_currency_and_dates():
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, text='{"value":[{"cotacaoVenda":5.6677,"dataHoraCotacao":"2026-12-24 11:08:38.1"}]}')

    out = await client(handler).closing_rates("USD", date(2026, 12, 1), date(2026, 12, 25))
    assert out == {date(2026, 12, 24): D("5.6677")}
    url = str(seen[0].url)
    assert seen[0].url.host == "olinda.bcb.gov.br" and seen[0].url.scheme == "https"
    assert "12-01-2026" in url and "12-25-2026" in url and "USD" in url
    assert seen[0].content == b"" and "authorization" not in seen[0].headers


@pytest.mark.parametrize("body", ["", "[]", '{"value":[{"cotacaoVenda":null,"dataHoraCotacao":"x"}]}', "<html>"])
async def test_a_bad_answer_is_a_rate_error(body):
    with pytest.raises(RateError):
        await client(lambda r: httpx.Response(200, text=body)).closing_rates("USD", date(2026, 1, 1), date(2026, 1, 2))
    with pytest.raises(RateError):
        await client(lambda r: httpx.Response(503)).closing_rates("USD", date(2026, 1, 1), date(2026, 1, 2))


async def test_unknown_currency_never_reaches_the_url():
    with pytest.raises(ValueError):
        await client(lambda r: httpx.Response(200)).closing_rates("US'", date(2026, 1, 1), date(2026, 1, 2))


class FakePtax:
    def __init__(self):
        self.calls = []
        self.fail = False

    async def closing_rates(self, currency, start, end):
        self.calls.append((currency, start, end))
        if self.fail:
            raise RateError("exchange rate request failed: ConnectError")
        days = [start + timedelta(days=i) for i in range((end - start).days + 1)]
        return {d: D("5.70") for d in days if d.weekday() < 5}


@pytest.fixture
def keeper(world):
    fake = FakePtax()
    return world, fake, RateKeeper(world.db, fake, tz=world.syncer._tz, now=world.now)


async def test_nothing_is_asked_while_everything_is_in_brl(keeper):
    world, fake, rates = keeper
    world.bank("x", date(2026, 3, 1), "5.00")
    assert await rates.refresh() and fake.calls == []


async def test_reads_each_day_once_and_only_what_is_missing(keeper):
    world, fake, rates = keeper
    world.load([("2026-03-10", "-1000.00")])
    assert await rates.refresh() and await rates.refresh()
    assert fake.calls == [("USD", date(2026, 2, 28), date(2026, 3, 31))]
    world.tick(days=1)
    await rates.refresh()
    assert fake.calls[-1] == ("USD", date(2026, 3, 31), date(2026, 4, 1))
    # An older statement needs older rates, even on the same day.
    await rates.refresh({"USD": date(2026, 1, 1)})
    assert fake.calls[-1] == ("USD", date(2025, 12, 22), date(2026, 4, 1))
    # After a restart the stored range is known.
    world.load([("2026-01-02", "1")], period=("2026-01-01", "2026-01-31"))
    again = RateKeeper(world.db, fake, tz=world.syncer._tz, now=world.now)
    await again.refresh()
    assert fake.calls[-1] == ("USD", date(2026, 4, 1), date(2026, 4, 1))


async def test_new_rates_link_conversions_already_stored(keeper):
    world, _, rates = keeper
    world.bank("arrival", date(2026, 3, 11), "5650.00")
    world.load([("2026-03-10", "-1000.00")])
    assert world.tx("5650.00")[1] == "income"
    await rates.refresh()
    assert world.tx("5650.00")[1] == "internal_transfer"


async def test_a_failure_keeps_stored_rates_and_is_tried_again(keeper):
    world, fake, rates = keeper
    world.rates({"2026-03-02": "5.60"})
    world.load([("2026-03-10", "-1000.00")])
    fake.fail = True
    assert await rates.refresh() is False
    assert world.q("SELECT amount_brl FROM v_flows WHERE amount = -1000") == [(D("-5600.00"),)]
    fake.fail = False
    assert await rates.refresh() is True and len(fake.calls) == 2
