-- =====================================================================================
-- Pricing calculations (PostgreSQL). Safe to re-run at any time: replaces functions, never touches data.
-- Run with:  python update_db.py
-- =====================================================================================
DROP FUNCTION IF EXISTS stats(text, jsonb, text, text[], int, int, int, int) CASCADE;
DROP FUNCTION IF EXISTS pnl(text, jsonb, text[], int, int, int, int, boolean) CASCADE;
DROP FUNCTION IF EXISTS pnl(text, jsonb, text[], int, int, int, int) CASCADE;
DROP FUNCTION IF EXISTS dilution(text, jsonb, jsonb, text, text) CASCADE;
DROP FUNCTION IF EXISTS cell_stats(text, jsonb, text[]) CASCADE;
DROP FUNCTION IF EXISTS revenue(text, jsonb, text[]) CASCADE;
DROP FUNCTION IF EXISTS price_packages(text, jsonb) CASCADE;

-- =====================================================================================
-- derive_shipments: handling flags, list billable weight (divisor 139, used for COST), list surcharges, costs.
-- The PRICE billable weight depends on the contract's dim divisor, so price_packages recomputes it per scenario.
-- Run once after loading raw shipments.
-- =====================================================================================
CREATE OR REPLACE FUNCTION derive_shipments(p_account text) RETURNS void LANGUAGE sql AS $$
    WITH dims AS (
        SELECT account_id, package_id,
               GREATEST(l_in, w_in, h_in)                                        AS longest,
               l_in + w_in + h_in - GREATEST(l_in, w_in, h_in) - LEAST(l_in, w_in, h_in) AS middle,
               LEAST(l_in, w_in, h_in)                                           AS shortest,
               l_in * w_in * h_in                                                AS cube
        FROM shipments WHERE account_id = p_account
    ), flags AS (
        SELECT d.*,
               (d.longest > 96 OR d.longest + 2 * (d.middle + d.shortest) > 130)  AS oversize,
               CEIL(d.cube / 139.0)::int                                         AS dim_lb
        FROM dims d
    )
    UPDATE shipments s SET
        cube     = s.l_in * s.w_in * s.h_in,
        oversize = f.oversize,
        ahs_dim  = NOT f.oversize AND (f.longest > 48 OR f.middle > 30 OR f.cube > 10368),
        ahs_wt   = NOT f.oversize AND s.actual_lb > 50,
        dim_lb   = f.dim_lb
    FROM flags f
    WHERE s.account_id = f.account_id AND s.package_id = f.package_id;

    UPDATE shipments SET billable_lb = LEAST(150,
            CASE WHEN oversize THEN GREATEST(CEIL(actual_lb)::int, dim_lb, 90)       -- oversize minimum 90 lb
                 WHEN ahs_dim  THEN GREATEST(CEIL(actual_lb)::int, dim_lb, 40)       -- AHS-dimension minimum 40 lb
                 ELSE GREATEST(CEIL(actual_lb)::int, dim_lb) END),
        band = CASE WHEN zone = 2 THEN 0 WHEN zone <= 4 THEN 1 WHEN zone <= 6 THEN 2 ELSE 3 END,
        resi_name = CASE WHEN residential THEN 'Residential delivery (FHD)' END,
        das_name  = CASE das_type
                      WHEN 'DAS'          THEN CASE WHEN residential THEN 'DAS Residential' ELSE 'DAS Commercial' END
                      WHEN 'DAS Extended' THEN CASE WHEN residential THEN 'DAS Extended Residential' ELSE 'DAS Extended Commercial' END
                      WHEN 'DAS Remote'   THEN 'DAS Remote' END,
        hand_name = CASE WHEN oversize THEN 'Oversize' WHEN ahs_wt THEN 'AHS Weight' WHEN ahs_dim THEN 'AHS Dimension' END
    WHERE account_id = p_account;

    UPDATE shipments s SET
        gross     = r.rate,
        resi_list = COALESCE((SELECT amount FROM surcharge_list WHERE surcharge = s.resi_name AND band = s.band), 0),
        das_list  = COALESCE((SELECT amount FROM surcharge_list WHERE surcharge = s.das_name  AND band = s.band), 0),
        hand_list = COALESCE((SELECT amount FROM surcharge_list WHERE surcharge = s.hand_name AND band = s.band), 0)
    FROM list_rates r
    WHERE s.account_id = p_account AND r.lb = s.billable_lb AND r.zone = s.zone;

    UPDATE shipments s SET
        c_pickup   = (SELECT value FROM cost_params WHERE param = 'pickup ' || s.product),
        c_linehaul = (SELECT value FROM cost_params WHERE param = 'linehaul fixed')
                   + (SELECT value FROM cost_params WHERE param = 'linehaul per lb per zone') * s.billable_lb * s.zone,
        c_delivery = (SELECT value FROM cost_params WHERE param = CASE WHEN s.residential THEN 'delivery residential' ELSE 'delivery commercial' END)
                   + COALESCE((SELECT value FROM cost_params WHERE param = 'delivery extra ' || s.das_type), 0)
                   + CASE WHEN s.ahs_dim OR s.ahs_wt THEN (SELECT value FROM cost_params WHERE param = 'delivery extra AHS') ELSE 0 END
                   + CASE WHEN s.oversize THEN (SELECT value FROM cost_params WHERE param = 'delivery extra oversize') ELSE 0 END,
        c_other    = (SELECT value FROM cost_params WHERE param = 'other'),
        c_fixed    = (SELECT value FROM cost_params WHERE param = 'fixed')
    WHERE s.account_id = p_account;
