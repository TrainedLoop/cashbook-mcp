-- 0.3.0: manual accounts filled by imports, links between the two sides of a currency conversion,
-- and daily exchange rates. v_flows is the 0006 body plus: amount_brl and fx_rate, foreign rows with
-- their real flow when a rate exists, and the peer of linked transfers. spend_amount and
-- income_amount are in BRL. Timestamps are naive UTC.
DROP VIEW v_flows;

ALTER TABLE connections ADD COLUMN source VARCHAR DEFAULT 'pluggy';
-- Manual connections: the last day covered by a standing import.
ALTER TABLE connections ADD COLUMN imported_to DATE;

CREATE TABLE imports (
    import_id       VARCHAR PRIMARY KEY,
    alias           VARCHAR NOT NULL,
    account_id      VARCHAR NOT NULL,
    created_at      TIMESTAMP NOT NULL,
    period_from     DATE NOT NULL,
    period_to       DATE NOT NULL,
    opening_balance DECIMAL(18,2),
    closing_balance DECIMAL(18,2),
    verified        BOOLEAN NOT NULL,  -- the balances were given and the rows add up to them
    rows_new        INTEGER NOT NULL,
    rows_known      INTEGER NOT NULL,
    undone_at       TIMESTAMP
);

-- Every row of a statement, including those another import had stored: undoing an import only
-- removes the transactions no other standing import covers.
CREATE TABLE import_items (
    import_id      VARCHAR NOT NULL,
    alias          VARCHAR NOT NULL,
    transaction_id VARCHAR NOT NULL,
    external_id    VARCHAR,
    PRIMARY KEY (import_id, transaction_id)
);

CREATE TABLE transfer_links (
    link_id        VARCHAR PRIMARY KEY,
    out_id         VARCHAR NOT NULL,
    in_id          VARCHAR NOT NULL,
    out_alias      VARCHAR NOT NULL,
    in_alias       VARCHAR NOT NULL,
    method         VARCHAR NOT NULL CHECK (method IN ('auto', 'manual')),
    effective_rate DECIMAL(18,6) NOT NULL,
    created_at     TIMESTAMP NOT NULL,
    undone_at      TIMESTAMP
);

-- BRL per unit of the currency (PTAX closing sell rate), business days only.
CREATE TABLE fx_rates (
    currency VARCHAR NOT NULL,
    day      DATE NOT NULL,
    rate     DECIMAL(18,6) NOT NULL,
    PRIMARY KEY (currency, day)
);

