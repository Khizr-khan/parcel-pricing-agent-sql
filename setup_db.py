"""One-time database setup: tables + SQL functions, public rates/surcharges, 5 made-up accounts, version-1 contracts.
Usage:  python setup_db.py            (uses DATABASE_URL from .env)
WARNING: drops and recreates all tables (all saved contract versions are lost).
"""
import json, os, sys
import numpy as np
import pandas as pd
import psycopg
from dotenv import load_dotenv

HERE = os.path.dirname(os.path.abspath(__file__))
PRODUCTS = ["OB/3P SP", "IB/RB SP", "FHD"]
ZONES = [2, 3, 4, 5, 6, 7, 8]

# ---------- public 2026 surcharges by zone band ----------
SURCHARGES = {
    "Residential delivery (FHD)": [6.45] * 4, "DAS Commercial": [4.45] * 4, "DAS Extended Commercial": [5.55] * 4,
    "DAS Residential": [6.60] * 4, "DAS Extended Residential": [8.80] * 4, "DAS Remote": [16.75] * 4,
    "AHS Dimension": [29.50, 32.75, 38.50, 40.75], "AHS Weight": [46.00, 50.25, 56.25, 58.75],
    "Oversize": [255, 275, 320, 330],
}

# ---------- made-up cost model ----------
COSTS = {"pickup OB/3P SP": 1.8, "pickup IB/RB SP": 3.0, "pickup FHD": 1.8, "linehaul fixed": 1.2,
         "linehaul per lb per zone": 0.135, "delivery commercial": 3.0, "delivery residential": 8.3,
         "delivery extra DAS": 4.0, "delivery extra DAS Extended": 6.5, "delivery extra DAS Remote": 15.0,
         "delivery extra AHS": 40.0, "delivery extra oversize": 200.0, "other": 0.9, "fixed": 2.4}