$$;


-- =====================================================================================
-- price_packages: price every package of an account under a contract given as JSON.
-- contract JSON: {"fuel_pct": 25, "min_charge": {"FHD": 10, ...}, "reductions": {"DAS Remote": 0, ...},
--                 "dim_divisor": {"FHD": 139, ...},
--                 "discounts": [{"product": "FHD", "ord": 0, "from_lb": 1, "to_lb": 5, "z2": 28, ... "z8": 36}, ...]}
-- A 0 / missing value means the default: discount 0%, reduction 0%, minimum none, dim divisor and fuel % from
-- pricing_defaults (139 and 25).
-- Rules: discount % from the product x zone x weight break (last matching break wins), kept within 0-90%;
--        net = max(minimum charge, list rate x (1 - discount)); ESC = list surcharges x (1 - reduction);
--        FSC = (net + ESC) x fuel %; total revenue = net + ESC + FSC.
-- =====================================================================================
CREATE OR REPLACE FUNCTION price_packages(p_account text, p_contract jsonb)
RETURNS TABLE (package_id text, product text, zone int, billable_lb int, dim_lb int, brk int,
               gross float8, incentive float8, net float8, esc float8, fsc float8, total_rev float8, at_min boolean,
               c_pickup float8, c_delivery float8, c_linehaul float8, c_other float8, c_var float8, c_fixed float8, c_total float8)
