-- Safe to re-run. Brings an existing database up to date without touching saved data.
ALTER TABLE shipments ADD COLUMN IF NOT EXISTS cube int;
UPDATE shipments SET cube = l_in * w_in * h_in WHERE cube IS NULL;

CREATE TABLE IF NOT EXISTS contract_dim_divisor (
    contract_id int REFERENCES contracts ON DELETE CASCADE,
    product     text,
    divisor     float8 NOT NULL DEFAULT 139,
    PRIMARY KEY (contract_id, product)
);
INSERT INTO contract_dim_divisor (contract_id, product, divisor)
SELECT c.contract_id, p.product, 139
FROM contracts c CROSS JOIN (VALUES ('OB/3P SP'), ('IB/RB SP'), ('FHD')) AS p(product)
ON CONFLICT DO NOTHING;

-- current / proposed contracts
ALTER TABLE contracts ADD COLUMN IF NOT EXISTS kind text NOT NULL DEFAULT 'current';
ALTER TABLE contracts DROP CONSTRAINT IF EXISTS contracts_account_id_version_key;
CREATE UNIQUE INDEX IF NOT EXISTS contracts_acct_kind_ver ON contracts (account_id, kind, version);

-- defaults: a 0 in a contract means "use the default"
CREATE TABLE IF NOT EXISTS pricing_defaults (param text PRIMARY KEY, value float8 NOT NULL);
INSERT INTO pricing_defaults VALUES ('dim_divisor', 139), ('fuel_pct', 25) ON CONFLICT DO NOTHING;
