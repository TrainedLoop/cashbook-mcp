"""Client for the Banco Central's public PTAX rates. A request carries only a currency and dates."""

from datetime import date
from decimal import Decimal

import httpx

BASE_URL = "https://olinda.bcb.gov.br/olinda/servico/PTAX/versao/v1/odata"
# The currencies PTAX publishes; a manual account is in one of these or in BRL.
CURRENCIES = frozenset({"AUD", "CAD", "CHF", "DKK", "EUR", "GBP", "JPY", "NOK", "SEK", "USD"})
_MAX_ROWS = 10_000


class RateError(Exception):
    """The rates could not be read; the message never carries the response."""


class PtaxClient:
    def __init__(self, *, base_url: str = BASE_URL, transport: httpx.AsyncBaseTransport | None = None):
        self._base_url = base_url
        self._http = httpx.AsyncClient(transport=transport, timeout=10.0)

    async def aclose(self) -> None:
        await self._http.aclose()

    async def closing_rates(self, currency: str, start: date, end: date) -> dict[date, Decimal]:
        """{day: closing sell rate in BRL}; days without a rate are absent."""
        if currency not in CURRENCIES:
            raise ValueError(f"unsupported currency: {currency!r}")
        url = (
            f"{self._base_url}/CotacaoMoedaPeriodo(moeda=@m,dataInicial=@i,dataFinalCotacao=@f)"
            f"?@m='{currency}'&@i='{start:%m-%d-%Y}'&@f='{end:%m-%d-%Y}'"
            "&$filter=tipoBoletim%20eq%20'Fechamento'&$select=cotacaoVenda,dataHoraCotacao"
            f"&$format=json&$top={_MAX_ROWS}"
        )
        try:
            resp = await self._http.get(url)
            resp.raise_for_status()
            # Read the numbers as text: a float would add digits the rate never had.
            rows = resp.json(parse_float=Decimal, parse_int=Decimal)["value"]
            rates = {
                date.fromisoformat(str(r["dataHoraCotacao"])[:10]): Decimal(r["cotacaoVenda"]) for r in rows
            }
        except (httpx.HTTPError, ValueError, KeyError, TypeError, ArithmeticError) as e:
            raise RateError(f"exchange rate request failed: {type(e).__name__}") from None
        return {d: r for d, r in rates.items() if start <= d <= end and r.is_finite() and r > 0}