LANGUAGE sql STABLE AS $$
    WITH fuel AS (                               -- fuel %: 0 or missing -> default (pricing_defaults)
        SELECT COALESCE(NULLIF((p_contract ->> 'fuel_pct')::float8, 0),
                        (SELECT value FROM pricing_defaults WHERE param = 'fuel_pct'), 25) / 100.0 AS f
    ),
    grid AS (
        SELECT g.product, g.ord, g.from_lb, g.to_lb, z.zone, LEAST(GREATEST(COALESCE(z.pct, 0), 0), 90) / 100.0 AS pct
        FROM jsonb_to_recordset(p_contract -> 'discounts')
             AS g(product text, ord int, from_lb int, to_lb int,
                  z2 float8, z3 float8, z4 float8, z5 float8, z6 float8, z7 float8, z8 float8)
        CROSS JOIN LATERAL (VALUES (2, g.z2), (3, g.z3), (4, g.z4), (5, g.z5), (6, g.z6), (7, g.z7), (8, g.z8)) AS z(zone, pct)
    ),
    lookup AS (                                  -- one row per product x zone x lb (1-150); last matching break wins
        SELECT DISTINCT ON (g.product, g.zone, lb.lb) g.product, g.zone, lb.lb, g.pct, g.ord
        FROM grid g CROSS JOIN LATERAL generate_series(GREATEST(g.from_lb, 1), LEAST(g.to_lb, 150)) AS lb(lb)
        ORDER BY g.product, g.zone, lb.lb, g.ord DESC
    ),
    w AS (                                       -- PRICE billable weight with this contract's dim divisor
        SELECT sh.package_id, sh.product, sh.zone, sh.resi_list, sh.das_list, sh.hand_list, sh.resi_name, sh.das_name,
               sh.hand_name, sh.c_pickup, sh.c_delivery, sh.c_linehaul, sh.c_other, sh.c_fixed,
               d.dim_lb,
               LEAST(150, CASE WHEN sh.oversize THEN GREATEST(CEIL(sh.actual_lb)::int, d.dim_lb, 90)     -- oversize min 90 lb
                               WHEN sh.ahs_dim  THEN GREATEST(CEIL(sh.actual_lb)::int, d.dim_lb, 40)     -- AHS-dimension min 40 lb
                               ELSE GREATEST(CEIL(sh.actual_lb)::int, d.dim_lb) END) AS bill_lb
        FROM shipments sh
        CROSS JOIN LATERAL (SELECT CEIL(sh.cube / COALESCE(NULLIF((p_contract -> 'dim_divisor' ->> sh.product)::float8, 0),
                                                          (SELECT value FROM pricing_defaults WHERE param = 'dim_divisor'), 139))::int
                            AS dim_lb) d
        WHERE sh.account_id = p_account
    ),
    s AS (
        SELECT w.*, w.bill_lb AS billable_lb, r.rate AS gross, COALESCE(d.pct, 0) AS disc, d.ord AS brk_ord,
               COALESCE((p_contract -> 'min_charge' ->> w.product)::float8, 0) AS floor_amt   -- 0 = no minimum
        FROM w
        JOIN list_rates r ON r.lb = w.bill_lb AND r.zone = w.zone
        LEFT JOIN lookup d ON d.product = w.product AND d.zone = w.zone AND d.lb = w.bill_lb
    ),
    p AS (
        SELECT s.*,
               GREATEST(s.gross * (1 - s.disc), s.floor_amt)  AS net_amt,
               s.gross * (1 - s.disc) < s.floor_amt           AS at_min_flag,
                 s.resi_list * (1 - COALESCE((p_contract -> 'reductions' ->> s.resi_name)::float8, 0) / 100)
               + s.das_list  * (1 - COALESCE((p_contract -> 'reductions' ->> s.das_name )::float8, 0) / 100)
               + s.hand_list * (1 - COALESCE((p_contract -> 'reductions' ->> s.hand_name)::float8, 0) / 100) AS esc_amt
        FROM s
    )
    SELECT p.package_id, p.product, p.zone, p.billable_lb, p.dim_lb, p.brk_ord,
           p.gross, p.gross - p.net_amt, p.net_amt, p.esc_amt,
           (p.net_amt + p.esc_amt) * (SELECT f FROM fuel),
           (p.net_amt + p.esc_amt) * (1 + (SELECT f FROM fuel)),
           p.at_min_flag,
           p.c_pickup, p.c_delivery, p.c_linehaul, p.c_other,
           p.c_pickup + p.c_delivery + p.c_linehaul + p.c_other,
           p.c_fixed,
           p.c_pickup + p.c_delivery + p.c_linehaul + p.c_other + p.c_fixed
    FROM p;
$$;


-- =====================================================================================
-- pnl: the full P&L as JSON (per package, margins, totals), for one group of products or per product.
-- p_by_product = false -> one row 'ALL' for the chosen products; true -> one row per product + 'ALL'.
-- =====================================================================================
CREATE OR REPLACE FUNCTION pnl(p_account text, p_contract jsonb, p_products text[] DEFAULT NULL,
                               p_lb_from int DEFAULT 1, p_lb_to int DEFAULT 150,
                               p_zone_from int DEFAULT 2, p_zone_to int DEFAULT 8,
                               p_by_product boolean DEFAULT false)