# ---------- 5 made-up accounts ----------
# adv: packages/day per product; lb: median actual weight per product; box: box volume per lb (bigger = bulkier);
# zp: zone mix 2..8; disc: base discount % by zone 2..8 per product; red: surcharge reductions %; minc: minimum charges
ACCOUNTS = [
    dict(id="ACME01", name="Acme Home Goods", segment="E-commerce",
         desc="Online home goods seller; mostly residential (FHD) parcels.", seed=7,
         adv={"OB/3P SP": 18, "IB/RB SP": 7, "FHD": 45}, lb={"OB/3P SP": 5, "IB/RB SP": 5, "FHD": 3}, box=(140, 260),
         zp=[.08, .12, .18, .22, .16, .14, .10],
         disc={"OB/3P SP": [32, 35, 35, 38, 38, 40, 40], "IB/RB SP": [25, 28, 28, 30, 30, 32, 32], "FHD": [28, 30, 30, 33, 33, 36, 36]},
         red={"Residential delivery (FHD)": 40, "DAS Commercial": 30, "DAS Extended Commercial": 30, "DAS Residential": 30,
              "DAS Extended Residential": 30, "DAS Remote": 0, "AHS Dimension": 10, "AHS Weight": 10, "Oversize": 0},
         minc={"OB/3P SP": 10.50, "IB/RB SP": 10.50, "FHD": 10.00}),
    dict(id="BOLT02", name="Bolt Industrial Supply", segment="B2B distribution",
         desc="Industrial parts distributor; heavier business-to-business parcels, mostly regional.", seed=11,
         adv={"OB/3P SP": 55, "IB/RB SP": 8, "FHD": 5}, lb={"OB/3P SP": 12, "IB/RB SP": 10, "FHD": 6}, box=(120, 200),
         zp=[.20, .22, .20, .15, .10, .08, .05],
         disc={"OB/3P SP": [40, 42, 42, 44, 44, 45, 45], "IB/RB SP": [30, 32, 32, 34, 34, 35, 35], "FHD": [20, 22, 22, 24, 24, 25, 25]},
         red={"Residential delivery (FHD)": 20, "DAS Commercial": 50, "DAS Extended Commercial": 40, "DAS Residential": 20,
              "DAS Extended Residential": 20, "DAS Remote": 10, "AHS Dimension": 25, "AHS Weight": 25, "Oversize": 10},
         minc={"OB/3P SP": 11.00, "IB/RB SP": 11.00, "FHD": 11.50}),
    dict(id="CRES03", name="Crestline Apparel", segment="Apparel, returns-heavy",
         desc="Fashion retailer with a large share of customer returns (IB/RB).", seed=21,
         adv={"OB/3P SP": 10, "IB/RB SP": 35, "FHD": 15}, lb={"OB/3P SP": 2, "IB/RB SP": 2, "FHD": 2}, box=(180, 320),
         zp=[.06, .10, .16, .22, .18, .16, .12],
         disc={"OB/3P SP": [30, 32, 32, 35, 35, 37, 37], "IB/RB SP": [35, 37, 37, 40, 40, 42, 42], "FHD": [25, 27, 27, 30, 30, 32, 32]},
         red={"Residential delivery (FHD)": 35, "DAS Commercial": 25, "DAS Extended Commercial": 25, "DAS Residential": 25,
              "DAS Extended Residential": 25, "DAS Remote": 0, "AHS Dimension": 0, "AHS Weight": 0, "Oversize": 0},
         minc={"OB/3P SP": 10.00, "IB/RB SP": 9.75, "FHD": 9.75}),
    dict(id="DELT04", name="Delta Furniture Direct", segment="Bulky goods",
         desc="Furniture and home decor sold online; heavy, bulky parcels shipped far.", seed=31,
         adv={"OB/3P SP": 8, "IB/RB SP": 3, "FHD": 20}, lb={"OB/3P SP": 25, "IB/RB SP": 20, "FHD": 25}, box=(200, 330),
         zp=[.04, .08, .14, .20, .20, .18, .16],
         disc={"OB/3P SP": [28, 30, 30, 33, 33, 35, 35], "IB/RB SP": [22, 24, 24, 26, 26, 28, 28], "FHD": [26, 28, 28, 31, 31, 34, 34]},
         red={"Residential delivery (FHD)": 30, "DAS Commercial": 20, "DAS Extended Commercial": 20, "DAS Residential": 20,
              "DAS Extended Residential": 20, "DAS Remote": 0, "AHS Dimension": 35, "AHS Weight": 35, "Oversize": 15},
         minc={"OB/3P SP": 12.00, "IB/RB SP": 12.00, "FHD": 12.00}),
    dict(id="EVER05", name="Evergreen Craft Co.", segment="Small business",
         desc="Small online craft shop; light parcels, low volume, small discounts.", seed=41,
         adv={"OB/3P SP": 3, "IB/RB SP": 1, "FHD": 8}, lb={"OB/3P SP": 2, "IB/RB SP": 2, "FHD": 1.5}, box=(150, 280),
         zp=[.10, .14, .18, .20, .16, .12, .10],
         disc={"OB/3P SP": [15, 16, 16, 18, 18, 20, 20], "IB/RB SP": [12, 13, 13, 15, 15, 16, 16], "FHD": [15, 16, 16, 18, 18, 20, 20]},
         red={"Residential delivery (FHD)": 15, "DAS Commercial": 0, "DAS Extended Commercial": 0, "DAS Residential": 0,
              "DAS Extended Residential": 0, "DAS Remote": 0, "AHS Dimension": 0, "AHS Weight": 0, "Oversize": 0},
         minc={"OB/3P SP": 11.50, "IB/RB SP": 11.50, "FHD": 11.00}),
]


def make_shipments(a):
    """Raw shipments only (no pricing). Same generator as the first project; ACME01 reproduces its data exactly."""
    rng = np.random.default_rng(a["seed"])
    hol = pd.to_datetime(["2026-01-01", "2026-05-25", "2026-07-03", "2026-09-07", "2026-11-26", "2026-12-25"])
    days = pd.bdate_range("2026-01-01", "2026-12-31").difference(hol)
    season = {1: 1.0, 2: .9, 3: .95, 4: .95, 5: 1.0, 6: .95, 7: .9, 8: .95, 9: 1.0, 10: 1.05, 11: 1.3, 12: 1.45}
    rows = []
    for d in days:
        for prod, adv in a["adv"].items():
            f = season[d.month] * (1.3 if prod.startswith("IB") and d.month == 1 else 1)
            for _ in range(rng.poisson(adv * f)):
                lb = rng.lognormal(np.log(a["lb"][prod]), .9)
                rows.append((d.date(), prod, rng.choice(ZONES, p=a["zp"]), float(np.clip(round(lb, 1), .5, 150))))
    df = pd.DataFrame(rows, columns=["ship_date", "product", "zone", "actual_lb"])
    v = df.actual_lb * rng.uniform(*a["box"], len(df))
    L = np.clip(v ** (1 / 3) * rng.uniform(1.1, 1.6, len(df)), 6, 70)
    W = np.sqrt(v / L) * rng.uniform(.8, 1.1, len(df))
    df["l_in"], df["w_in"] = L.round().astype(int), np.maximum(W.round(), 2).astype(int)
    df["h_in"] = np.maximum((v / (df.l_in * df.w_in)).round(), 2).astype(int)
    df["residential"] = df["product"] == "FHD"
    p = np.where(df.residential.values[:, None], [.12, .05, .01], [.06, .02, .0])
    u = rng.random(len(df))
    df["das_type"] = np.select([u < p[:, 0], u < p[:, 0] + p[:, 1], u < p[:, :3].sum(1)],
                               ["DAS", "DAS Extended", "DAS Remote"], "none")
    df.insert(0, "package_id", [f"{a['id']}-{i:06d}" for i in range(1, len(df) + 1)])
    return df