CREATE VIEW v_flows AS
WITH conn_accounts AS (
    SELECT a.alias, c.role,
           regexp_replace(a.owner_tax_id, '[^0-9]', '', 'g') AS tax_digits
    FROM v_accounts a
    JOIN connections c ON c.alias = a.alias
    WHERE a.owner_tax_id IS NOT NULL AND a.type = 'BANK'
),
-- One connection per tax id; when it exists on both roles, a CNPJ (14 digits)
-- prefers business and a CPF (11 digits) prefers personal.
tax_peer AS (
    SELECT tax_digits, alias, role
    FROM (
        SELECT tax_digits, alias, role,
               row_number() OVER (
                   PARTITION BY tax_digits
                   ORDER BY (role = CASE WHEN length(tax_digits) = 14
                                         THEN 'business' ELSE 'personal' END) DESC,
                            alias
               ) AS rn
        FROM conn_accounts
        WHERE tax_digits <> ''
    )
    WHERE rn = 1
),
base AS (
    SELECT t.* REPLACE (coalesce(co.category, t.pluggy_category) AS pluggy_category),
           t.pluggy_category AS pluggy_category_original,
           (co.category IS NOT NULL) AS category_overridden,
           c.role AS role,
           CASE WHEN t.currency = 'BRL' THEN 1::DECIMAL(18,6) ELSE fx.rate END AS fx_rate,
           CASE WHEN t.currency = 'BRL' THEN t.amount
                ELSE round(t.amount * fx.rate, 2)::DECIMAL(18,2) END AS amount_brl,
           CASE
               WHEN t.kind NOT IN ('internal_transfer', 'card_bill_payment') THEN NULL
               WHEN t.kind_reason LIKE 'paired_with:%' THEN
                   (SELECT p.alias FROM v_transactions p
                    WHERE p.id = substr(t.kind_reason, length('paired_with:') + 1))
               WHEN t.kind_reason LIKE 'linked:%' THEN
                   (SELECT p.alias FROM v_transactions p
                    WHERE p.id = substr(t.kind_reason, length('linked:') + 1))
               WHEN t.kind_reason LIKE 'counterpart_is_own_account:%' THEN
                   substr(t.kind_reason, length('counterpart_is_own_account:') + 1)
               -- Bank side: the card account the bill belongs to. Card side: the
               -- bank account that paid it (lowest id when several matched).
               WHEN t.kind_reason LIKE 'matched_card_bill:%' THEN
                   CASE WHEN (SELECT a.type FROM v_accounts a WHERE a.id = t.account_id) = 'BANK'
                   THEN (SELECT ca.alias FROM v_bills b
                         JOIN v_accounts ca ON ca.id = b.account_id
                         WHERE b.id = substr(t.kind_reason, length('matched_card_bill:') + 1))
                   ELSE (SELECT bt.alias FROM v_transactions bt
                         JOIN v_accounts ba ON ba.id = bt.account_id AND ba.type = 'BANK'
                         WHERE bt.kind_reason = t.kind_reason
                         ORDER BY bt.id LIMIT 1)
                   END
               WHEN t.kind_reason = 'counterpart_is_owner_tax_id' THEN
                   (SELECT tp.alias FROM tax_peer tp
                    WHERE tp.tax_digits = regexp_replace(t.counterpart_tax_id, '[^0-9]', '', 'g'))
           END AS peer_alias
    FROM v_transactions t
    LEFT JOIN connections c ON c.alias = t.alias
    LEFT JOIN category_overrides co ON co.transaction_id = t.id
    -- The rate of the day, else the last one before it.
    ASOF LEFT JOIN fx_rates fx ON fx.currency = t.currency AND fx.day <= t.date
),
peered AS (
    SELECT b.*,
           (SELECT pc.role FROM connections pc WHERE pc.alias = b.peer_alias) AS peer_role
    FROM base b
),
flowed AS (
    SELECT *,
        CASE
            -- No rate to value it in BRL: counted apart, never summed.
            WHEN amount_brl IS NULL THEN 'foreign'
            -- Manual kind: real money, reported apart from monthly spending and income.
            WHEN kind = 'one_off' THEN 'one_off'
            WHEN kind IN ('internal_transfer', 'card_bill_payment')
                 AND peer_role IS NOT NULL AND peer_role <> role THEN
                CASE
                    WHEN role = 'personal' AND amount < 0 THEN 'to_business'
                    WHEN role = 'personal' THEN 'from_business'
                    WHEN amount < 0 THEN 'to_personal'
                    ELSE 'from_personal'
                END
            WHEN kind = 'investment' THEN 'investment'
            WHEN kind = 'card_bill_payment' THEN 'card_payment'
            WHEN kind = 'internal_transfer' THEN 'internal'
            -- Every other outflow is spending, including a reversed income or refund.
            WHEN amount < 0 THEN 'spending'
            WHEN kind = 'income' THEN 'income'
            -- Borrowed money is neither income nor spending.
            WHEN kind = 'loan' THEN 'internal'
            -- Remaining inflows (refund, purchase, fee, other) reduce spending.
            ELSE 'refund'
        END AS flow
    FROM peered
)
SELECT * EXCLUDE (flow),
       flow,
       CASE WHEN flow = 'spending' OR flow = 'refund' THEN -amount_brl ELSE 0::DECIMAL(18,2) END
           AS spend_amount,
       CASE WHEN flow = 'income' THEN amount_brl ELSE 0::DECIMAL(18,2) END AS income_amount
FROM flowed;