RETURNS TABLE (grp text, result jsonb) LANGUAGE sql STABLE AS $$
    WITH x AS (
        SELECT * FROM price_packages(p_account, p_contract)
        WHERE (p_products IS NULL OR product = ANY (p_products))
          AND billable_lb BETWEEN p_lb_from AND p_lb_to AND zone BETWEEN p_zone_from AND p_zone_to
    ),
    g AS (
        SELECT CASE WHEN GROUPING(product) = 1 THEN 'ALL' ELSE product END AS grp,
               count(*) AS n, count(*) FILTER (WHERE at_min) AS n_min,
               sum(gross) AS gross, sum(incentive) AS incentive, sum(net) AS net, sum(esc) AS esc, sum(fsc) AS fsc,
               sum(total_rev) AS rev, sum(c_pickup) AS pick, sum(c_delivery) AS deliv, sum(c_linehaul) AS lh,
               sum(c_other) AS oth, sum(c_var) AS var, sum(c_fixed) AS fix, sum(c_total) AS cost
        FROM x
        GROUP BY GROUPING SETS ((product), ())
    )
    SELECT grp, jsonb_build_object(
        'Packages', n, 'ADV (pkgs/day)', n / 255.0, 'Packages at minimum', n_min,
        'Gross revenue /pkg', gross / n, 'Net revenue /pkg', net / n, 'ESC revenue /pkg', esc / n,
        'FSC revenue /pkg', fsc / n, 'Total revenue /pkg', rev / n, 'Pickup cost /pkg', pick / n,
        'Delivery cost /pkg', deliv / n, 'Linehaul cost /pkg', lh / n, 'Other cost /pkg', oth / n,
        'Total variable cost /pkg', var / n, 'Fixed cost /pkg', fix / n, 'Total cost /pkg', cost / n,
        'Effective incentive %', 100 * incentive / NULLIF(gross, 0),
        'Contribution margin %', 100 * (rev - var) / NULLIF(rev, 0),
        'Operating margin %', 100 * (rev - cost) / NULLIF(rev, 0),
        'Gross revenue (total $)', gross, 'Net revenue (total $)', net, 'ESC revenue (total $)', esc,
        'FSC revenue (total $)', fsc, 'Total revenue (total $)', rev, 'Pickup cost (total $)', pick,
        'Delivery cost (total $)', deliv, 'Linehaul cost (total $)', lh, 'Other cost (total $)', oth,
        'Total variable cost (total $)', var, 'Fixed cost (total $)', fix, 'Total cost (total $)', cost,
        'Contribution margin (total $)', rev - var, 'Operating profit (total $)', rev - cost)
    FROM g
    WHERE n > 0 AND (p_by_product OR grp = 'ALL');
$$;


-- =====================================================================================
-- revenue: total revenue only (fast) - used by the solvers while they search.
-- =====================================================================================
CREATE OR REPLACE FUNCTION revenue(p_account text, p_contract jsonb, p_products text[] DEFAULT NULL)
RETURNS float8 LANGUAGE sql STABLE AS $$
    SELECT sum(total_rev) FROM price_packages(p_account, p_contract)
    WHERE p_products IS NULL OR product = ANY (p_products);
$$;


-- =====================================================================================
-- dilution: (new total revenue - old) / old, same volume, grouped by product, weight band or zone.
-- =====================================================================================
CREATE OR REPLACE FUNCTION dilution(p_account text, p_old jsonb, p_new jsonb, p_by text, p_product text DEFAULT NULL)
RETURNS TABLE (grp text, sort_key int, current_rev float8, new_rev float8, change float8, dilution_pct float8)
LANGUAGE sql STABLE AS $$
    WITH a AS (SELECT * FROM price_packages(p_account, p_old)),
         b AS (SELECT package_id, total_rev FROM price_packages(p_account, p_new)),
         j AS (
            SELECT a.product, a.zone, a.total_rev AS old_rev, b.total_rev AS new_rev,
                   CASE WHEN a.billable_lb <= 5 THEN 1 WHEN a.billable_lb <= 10 THEN 2 WHEN a.billable_lb <= 20 THEN 3
                        WHEN a.billable_lb <= 50 THEN 4 ELSE 5 END AS band
            FROM a JOIN b USING (package_id)
            WHERE p_product IS NULL OR a.product = p_product
         ),
         k AS (
            SELECT CASE p_by WHEN 'product' THEN product WHEN 'zone' THEN 'Zone ' || zone
                             ELSE (ARRAY['1-5 lb','6-10 lb','11-20 lb','21-50 lb','51-150 lb'])[band] END AS grp,
                   CASE p_by WHEN 'product' THEN 0 WHEN 'zone' THEN zone ELSE band END AS sort_key,
                   old_rev, new_rev
            FROM j
         )
    SELECT grp, min(sort_key), sum(old_rev), sum(new_rev), sum(new_rev) - sum(old_rev),
           100 * (sum(new_rev) / NULLIF(sum(old_rev), 0) - 1)
    FROM k GROUP BY grp ORDER BY min(sort_key), grp;
$$;


-- =====================================================================================
-- cell_stats: packages and operating margin per discount cell (product x weight break x zone) - used by the optimizer.
-- =====================================================================================
CREATE OR REPLACE FUNCTION cell_stats(p_account text, p_contract jsonb, p_products text[])
RETURNS TABLE (product text, ord int, zone int, packages bigint, margin float8)
LANGUAGE sql STABLE AS $$
    SELECT product, brk, zone, count(*), (sum(total_rev) - sum(c_total)) / NULLIF(sum(total_rev), 0)
    FROM price_packages(p_account, p_contract)
    WHERE product = ANY (p_products) AND brk IS NOT NULL
    GROUP BY product, brk, zone
    ORDER BY product, brk, zone;