def contract_rows(a):
    """Version-1 contract: 5 weight breaks per product; lighter breaks get a little less discount."""
    breaks = [(1, 5), (6, 10), (11, 20), (21, 50), (51, 150)]
    out = []
    for p in PRODUCTS:
        for i, (lo, hi) in enumerate(breaks):
            for k, z in enumerate(ZONES):
                out.append((p, i, lo, hi, z, round(max(a["disc"][p][k] + 2.0 * (i - 2), 0), 1), False))
    return out


def main():
    load_dotenv(os.path.join(HERE, ".env"))
    url = os.environ.get("DATABASE_URL")
    if not url:
        sys.exit("DATABASE_URL not found in .env")
    with psycopg.connect(url, autocommit=True) as con:
        print("creating tables and SQL functions...")
        con.execute(open(os.path.join(HERE, "schema.sql"), encoding="utf-8").read())
        con.execute(open(os.path.join(HERE, "migrations.sql"), encoding="utf-8").read())
        con.execute(open(os.path.join(HERE, "functions.sql"), encoding="utf-8").read())

        rates = pd.read_csv(os.path.join(HERE, "list_rates_2026.csv"))
        with con.cursor().copy("COPY list_rates (lb, zone, rate) FROM STDIN") as cp:
            for _, r in rates.iterrows():
                for z in ZONES:
                    cp.write_row((int(r.lb), z, float(r[f"z{z}"])))
        with con.cursor().copy("COPY surcharge_list (surcharge, band, amount) FROM STDIN") as cp:
            for n, amounts in SURCHARGES.items():
                for b, amt in enumerate(amounts):
                    cp.write_row((n, b, amt))
        con.execute("INSERT INTO pricing_defaults VALUES ('dim_divisor', 139), ('fuel_pct', 25) ON CONFLICT DO NOTHING")
        with con.cursor().copy("COPY cost_params (param, value) FROM STDIN") as cp:
            for k, v in COSTS.items():
                cp.write_row((k, v))

        for a in ACCOUNTS:
            con.execute("INSERT INTO accounts VALUES (%s, %s, %s, %s)", (a["id"], a["name"], a["segment"], a["desc"]))
            df = make_shipments(a)
            cols = ["package_id", "ship_date", "product", "zone", "actual_lb", "l_in", "w_in", "h_in", "residential", "das_type"]
            with con.cursor().copy(f"COPY shipments (account_id, {', '.join(cols)}) FROM STDIN") as cp:
                for r in df[cols].itertuples(index=False):
                    cp.write_row((a["id"], *[x.item() if hasattr(x, "item") else x for x in r]))
            con.execute("SELECT derive_shipments(%s)", (a["id"],))          # billable weight, list rate, costs: in SQL
            cid = con.execute("INSERT INTO contracts (account_id, kind, version, fuel_pct, created_by, note) "
                              "VALUES (%s, 'current', 1, 25, 'setup', 'starting contract') RETURNING contract_id", (a["id"],)).fetchone()[0]
            with con.cursor().copy("COPY contract_discounts (contract_id, product, ord, from_lb, to_lb, zone, pct, locked) FROM STDIN") as cp:
                for row in contract_rows(a):
                    cp.write_row((cid, *row))
            for p, v in a["minc"].items():
                con.execute("INSERT INTO contract_min_charge VALUES (%s, %s, %s)", (cid, p, v))
            for n, v in a["red"].items():
                con.execute("INSERT INTO contract_reductions VALUES (%s, %s, %s)", (cid, n, v))
            for p in PRODUCTS:
                con.execute("INSERT INTO contract_dim_divisor VALUES (%s, %s, 139)", (cid, p))
            print(f"  {a['id']} {a['name']}: {len(df):,} packages")
        n = con.execute("SELECT count(*) FROM shipments").fetchone()[0]
        print(f"done: {len(ACCOUNTS)} accounts, {n:,} packages")


if __name__ == "__main__":
    main()
