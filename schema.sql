-- =====================================================================================
-- Pricing POC database (PostgreSQL). ALL pricing and P&L calculations live here, in SQL.
-- Python only sends queries and chooses which scenario to try next.
-- A "contract" is passed to the pricing functions as JSON, so trying a scenario never writes anything.
-- =====================================================================================

DROP TABLE IF EXISTS pricing_defaults, contract_dim_divisor, contract_discounts, contract_min_charge, contract_reductions, contracts,
                     shipments, cost_params, surcharge_list, list_rates, accounts CASCADE;

-- ---------- reference data ----------
CREATE TABLE accounts (
    account_id  text PRIMARY KEY,
    name        text NOT NULL,
    segment     text,
    description text
);

CREATE TABLE list_rates (                -- public FedEx 2026 Ground / Home Delivery list rates
    lb   int,
    zone int,
    rate float8 NOT NULL,
    PRIMARY KEY (lb, zone)
);

CREATE TABLE surcharge_list (            -- public 2026 surcharge amounts by zone band (0 = zone 2, 1 = 3-4, 2 = 5-6, 3 = 7-8)
    surcharge text,
    band      int,
    amount    float8 NOT NULL,
    PRIMARY KEY (surcharge, band)
);

CREATE TABLE pricing_defaults (          -- what a 0 / empty value in a contract means
    param text PRIMARY KEY,
    value float8 NOT NULL
);

CREATE TABLE cost_params (               -- made-up cost model, per package
    param text PRIMARY KEY,
    value float8 NOT NULL
);

-- ---------- shipments: raw columns + columns DERIVED BY SQL (see derive_shipments below) ----------
CREATE TABLE shipments (
    account_id  text REFERENCES accounts,
    package_id  text,
    ship_date   date,
    product     text,                     -- 'OB/3P SP' | 'IB/RB SP' | 'FHD'
    zone        int,
    actual_lb   float8,
    l_in int, w_in int, h_in int,
    cube int,                             -- L x W x H in cubic inches (dim weight = cube / contract dim divisor)
    residential boolean,
    das_type    text,                     -- 'none' | 'DAS' | 'DAS Extended' | 'DAS Remote'
    -- derived
    dim_lb int, oversize boolean, ahs_dim boolean, ahs_wt boolean, billable_lb int, band int, gross float8,
    resi_name text, das_name text, hand_name text,
    resi_list float8, das_list float8, hand_list float8,
    c_pickup float8, c_linehaul float8, c_delivery float8, c_other float8, c_fixed float8,
    PRIMARY KEY (account_id, package_id)
);
CREATE INDEX shipments_account ON shipments (account_id);

-- ---------- versioned contracts: every save is a new version; the highest version is the live one ----------
CREATE TABLE contracts (
    contract_id serial PRIMARY KEY,
    account_id  text REFERENCES accounts,
    kind        text NOT NULL DEFAULT 'current',   -- 'current' (live contract) or 'proposed' (what-if)
    version     int NOT NULL,
    fuel_pct    float8 NOT NULL,
    created_at  timestamptz DEFAULT now(),
    created_by  text,
    note        text
);
CREATE UNIQUE INDEX contracts_acct_kind_ver ON contracts (account_id, kind, version);

CREATE TABLE contract_discounts (        -- one row per product x weight break x zone
    contract_id int REFERENCES contracts ON DELETE CASCADE,
    product     text,
    ord         int,                      -- weight-break order within the product (0, 1, 2 ...)
    from_lb     int,
    to_lb       int,
    zone        int,
    pct         float8,
    locked      boolean DEFAULT false,
    PRIMARY KEY (contract_id, product, ord, zone)
);

CREATE TABLE contract_min_charge (
    contract_id int REFERENCES contracts ON DELETE CASCADE,
    product     text,
    amount      float8,
    PRIMARY KEY (contract_id, product)
);

CREATE TABLE contract_dim_divisor (       -- dim divisor per product (FedEx list = 139; a higher divisor = lower dim weight)
    contract_id int REFERENCES contracts ON DELETE CASCADE,
    product     text,
    divisor     float8 NOT NULL DEFAULT 139,
    PRIMARY KEY (contract_id, product)
);

CREATE TABLE contract_reductions (
    contract_id int REFERENCES contracts ON DELETE CASCADE,
    surcharge   text,
    pct         float8,
    PRIMARY KEY (contract_id, surcharge)
);