$$;


-- =====================================================================================
-- stats: shipment and money statistics grouped by product | zone | weight_break | month | das_type | all.
-- =====================================================================================
CREATE OR REPLACE FUNCTION stats(p_account text, p_contract jsonb, p_group text DEFAULT 'product',
                                 p_products text[] DEFAULT NULL, p_lb_from int DEFAULT 1, p_lb_to int DEFAULT 150,
                                 p_zone_from int DEFAULT 2, p_zone_to int DEFAULT 8)
RETURNS TABLE (grp text, sort_key int, result jsonb) LANGUAGE sql STABLE AS $$
    WITH x AS (
        SELECT p.*, s.ship_date, s.actual_lb, s.residential, s.das_type, s.ahs_dim, s.ahs_wt, s.oversize
        FROM price_packages(p_account, p_contract) p
        JOIN shipments s ON s.account_id = p_account AND s.package_id = p.package_id
        WHERE (p_products IS NULL OR p.product = ANY (p_products))
          AND p.billable_lb BETWEEN p_lb_from AND p_lb_to AND p.zone BETWEEN p_zone_from AND p_zone_to
    ),
    k AS (
        SELECT x.*,
               CASE p_group WHEN 'product' THEN product WHEN 'zone' THEN 'Zone ' || zone
                            WHEN 'month' THEN to_char(ship_date, 'YYYY-MM') WHEN 'das_type' THEN das_type
                            WHEN 'weight_break' THEN (ARRAY['1-5 lb','6-10 lb','11-20 lb','21-50 lb','51-150 lb'])[
                                 CASE WHEN billable_lb <= 5 THEN 1 WHEN billable_lb <= 10 THEN 2 WHEN billable_lb <= 20 THEN 3
                                      WHEN billable_lb <= 50 THEN 4 ELSE 5 END]
                            ELSE 'All' END AS g,
               CASE p_group WHEN 'zone' THEN zone WHEN 'month' THEN extract(month FROM ship_date)::int
                            WHEN 'weight_break' THEN CASE WHEN billable_lb <= 5 THEN 1 WHEN billable_lb <= 10 THEN 2
                                 WHEN billable_lb <= 20 THEN 3 WHEN billable_lb <= 50 THEN 4 ELSE 5 END
                            ELSE 0 END AS sk
        FROM x
    ),
    tot AS (SELECT count(*) AS n_all FROM x)
    SELECT g, min(sk), jsonb_build_object(
        'packages', count(*), 'share_of_packages_pct', round(100.0 * count(*) / NULLIF(max(tot.n_all), 0), 2),
        'adv_pkgs_per_day', round(count(*) / 255.0, 2),
        'avg_actual_lb', round(avg(actual_lb)::numeric, 2), 'avg_billable_lb', round(avg(billable_lb)::numeric, 2),
        'median_billable_lb', percentile_cont(0.5) WITHIN GROUP (ORDER BY billable_lb),
        'p90_billable_lb', percentile_cont(0.9) WITHIN GROUP (ORDER BY billable_lb),
        'dim_weight_drives_price_pct', round(100.0 * avg((dim_lb > ceil(actual_lb))::int), 2),
        'residential_pct', round(100.0 * avg(residential::int), 2),
        'das_pct', round(100.0 * avg((das_type <> 'none')::int), 2),
        'ahs_pct', round(100.0 * avg((ahs_dim OR ahs_wt)::int), 2), 'oversize_pct', round(100.0 * avg(oversize::int), 2),
        'at_minimum_pct', round(100.0 * avg(at_min::int), 2),
        'avg_list_rate', round(avg(gross)::numeric, 2), 'effective_incentive_pct', round((100 * sum(incentive) / NULLIF(sum(gross), 0))::numeric, 2),
        'net_rev_per_pkg', round(avg(net)::numeric, 2), 'total_rev_per_pkg', round(avg(total_rev)::numeric, 2),
        'cost_per_pkg', round(avg(c_total)::numeric, 2),
        'total_revenue', round(sum(total_rev)::numeric, 2), 'operating_profit', round((sum(total_rev) - sum(c_total))::numeric, 2),
        'operating_margin_pct', round((100 * (sum(total_rev) - sum(c_total)) / NULLIF(sum(total_rev), 0))::numeric, 2))
    FROM k CROSS JOIN tot
    GROUP BY g ORDER BY min(sk), g;
$$;
