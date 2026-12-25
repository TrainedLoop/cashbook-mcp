# cashbook-mcp v0.3: manual accounts and foreign currency

Status: proposed
Date: 2026-12-25
Builds on: [2026-11-06-cashbook-v0.2-design.md](2026-11-06-cashbook-v0.2-design.md)

## Context

Some accounts never reach Pluggy, for example a company's global account in USD that receives from clients abroad. The owner can export statements, in whatever format the bank offers.

The store already keeps a currency per row, and every total leaves out rows that are not in BRL. Nothing can write such an account, though, and once it exists its income has to appear in the totals without being counted twice.

### Goals

- Accounts the owner creates, in any currency, filled by the agent from any source.
- Totals in BRL that say how much of them came from each currency.
- A conversion between two own accounts is neither income nor spending.

### Non-goals

- Parsing files. The agent reads the statement; the server receives rows.
- Accounting or tax figures. The BRL value of a foreign row is an estimate for management.
- Writing to accounts that come from Pluggy.

## The double count

A client pays 1,000 USD. Later the owner converts it, and 5,600 BRL arrives in the company's local account.

| | Foreign receipt | BRL arrival | Company income |
|---|---|---|---|
| Today | not in the store | income | 5,600 |
| Both counted | income | income | about 11,200, wrong |
| This design | income, at that day's rate | transfer, linked to the USD outflow | about 5,600 |

Income is counted when the client pays. So links and BRL totals must ship **in the same release**: with links alone, the income would leave the BRL totals and appear nowhere.

## Manual accounts

- Created by the owner in `/admin`: alias, name, currency, role. The agent cannot create or delete one.
- `connections` gets `source` (`pluggy` or `manual`). A manual connection has one account and the item id `manual:<alias>`. Scheduled loads, update checks and reloads skip it.
- Rows go to the existing `accounts`, `transactions` and `balance_snapshots` tables, so search, SQL, scopes, reclassification and disconnect work as they are.
- Freshness is the end of the last imported period, not a sync time.

## Import

Two steps, so what is stored is exactly what the owner saw:

1. `preview_import(alias, period_from, period_to, opening_balance, closing_balance, rows)`, where each row has `date`, `amount` (signed), `description` and optionally `external_id`, `counterpart_name` and `category`. Nothing is stored in the ledger. It returns a `preview_id`, the new rows, the ones already stored, and any problem found.
2. `commit_import(preview_id)`, after the owner agrees. A preview expires after 30 minutes and works once.

`undo_import(import_id)` marks the rows of a batch as removed, so `list_changes` reports them. `list_imports` lists the batches.

### Checks

- **Arithmetic:** opening balance plus all rows must equal the closing balance, to the cent. Otherwise the import is refused, with the difference. This is what catches a misread amount or a skipped line.
- **Continuity:** the opening balance must match the stored balance on that day, when there is one. A mismatch is a warning: a period may be missing.
- **No balances available:** accepted, but the batch is marked `unverified` and the tools say so.
- **Limits:** 500 rows per import, dates inside the period and not in the future, amounts with at most two decimals, one currency (the account's).

### Duplicates

Statements overlap. A row with an `external_id` matches on it. The others match on date and amount **by count**: if the store has two rows of -10.00 on a day and the statement has three, one is new. The description is not part of the match, because an agent may write the same line differently each time.

## Links and BRL totals

- A link joins the two sides of a conversion, found by the server or set with `link_transfer(out_id, in_id)`. Both become `internal_transfer` with the reason `linked:<other id>`. The link stores the effective rate and can be undone. The sides must be an outflow and an inflow, in different own accounts, at most 10 days apart.
- **Clear pairs are linked automatically**, as transfers of equal amounts already are. All of these must hold: the two accounts have the same role, the inflow comes 0 to 5 days after the outflow, the implied rate is within 3% of the official one, neither side has a manual kind, and neither side fits any other candidate.
- Anything less clear (several candidates, a rate up to 5% off, up to 10 days apart, different roles) goes to the review queue as a **suggestion**, and the owner decides.
- An automatic link shows its reason and can be undone. An undone pair is not linked again.
- `fx_rates` stores the daily PTAX sell rate from the Banco Central's public API. A day without a rate uses the last one before it. Requests carry only the currency and the dates.
- `v_flows` gets `amount_brl` and the rate used. Foreign rows get their real flow (income, spending and so on). A row without a rate stays `foreign` and is counted in `excluded_foreign`, as today.
- Balances use the latest rate; income and spending use the rate of their day. The difference between that and a link's effective rate is reported apart as `fx_result`, never as income.

Totals stay in BRL and gain a breakdown when there is more than one currency:

```json
{"income": "15600.00",
 "income_by_currency": {"BRL": {"amount": "10000.00"},
                        "USD": {"amount": "1000.00", "brl": "5600.00"}}}
```

`net_worth` and `finance_overview` show balances the same way. The forecast stays BRL only: money in a foreign account does not pay a local bill until it is converted.

## Threat model additions

- The import tools are a second local write path, which prompt injection could drive. They only reach manual accounts, need a preview first, are capped and journaled, and can be undone.
- Imported text is third-party text and gets the same treatment as bank text.
- The rate request is a new outbound host. If it fails, the last stored rates are used and the tools show their date.

## Rollout

1. **0.3.0:** manual accounts and import. Foreign amounts are visible in their own currency and stay out of the BRL totals.
2. **0.4.0:** links, rates and BRL totals, together.

Both are additive migrations.

## Open questions

- Does the statement show opening and closing balances, and an id per transaction?
- Are conversion fees a separate line, or built into the rate?
- Is the conversion's BRL side always in a connected account?
