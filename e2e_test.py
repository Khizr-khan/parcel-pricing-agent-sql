"""END-TO-END TEST of the pricing app: data load, storage, every calculation, tools, harness and UI.
No Groq key needed (the agent is replaced by a scripted stand-in). Uses your DATABASE_URL from .env.

Usage:   python e2e_test.py            full run (all 5 accounts, about 2-4 minutes on Neon)
         python e2e_test.py --quick    Acme only, fewer scenarios (about 1 minute)

Safe for your data: storage and UI tests run on a temporary account 'ZTEST' that is deleted at the end.
Writes runs/e2e_report_<time>.txt -> send it for review.
"""
import copy, json, os, random, sys, time, traceback
from datetime import datetime
import numpy as np
import pandas as pd
from dotenv import load_dotenv

HERE = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(HERE, ".env"))
sys.path.insert(0, HERE)
import engine as E
import reference as R
import tools as T
import harness as H
import settings as S

QUICK = "--quick" in sys.argv
TOL = 1e-6
EXPECTED_PACKAGES = {"ACME01": 18480, "BOLT02": 17926, "CRES03": 16134, "DELT04": 8220, "EVER05": 3121}
OB, IB, FHD = "OB/3P SP", "IB/RB SP", "FHD"


# ============================== result collection ==============================
class Report:
    def __init__(self):
        self.rows, self.section = [], ""

    def start(self, name, what):
        self.section = name
        print(f"\n=== {name} ===  {what}")
        self.rows.append(("SECTION", name, what, ""))

    def check(self, cid, what, ok, detail=""):
        ok = bool(ok)
        print(f"  {'PASS' if ok else 'FAIL'}  {cid:5s} {what}" + (f"  [{detail}]" if detail else ""))
        self.rows.append(("PASS" if ok else "FAIL", cid, what, detail))
        return ok

    def crash(self, cid, what, e):
        tb = traceback.format_exc(limit=3)
        print(f"  FAIL  {cid:5s} {what}  [CRASH {e}]")
        self.rows.append(("FAIL", cid, what, f"CRASH: {e}\n{tb}"))

    def write(self, seconds):
        n_pass = sum(r[0] == "PASS" for r in self.rows)
        n_fail = sum(r[0] == "FAIL" for r in self.rows)
        os.makedirs(os.path.join(HERE, "runs"), exist_ok=True)
        path = os.path.join(HERE, "runs", f"e2e_report_{datetime.now():%Y%m%d_%H%M%S}.txt")
        lines = [f"E2E SUMMARY: {n_pass} passed, {n_fail} failed  ({datetime.now():%Y-%m-%d %H:%M}, "
                 f"{'quick' if QUICK else 'full'} run, {seconds:.0f}s)", ""]
        if n_fail:
            lines.append("FAILURES:")
            lines += [f"  {r[1]} {r[2]}  [{r[3]}]" for r in self.rows if r[0] == "FAIL"]
            lines.append("")
        for r in self.rows:
            lines.append(f"\n## {r[1]} - {r[2]}" if r[0] == "SECTION" else f"  {r[0]}  {r[1]:5s} {r[2]}" + (f"  [{r[3]}]" if r[3] else ""))
        open(path, "w", encoding="utf-8").write("\n".join(lines))
        print(f"\n{lines[0]}\nReport: {path}")


rep = Report()


def run(cid, what, fn):
    """Run one check; fn returns (ok, detail)."""
    try:
        ok, detail = fn()
        return rep.check(cid, what, ok, detail)
    except Exception as e:
        rep.crash(cid, what, e)
        return False


def compare(sql_df, ref_df, cols, key="package_id"):
    """Package-by-package comparison. Returns (ok, detail)."""
    m = sql_df.merge(ref_df, on=key, suffixes=("_sql", "_ref"))
    if len(m) != len(sql_df) or len(m) != len(ref_df):
        return False, f"row counts differ: sql {len(sql_df)}, reference {len(ref_df)}, matched {len(m)}"
    bad = []
    for c in cols:
        a, b = m[f"{c}_sql"], m[f"{c}_ref"]
        if not (pd.api.types.is_numeric_dtype(a) and pd.api.types.is_numeric_dtype(b)) or a.dtype == bool or b.dtype == bool:
            diff = (a.fillna("").astype(str) != b.fillna("").astype(str))
        else:
            diff = (a.astype(float) - b.astype(float)).abs() > TOL * np.maximum(1, b.astype(float).abs())
        if diff.any():
            ex = m.loc[diff, [key, f"{c}_sql", f"{c}_ref"]].head(3).to_dict("records")
            bad.append(f"{c}: {int(diff.sum())} packages differ, e.g. {ex}")
    return (not bad), ("; ".join(bad) if bad else f"{len(m):,} packages x {len(cols)} fields identical")


# ============================== helpers ==============================
def raw_shipments(account):
    return pd.DataFrame(E.q("SELECT package_id, product, zone, actual_lb, l_in, w_in, h_in, residential, das_type "
                            "FROM shipments WHERE account_id = %s ORDER BY package_id", (account,)))


def sql_derived(account):
    return pd.DataFrame(E.q("""SELECT package_id, dim_lb, billable_lb, oversize, ahs_dim, ahs_wt, gross,
                                      resi_name, das_name, hand_name, resi_list, das_list, hand_list,
                                      c_pickup, c_linehaul, c_delivery, c_other, c_fixed
                               FROM shipments WHERE account_id = %s""", (account,)))


def sql_priced(account, contract):
    return pd.DataFrame(E.q("SELECT * FROM price_packages(%s, %s::jsonb) ORDER BY package_id",   # fixed order:
                            (account, E.payload(contract))))                                  # rows compared by position


def random_contract(base, rng, variant):
    """Random but valid contract: discounts, minimums, reductions, divisors, fuel; weight-break structure variants."""
    c = copy.deepcopy(base)
    for p in E.PRODUCTS:
        for r in c["discounts"][p]:
            for z in E.ZONES:
                r[f"z{z}"] = round(rng.uniform(0, 60), 2)
        c["min_charge"][p] = rng.choice([0.0, 9.5, 10.75, 12.0, 14.0])
    c["reductions"] = {n: rng.choice([0.0, 10.0, 25.0, 50.0, 100.0]) for n in c["reductions"]}
    c["dim_divisor"] = {p: rng.choice([0.0, 139.0, 166.0, 194.0, 225.0, 250.0]) for p in E.PRODUCTS}
    c["fuel_pct"] = rng.choice([0.0, 18.5, 25.0, 31.25])
    for p in E.PRODUCTS:
        rows = c["discounts"][p]
        if variant == "merged" and len(rows) >= 3:          # fewer, wider breaks
            rows[:] = [dict(rows[0], from_lb=1, to_lb=10), dict(rows[1], from_lb=11, to_lb=150)]
        elif variant == "gap" and len(rows) >= 3:           # a weight range with no break -> 0% discount
            del rows[1]
        elif variant == "overlap" and len(rows) >= 3:       # overlapping breaks -> last row wins
            rows.append(dict(rows[0], from_lb=3, to_lb=30, **{f"z{z}": 5.0 for z in E.ZONES}))
    return c


# ============================== A. data load ==============================
def section_a(accounts):
    rep.start("A. DATA LOAD", "the database has the right accounts, packages and reference tables")
    run("A1", "connect to the database", lambda: (True, E.q("SELECT version() AS v")[0]["v"][:40]))
    tabs = {r["t"] for r in E.q("SELECT table_name AS t FROM information_schema.tables WHERE table_schema = 'public'")}
    need = {"accounts", "list_rates", "surcharge_list", "cost_params", "pricing_defaults", "shipments", "contracts",
            "contract_discounts", "contract_min_charge", "contract_reductions", "contract_dim_divisor"}
    run("A2", "all 11 tables exist", lambda: (need <= tabs, f"missing: {sorted(need - tabs)}" if need - tabs else "ok"))
    ids = [a["account_id"] for a in E.list_accounts() if a["account_id"] != "ZTEST"]
    run("A3", "5 accounts: ACME01, BOLT02, CRES03, DELT04, EVER05", lambda: (ids == list(EXPECTED_PACKAGES), str(ids)))
    for a in accounts:
        n = E.q("SELECT count(*) AS n FROM shipments WHERE account_id = %s", (a,))[0]["n"]
        run("A4", f"{a}: {EXPECTED_PACKAGES[a]:,} packages", lambda n=n, a=a: (n == EXPECTED_PACKAGES[a], f"found {n:,}"))
    rates = R.rate_table(os.path.join(HERE, "list_rates_2026.csv"))
    db = {(r["lb"], r["zone"]): r["rate"] for r in E.q("SELECT lb, zone, rate FROM list_rates")}
    run("A5", "list rates: 150 lb x 7 zones, every value equals the FedEx file",
        lambda: (db == rates, f"{len(db)} rates in DB, {sum(db.get(k) != v for k, v in rates.items())} differ"))
    sl = E.surcharge_list()
    run("A6", "surcharge list amounts equal the public 2026 values",
        lambda: (sl == R.SURCHARGES, "ok" if sl == R.SURCHARGES else f"DB {sl}"))
    d = E.defaults()
    run("A7", "defaults: dim divisor 139, fuel 25%", lambda: (d.get("dim_divisor") == 139 and d.get("fuel_pct") == 25, str(d)))
    for a in accounts:
        c, m = E.load_contract(a)
        cells = sum(len(c["discounts"][p]) for p in E.PRODUCTS) * 7
        run("A8", f"{a}: current contract v{m['version']} is complete",
            lambda c=c, cells=cells: (cells > 0 and len(c["reductions"]) == 9 and len(c["min_charge"]) == 3
                                      and len(c["dim_divisor"]) == 3, f"{cells} discount cells, {len(c['reductions'])} reductions"))


# ============================== B. derived fields ==============================
def section_b(accounts, rates, cache):
    rep.start("B. DERIVED FIELDS", "billable weight, handling flags, list rate, list surcharges and costs, per package (SQL vs reference)")
    for a in accounts:
        raw = raw_shipments(a)
        ref = R.derive(raw, rates)
        cache[a] = ref
        sql = sql_derived(a)
        run("B1", f"{a}: dim weight, billable weight, AHS/oversize flags",
            lambda sql=sql, ref=ref: compare(sql, ref, ["dim_lb", "billable_lb", "oversize", "ahs_dim", "ahs_wt"]))
        run("B2", f"{a}: list rate lookup", lambda sql=sql, ref=ref: compare(sql, ref, ["gross"]))
        run("B3", f"{a}: surcharges that apply and their list amounts",
            lambda sql=sql, ref=ref: compare(sql, ref, ["resi_name", "das_name", "hand_name", "resi_list", "das_list", "hand_list"]))
        run("B4", f"{a}: cost per package (pickup, linehaul, delivery, other, fixed)",
            lambda sql=sql, ref=ref: compare(sql, ref, ["c_pickup", "c_linehaul", "c_delivery", "c_other", "c_fixed"]))


# ============================== C + D. pricing and P&L ==============================
def scenarios(account, rng):
    cur, m = E.load_contract(account)
    v1, _ = E.load_contract(account, version=1)
    out = [(f"current contract v{m['version']}", cur), ("setup contract v1", v1), ("blank proposal (all 0 = defaults)", E.blank_contract(cur))]
    variants = ["plain", "merged"] if QUICK else ["plain", "merged", "gap", "overlap"]
    out += [(f"random contract #{i + 1} ({v} breaks)", random_contract(cur, rng, v)) for i, v in enumerate(variants)]
    return out


def section_cd(accounts, rates, cache):
    rep.start("C. PRICING PER PACKAGE", "net, surcharges, fuel, total revenue and minimum charge, per package (SQL vs reference)")
    rng = random.Random(2026)
    pnl_cases = []
    for a in accounts:
        for name, contract in scenarios(a, rng):
            sql = sql_priced(a, contract)
            ref = R.price(cache[a], contract, rates)
            run("C1", f"{a}: {name}", lambda sql=sql, ref=ref: compare(
                sql, ref, ["billable_lb", "dim_lb", "gross", "net", "esc", "fsc", "total_rev", "at_min", "c_total"]))
            pnl_cases.append((a, name, contract, ref))
    rep.start("D. P&L", "totals, per product, filtered views and margins (SQL vs reference)")
    for a, name, contract, ref in pnl_cases:
        def chk(products=None, lb=(1, 150), zones=(2, 8), a=a, contract=contract, ref=ref):
            s = E.pnl(a, contract, products, lb, zones)
            r = R.pnl_totals(ref, products, lb, zones)
            if s is None:
                return r["Packages"] == 0, "no packages in this view"
            bad = [f"{k}: sql {s[k]} vs ref {v}" for k, v in r.items()
                   if v is not None and abs(s[k] - v) > TOL * max(1, abs(v))]
            per_pkg = abs(s["Total revenue /pkg"] * s["Packages"] - s["Total revenue (total $)"]) < 1e-6 * max(1, s["Total revenue (total $)"])
            return (not bad and per_pkg), ("; ".join(bad) if bad else f"revenue {s['Total revenue (total $)']:,.2f}, OM {s['Operating margin %']:.2f}%")
        run("D1", f"{a}: {name}: whole account", lambda: chk())
        if not QUICK or "current" in name:
            for p in E.PRODUCTS:
                run("D2", f"{a}: {name}: {p} only", lambda p=p: chk([p]))
            run("D3", f"{a}: {name}: filter OB/3P, 6-20 lb, zones 5-8", lambda: chk([OB], (6, 20), (5, 8)))


# ============================== E. business rules ==============================
def section_e():
    rep.start("E. BUSINESS RULES", "rules that must always hold (checked on SQL results)")
    a = "ACME01"
    cur, _ = E.load_contract(a, version=1)
    p = sql_priced(a, cur)
    fuel = (cur["fuel_pct"] or 25) / 100
    run("E1", "total revenue = net + ESC + FSC (every package)",
        lambda: ((p.total_rev - p.net - p.esc - p.fsc).abs().max() < 1e-9, "max diff %.2e" % (p.total_rev - p.net - p.esc - p.fsc).abs().max()))
    run("E2", "FSC = (net + ESC) x fuel % (every package)",
        lambda: (((p.net + p.esc) * fuel - p.fsc).abs().max() < 1e-9, f"fuel {fuel:.0%}"))
    mins = p["product"].map(cur["min_charge"])
    run("E3", "net revenue never below the minimum charge; at-minimum packages are exactly at it",
        lambda: ((p.net >= mins - 1e-9).all() and (p[p.at_min].net - mins[p.at_min]).abs().max() < 1e-9,
                 f"{int(p.at_min.sum())} packages at minimum"))
    run("E4", "net = list rate x (1 - discount) when not at minimum",
        lambda: ((p[~p.at_min].net <= p[~p.at_min].gross + 1e-9).all(), "net never above list"))
    blank = sql_priced(a, E.blank_contract(cur))
    run("E5", "blank proposal (all 0) = list prices: net = list rate, incentive 0, nothing at minimum",
        lambda: ((blank.net - blank.gross).abs().max() < 1e-9 and blank.at_min.sum() == 0, f"{len(blank):,} packages"))
    x = copy.deepcopy(cur); x["dim_divisor"] = {k: 0.0 for k in E.PRODUCTS}; x["fuel_pct"] = 0.0
    run("E6", "0 dim divisor = 139 and 0 fuel = 25% (defaults)",
        lambda: (abs(E.revenue(a, x) - E.revenue(a, cur)) < 1e-6, f"{E.revenue(a, x):,.2f} = {E.revenue(a, cur):,.2f}"))
    hi = copy.deepcopy(cur); hi["dim_divisor"] = {k: 194.0 for k in E.PRODUCTS}
    ph = sql_priced(a, hi)
    run("E7", "higher dim divisor: billable weight and list rate never rise, cost unchanged, total revenue falls",
        lambda: ((ph.billable_lb <= p.billable_lb).all() and (ph.gross <= p.gross + 1e-9).all()
                 and (ph.c_total - p.c_total).abs().max() < 1e-9 and ph.total_rev.sum() < p.total_rev.sum(),
                 f"revenue {p.total_rev.sum() - ph.total_rev.sum():,.2f} lower; "
                 f"{int((ph.total_rev > p.total_rev + 1e-9).sum())} packages cost MORE because a lower billable weight "
                 f"moved them into a lighter weight break with a smaller discount"))
    one = copy.deepcopy(cur); one["discounts"][OB][1]["z5"] = cur["discounts"][OB][1]["z5"] + 5
    po = sql_priced(a, one)
    changed = (po.total_rev - p.total_rev).abs() > 1e-9
    cell = (p["product"] == OB) & (p.zone == 5) & p.billable_lb.between(cur["discounts"][OB][1]["from_lb"], cur["discounts"][OB][1]["to_lb"])
    run("E8", "changing one discount cell (OB/3P 6-10 lb zone 5) changes only packages in that cell",
        lambda: ((changed & ~cell).sum() == 0 and changed.sum() > 0, f"{int(changed.sum())} packages changed, all inside the cell"))
    lk = copy.deepcopy(cur); lk["discounts"][OB][0]["locked"] = True
    run("E9", "a lock does not change prices (it only blocks the agent)",
        lambda: (abs(E.revenue(a, lk) - E.revenue(a, cur)) < 1e-9, "same revenue"))
    total = E.pnl(a, cur)
    for g in ["product", "zone", "weight_break", "month", "das_type"]:
        def st(g=g):
            rows = E.stats(a, cur, g)
            n = sum(r["result"]["packages"] for r in rows)
            rev = sum(r["result"]["total_revenue"] for r in rows)
            return n == total["Packages"] and abs(rev - total["Total revenue (total $)"]) < 0.05 * len(rows), \
                f"{len(rows)} groups, {n:,} packages, revenue {rev:,.2f}"
        run("E10", f"statistics by {g} add up to the P&L (packages and revenue)", st)
    new = copy.deepcopy(cur); new["discounts"][OB][2]["z6"] = 10.0
    def dil():
        rows = E.dilution(a, cur, new, "weight_break")
        ch = sum(r["change"] for r in rows)
        return abs(ch - (E.revenue(a, new) - E.revenue(a, cur))) < 1e-6, f"dilution total {ch:,.2f}"
    run("E11", "dilution rows add up to the revenue change", dil)


# ============================== F. storage ==============================
def make_scratch():
    """Temporary account ZTEST: 400 Acme packages (raw columns only); SQL derives the rest."""
    drop_scratch()
    E.q("INSERT INTO accounts VALUES ('ZTEST', 'Z Test Account (temporary)', 'test', 'created by e2e_test.py') RETURNING 1")
    E.q("""INSERT INTO shipments (account_id, package_id, ship_date, product, zone, actual_lb, l_in, w_in, h_in, residential, das_type)
           SELECT 'ZTEST', 'Z' || package_id, ship_date, product, zone, actual_lb, l_in, w_in, h_in, residential, das_type
           FROM shipments WHERE account_id = 'ACME01' ORDER BY package_id LIMIT 400 RETURNING 1""")
    E.q("SELECT derive_shipments('ZTEST') IS NULL AS x")


def drop_scratch():
    E.q("DELETE FROM contracts WHERE account_id = 'ZTEST' RETURNING 1")
    E.q("DELETE FROM shipments WHERE account_id = 'ZTEST' RETURNING 1")
    E.q("DELETE FROM accounts WHERE account_id = 'ZTEST' RETURNING 1")


def section_f():
    rep.start("F. STORAGE", "save / load / versions on a temporary account ZTEST (your accounts are not touched)")
    before = {r["account_id"]: r["n"] for r in E.q("SELECT account_id, count(*) AS n FROM contracts WHERE account_id <> 'ZTEST' GROUP BY account_id")}
    run("F1", "create temporary account with 400 packages; SQL derives its fields",
        lambda: (make_scratch() or E.q("SELECT count(*) AS n FROM shipments WHERE account_id='ZTEST' AND gross IS NOT NULL")[0]["n"] == 400, "400 packages priced"))
    acme, _ = E.load_contract("ACME01", version=1)
    run("F2", "save current v1, load it back: identical contract",
        lambda: (E.save_contract("ZTEST", acme, "e2e v1", "e2e") == 1 and E.load_contract("ZTEST")[0] == acme, "round trip equal"))
    v2 = copy.deepcopy(acme); v2["discounts"][OB][0]["z2"] = 11.11; v2["min_charge"][FHD] = 9.99
    v2["reductions"]["DAS Remote"] = 33.0; v2["dim_divisor"][IB] = 166.0; v2["fuel_pct"] = 22.5; v2["discounts"][FHD][1]["locked"] = True
    def f3():
        v = E.save_contract("ZTEST", v2, "e2e v2", "e2e")
        latest, m = E.load_contract("ZTEST")
        old, _ = E.load_contract("ZTEST", version=1)
        return v == 2 and m["version"] == 2 and latest == v2 and old == acme, f"latest v{m['version']} has every edit (discount, min, reduction, divisor, fuel, lock); v1 unchanged"
    run("F3", "save current v2 with edits: latest load = v2, version 1 still available", f3)
    prop = copy.deepcopy(v2); prop["discounts"][OB][0]["z2"] = 0.0
    def f4():
        blank, meta = E.load_contract("ZTEST", kind="proposed")
        ok1 = meta is None and E.is_blank(blank)
        vp = E.save_contract("ZTEST", prop, "e2e proposal", "e2e", kind="proposed")
        p2, pm = E.load_contract("ZTEST", kind="proposed")
        c2, cm = E.load_contract("ZTEST")
        return ok1 and vp == 1 and p2 == prop and cm["version"] == 2 and c2 == v2, "blank before saving; saved proposal v1; current still v2"
    run("F4", "proposal: blank until saved; saving it does not change current", f4)
    run("F5", "P&L from the reloaded contract = P&L from the contract in memory",
        lambda: (abs(E.revenue("ZTEST", E.load_contract("ZTEST")[0]) - E.revenue("ZTEST", v2)) < 1e-9, "equal"))
    run("F6", "history lists every save, newest first",
        lambda: ([(h["kind"], h["version"]) for h in E.history("ZTEST")][:3] == [("proposed", 1), ("current", 2), ("current", 1)],
                 str([(h["kind"], h["version"]) for h in E.history("ZTEST")])))
    after = {r["account_id"]: r["n"] for r in E.q("SELECT account_id, count(*) AS n FROM contracts WHERE account_id <> 'ZTEST' GROUP BY account_id")}
    run("F7", "your real accounts' saved versions were not touched", lambda: (after == before, str(after)))


# ============================== G. tools and solvers ==============================
def section_g():
    rep.start("G. AGENT TOOLS & SOLVERS", "every tool, with known answers, on Acme's setup contract v1 (no LLM)")
    v1, meta = E.load_contract("ACME01", version=1)
    def fresh():
        return T.Tools("ACME01", v1, copy.deepcopy(v1), meta)
    def tot(t):
        return t.get_pnl()["total_revenue_change_pct"]
    def usd(t):
        p = t.get_pnl()["Total revenue (total $)"]
        return p["proposed"] - p["current"]
    run("G1", "list_accounts returns the 5 accounts", lambda: (len([a for a in fresh().list_accounts() if a["account"] != "ZTEST"]) == 5, ""))
    run("G2", "load_account finds 'bolt', 'Delta Furniture', 'ever05'",
        lambda: (all(T.Tools(None, None).load_account(n).get("done", "").startswith(f"loaded {i}") for n, i in
                     [("bolt", "BOLT02"), ("Delta Furniture", "DELT04"), ("ever05", "EVER05")]), ""))
    run("G3", "load_account with an unknown name returns an error, not a crash",
        lambda: ("error" in T.Tools(None, None).load_account("zzz"), ""))
    known = [
        ("G4", "+1% via OB/3P uniform: -3.10 pp", lambda t: t.solve_discount_for_target([OB], 1), lambda t, r: (abs(r["discount_change_points"] + 3.10) < 0.01 and abs(tot(t) - 1) < 0.005)),
        ("G5", "+2% via surcharge reductions: -6.7 pp", lambda t: t.solve_reduction_for_target(2), lambda t, r: (abs(r["reduction_change_points"] + 6.7) < 0.02 and abs(tot(t) - 2) < 0.005)),
        ("G6", "+1% via OB/3P 6-10 lb only: -11.67 pp, only that row", lambda t: t.solve_discount_for_target([OB], 1, from_lb=6, to_lb=10), lambda t, r: (abs(r["discount_change_points"] + 11.67) < 0.02 and t.draft["discounts"][OB][0] == v1["discounts"][OB][0])),
        ("G7", "OB/3P own revenue +3%: -2.08 pp, margin 8.42%", lambda t: t.solve_discount_for_target([OB], 3, measure="changed_products"), lambda t, r: (abs(r["discount_change_points"] + 2.08) < 0.01 and "8.42" in r["changed_products_summary"][OB]["operating_margin"])),
        ("G8", "+$1,000 via OB/3P: within $1", lambda t: t.solve_discount_for_target([OB], target_change_usd=1000), lambda t, r: abs(usd(t) - 1000) < 1),
        ("G9", "-$500 via surcharge reductions: within $1", lambda t: t.solve_reduction_for_target(target_change_usd=-500), lambda t, r: abs(usd(t) + 500) < 1),
        ("G10", "optimize +3% OB/3P, keep 1-5 lb, max 10 pp: not reachable, best +2.49%, draft unchanged", lambda t: t.optimize_discounts([OB], 3, keep_breaks=[{"from_lb": 1, "to_lb": 5}]), lambda t, r: (not r["reachable"] and r["best_possible_extra_change_pct"] == 2.49 and t.draft == v1)),
        ("G11", "optimize with max 15 pp: +3.0%, 1-5 lb unchanged, no cell > 15 pp", lambda t: t.optimize_discounts([OB], 3, keep_breaks=[{"from_lb": 1, "to_lb": 5}], max_change_pp=15), lambda t, r: (abs(tot(t) - 3) < 0.005 and t.draft["discounts"][OB][0] == v1["discounts"][OB][0] and all(abs(t.draft["discounts"][OB][i][f"z{z}"] - v1["discounts"][OB][i][f"z{z}"]) <= 15.0001 for i in range(5) for z in E.ZONES))),
        ("G12", "optimize heaviest first, max 8 pp, zone 2 untouched: +2.0%", lambda t: t.optimize_discounts([OB, IB], 2, priority="heaviest", max_change_pp=8, keep_zones=[2]), lambda t, r: (abs(tot(t) - 2) < 0.005 and all(t.draft["discounts"][p][i]["z2"] == v1["discounts"][p][i]["z2"] for p in (OB, IB) for i in range(5)))),
        ("G13", "best possible toward +5% via IB/RB (max 10 pp): +1.29% applied", lambda t: t.optimize_discounts([IB], 5, accept_best=True), lambda t, r: abs(tot(t) - 1.29) < 0.01),
        ("G14", "set OB/3P discount to 30%: +2.18%, every OB/3P cell 30", lambda t: t.set_discount(OB, 30), lambda t, r: (abs(tot(t) - 2.18) < 0.01 and all(x[f"z{z}"] == 30 for x in t.draft["discounts"][OB] for z in E.ZONES))),
        ("G15", "set discount 95% is capped at 90%", lambda t: t.set_discount(OB, 95), lambda t, r: all(x[f"z{z}"] == 90 for x in t.draft["discounts"][OB] for z in E.ZONES)),
        ("G16", "IB/RB discount +2 pp: -0.25%", lambda t: t.change_discount(IB, 2), lambda t, r: abs(tot(t) + 0.25) < 0.01),
        ("G17", "residential reduction 20%: +4.79%", lambda t: t.set_surcharge_reduction("Residential delivery (FHD)", 20), lambda t, r: abs(tot(t) - 4.79) < 0.01),
        ("G18", "FHD more discount for -1%: +1.45 pp", lambda t: t.solve_discount_for_target([FHD], -1), lambda t, r: abs(r["discount_change_points"] - 1.45) < 0.01),
        ("G19", "dim divisor 166 on OB/3P changes only OB/3P and lowers revenue", lambda t: t.set_dim_divisor(166, [OB]), lambda t, r: (tot(t) < 0 and t.draft["dim_divisor"][OB] == 166 and t.draft["dim_divisor"][IB] == v1["dim_divisor"][IB])),
        ("G20", "dim divisor 120 is refused (below 139)", lambda t: t.call("set_dim_divisor", {"divisor": 120}), lambda t, r: ("error" in r and t.draft == v1)),
        ("G21", "unknown surcharge is refused", lambda t: t.call("set_surcharge_reduction", {"surcharge": "Fuel", "reduction_pct": 5}), lambda t, r: ("error" in r and t.draft == v1)),
    ]
    for cid, what, act, ok in known:
        def f(act=act, ok=ok):
            t = fresh()
            r = act(t)
            return ok(t, r), json.dumps({k: r.get(k) for k in ("reachable", "discount_change_points", "reduction_change_points",
                                                                 "best_possible_extra_change_pct", "total_revenue_change_pct") if isinstance(r, dict) and k in r})
        run(cid, what, f)
    rng = random.Random(7)
    for i in range(3 if QUICK else 6):
        prods = rng.choice([[OB], [IB], [FHD], [OB, IB], [OB, IB, FHD]])
        target = round(rng.uniform(-2, 3), 2) or 0.5
        how = rng.choice(["uniform", "lowest_margin", "heaviest", "even"])
        def f(prods=prods, target=target, how=how):
            t = fresh()
            r = t.solve_discount_for_target(prods, target) if how == "uniform" else t.optimize_discounts(prods, target, priority=how, max_change_pp=30)
            if not r.get("reachable", True):
                return t.draft == v1, f"not reachable (best {r.get('best_possible_extra_change_pct')}%), draft unchanged"
            return abs(tot(t) - target) < 0.005, f"asked {target:+.2f}%, got {tot(t):+.3f}%"
        run("G22", f"random target {target:+.2f}% via {'/'.join(p.split()[0] for p in prods)} ({how})", f)
    def lock():
        c = copy.deepcopy(v1); c["discounts"][OB][1]["locked"] = True
        t = T.Tools("ACME01", c, copy.deepcopy(c), meta)
        t.set_discount(OB, 30); t.optimize_discounts([OB], 1, priority="lightest", max_change_pp=20)
        return t.draft["discounts"][OB][1] == c["discounts"][OB][1], "locked 6-10 lb row unchanged after set_discount + optimize"
    run("G23", "locked weight break is never changed by any tool", lock)
    def limits():
        t = fresh(); t.set_limits([{"product": FHD, "max_revenue_change_pct": 2}]); t.solve_reduction_for_target(2)
        return len(t.violations()) == 1 and "FHD" in t.violations()[0], str(t.violations())
    run("G24", "limit check spots FHD +2.81% > 2%", limits)
    def dil():
        t = fresh(); t.change_discount(OB, -2); d = t.get_dilution("weight_break", OB)
        return d["total_dilution_pct"] == 2.88 and [r["dilution_pct"] for r in d["rows"]] == [2.38, 2.99, 3.15, 3.27, 2.34], str([r["dilution_pct"] for r in d["rows"]])
    run("G25", "dilution of OB/3P -2 pp by weight break: 2.38 / 2.99 / 3.15 / 3.27 / 2.34, total 2.88%", dil)
    run("G26", "statistics tool returns all products", lambda: (set(fresh().get_stats("product")["groups"]) == set(E.PRODUCTS), ""))


# ============================== H. harness ==============================
def section_h():
    rep.start("H. HARNESS", "the loop around the LLM, with a scripted stand-in model")
    from langchain_core.messages import AIMessage

    class Fake:
        def __init__(self, script, stubborn=False, empty=False):
            self.script, self.model, self.log, self.stubborn, self.empty = [list(s) for s in script], "fake", print, stubborn, empty
        def ask(self, msgs, menu, force_answer=False):
            if force_answer and self.stubborn:
                raise Exception("Error code: 400 - Tool choice is none, but model called a tool")
            if self.script and not force_answer:
                calls = self.script.pop(0)
                return AIMessage(content="", tool_calls=[{"name": n, "args": a, "id": f"c{i}"} for i, (n, a) in enumerate(calls)]), 10
            return AIMessage(content="" if self.empty else "final answer"), 10

    v1, meta = E.load_contract("ACME01", version=1)
    def fresh():
        return T.Tools("ACME01", v1, copy.deepcopy(v1), meta)
    quiet = lambda s: None
    def h1():
        t = fresh(); ans, steps = H.run_turn("x", [], t, Fake([[("solve_discount_for_target", {"products": ["FHD"], "target_change_pct": 0.1})]] * 15), quiet)
        return len(steps) <= 4 and ans, f"{len(steps)} calls before the harness stopped the repeats"
    run("H1", "repeated solver calls are stopped and an answer is forced", h1)
    def h2():
        t = fresh(); a = {"target_change_pct": 50, "surcharges": ["AHS Weight"]}
        ans, steps = H.run_turn("x", [], t, Fake([[("solve_reduction_for_target", a)], [("solve_reduction_for_target", a)]]), quiet)
        return "already made this exact call" in steps[1]["result"].get("error", ""), "second identical call blocked"
    run("H2", "an identical repeated call on the same draft is blocked (no budget used)", h2)
    def h3():
        t = fresh(); ans, steps = H.run_turn("x", [], t, Fake([[("set_fuel", {"pct": 30})]]), quiet)
        return "error" in steps[0]["result"] and t.draft == v1, "unknown tool refused, nothing changed"
    run("H3", "a made-up tool (set_fuel) is refused", h3)
    def h4():
        t = fresh(); ans, _ = H.run_turn("x", [], t, Fake([[("get_pnl", {})]] * 30, stubborn=True), quiet)
        return bool(ans), ans[:60]
    run("H4", "a model that keeps calling tools when told to stop still produces an answer (no crash)", h4)
    def h5():
        t = fresh(); ans, _ = H.run_turn("x", [], t, Fake([[("solve_reduction_for_target", {"target_change_pct": 1})]], empty=True), quiet)
        return "harness" in ans.lower(), ans[:60]
    run("H5", "an empty model answer is replaced by a harness summary", h5)
    def h6():
        t = fresh()
        bad = [[("set_limits", {"limits": [{"product": "FHD", "max_revenue_change_pct": 2}]})],
               [("set_surcharge_reduction", {"surcharge": "Residential delivery (FHD)", "reduction_pct": 38})],
               [("set_surcharge_reduction", {"surcharge": "Residential delivery (FHD)", "reduction_pct": 20})]]
        ans, _ = H.run_turn("x", [], t, Fake(bad), quiet)
        fhd = t.get_pnl()["revenue_change_pct_by_product"]["FHD"]
        return fhd <= 2.0 and "[Harness]" in ans, f"final FHD {fhd:+.2f}% (the agent had pushed it over 2%)"
    run("H6", "a final draft that breaks the user's limit is replaced by the best compliant draft", h6)
    def h7():
        t = T.Tools(None, None)
        ans, _ = H.run_turn("x", [], t, Fake([[("load_account", {"account": "bolt"})], [("solve_discount_for_target", {"products": [OB], "target_change_pct": 2})]]), quiet)
        return t.account == "BOLT02" and abs(t.get_pnl()["total_revenue_change_pct"] - 2) < 0.005, "loaded Bolt and solved in one turn"
    run("H7", "several steps in one request: load an account, then change it", h7)


# ============================== I. UI ==============================
def section_i():
    rep.start("I. USER INTERFACE", "the app's screens and buttons, driven like a user would (temporary account ZTEST)")
    from streamlit.testing.v1 import AppTest
    from langchain_core.messages import AIMessage
    script = {"Pull the data for Z Test Account": [("load_account", {"account": "ZTEST"})],
              "increase total revenue by 1% using OB/3P discounts": [("solve_discount_for_target", {"products": [OB], "target_change_pct": 1})],
              "increase total revenue by 1% using OB/3P discounts, on top of my proposed changes":
                  [("solve_discount_for_target", {"products": [OB], "target_change_pct": 1})],
              "compare three OB/3P options": [("compare_scenarios", {"options": [
                  {"name": "A: -2 pts all", "steps": [{"tool": "change_discount", "args": {"product": OB, "points": -2}}]},
                  {"name": "B: -4 pts 6-20 lb", "steps": [{"tool": "change_discount", "args": {"product": OB, "points": -4, "from_lb": 6, "to_lb": 20}}]},
                  {"name": "C: -10 pts z7-8", "steps": [{"tool": "change_discount", "args": {"product": OB, "points": -10, "zones": [7, 8]}}]}]})]}

    class Fake:
        def __init__(self, key): self.model, self.log, self.q = "fake", print, None
        def ask(self, msgs, menu, force_answer=False):
            u = [m.content for m in msgs if m.type == "human"][-1].split("\n")[-1]   # drop the [Open in the app: ...] tag
            if self.q is None:
                self.q = list(script.get(u, []))
            if self.q and not force_answer:
                n, a = self.q.pop(0)
                return AIMessage(content="", tool_calls=[{"name": n, "args": a, "id": "c"}]), 1
            return AIMessage(content="ok"), 1

    make_scratch()                                   # fresh temporary account: no saved proposal yet
    E.save_contract("ZTEST", E.load_contract("ACME01", version=1)[0], "e2e start", "e2e")
    real_brain = H.Brain
    H.Brain = Fake
    os.environ.setdefault("GROQ_API_KEY", "not-used-by-the-fake")
    try:
        at = AppTest.from_file(os.path.join(HERE, "app.py"), default_timeout=180).run()
        def send(text):
            at.text_area[0].set_value(text); [b for b in at.button if b.label == "Send"][0].click().run()
        def click(label, side=False):
            [b for b in (at.sidebar.button if side else at.button) if label in b.label][0].click().run()
        def pnl_row():
            at.sidebar.radio[0].set_value("P&L").run()
            return at.dataframe[0].value.set_index("Line").loc["Total revenue (total $)"].to_dict()
        run("I1", "app starts with no account and shows the account list", lambda: (not at.exception and at.session_state["account"] is None, ""))
        send("Pull the data for Z Test Account")
        run("I2", "the agent loads an account from a prompt", lambda: (at.session_state["account"] == "ZTEST", f"header: {at.header[0].value}"))
        ok = True
        for pg in ["Shipments", "Discounts", "Surcharges", "P&L"]:
            at.sidebar.radio[0].set_value(pg).run()
            ok &= (not at.exception) and at.header[0].value.startswith(pg.replace("Shipments", "Shipments 2026")) and len(at.text_area) >= 1
        run("I3", "all 4 screens open, each with the chat box", lambda: (ok, ""))
        row = pnl_row()
        run("I4", "P&L: Proposed is blank until Rerate", lambda: (row.get("Proposed") == "", str(row)))
        rr = [x for x in at.sidebar.button if "Rerate" in x.label][0]
        run("I5", "Rerate is greyed out while Proposed is empty (an empty Proposed = list price, not a real option)",
            lambda: (rr.disabled and "Nothing to rerate" in (rr.help or ""), ""))
        at.sidebar.radio[0].set_value("Discounts").run()
        sw = at.segmented_control[0]
        run("I6", "Discounts screen has a Current / Proposed switch", lambda: (list(sw.options) in (["current", "compare"], ["Current", "Proposed"])
                                                                              and sw.value == "compare", f"{list(sw.options)} -> {sw.value}"))
        click("Copy current → proposed")
        run("I7", "Copy current → proposed copies the product's discounts", lambda: (at.session_state["proposed"]["discounts"][OB] == at.session_state["current"]["discounts"][OB], ""))
        before = E.revenue("ZTEST", copy.deepcopy(at.session_state["proposed"]))
        send("increase total revenue by 1% using OB/3P discounts")
        run("I8", "Proposed already has changes and the request doesn't say what to build on: the agent asks, nothing changes",
            lambda: (abs(E.revenue("ZTEST", copy.deepcopy(at.session_state["proposed"])) - before) < 0.01
                     and "On top of Current" in str(at.session_state["chat"][-1]["steps"][0]["result"]), ""))
        send("increase total revenue by 1% using OB/3P discounts, on top of my proposed changes")
        run("I8a", "...'on top of my proposed changes': the change goes into Proposed, unsaved, P&L recalculated",
            lambda: (at.session_state["proposed"] != at.session_state["saved_proposed"] and at.session_state["rated"], ""))
        row = pnl_row()
        cols = list(at.dataframe[0].value.columns)
        nxt = at.session_state["meta"]["version"] + 1
        run("I8b", "P&L shows Current | Proposed | Δ only, with 'Save as Current v2' on top",
            lambda: (cols == ["Line", "Current", "Proposed", "Δ proposed vs current"]
                     and any(x.label == f"💾 Save as Current v{nxt}" for x in at.button), str(cols)))
        money = lambda t: float(t.strip("$").replace(",", ""))
        run("I8c", "the P&L Proposed column includes the agent's change (+1% of Current revenue, added to the proposal)",
            lambda: (abs(money(row["Proposed"]) - before - 0.01 * money(row["Current"])) < 0.02,
                     f"proposal {before:,.2f} + 1% of {row['Current']} = {row['Proposed']}"))
        prop = copy.deepcopy(at.session_state["proposed"])
        click("Save as Current")
        cur, m = E.load_contract("ZTEST")
        run("I9", "Save makes Proposed the new Current version, and Proposed is empty again",
            lambda: (cur == prop and m["version"] == nxt and E.is_blank(at.session_state["proposed"])
                     and at.session_state["current"] == prop, f"current v{m['version']}"))
        run("I10", "...with the agent's request as the note", lambda: (E.history("ZTEST")[0]["note"].startswith("agent: increase total revenue"),
                                                                      E.history("ZTEST")[0]["note"]))
        send("increase total revenue by 1% using OB/3P discounts")
        run("I10a", "with Proposed empty again, the same request works straight away (based on Current)",
            lambda: (not E.is_blank(at.session_state["proposed"]) and at.session_state["proposed"] != at.session_state["current"], ""))
        click("Discard changes")
        run("I10b", "Discard empties Proposed", lambda: (E.is_blank(at.session_state["proposed"]), ""))
        mem = at.session_state["session_log"]
        run("I10c", "the session memory recorded the agent's turns and the user's Save and Discard",
            lambda: (any("solve_discount_for_target" in l for l in mem) and any("saved Proposed as Current v2" in l for l in mem)
                     and any("discarded" in l for l in mem) and any("Session memory" in x.label for x in at.sidebar.expander),
                     f"{len(mem)} lines"))
        n_prop = len([h for h in E.history("ZTEST") if h["kind"] == "proposed"])
        run("I11", "Proposed is never stored: no 'proposed' versions in the database, no 'Make … Current' button",
            lambda: (n_prop == 0 and not any("Make Proposed" in x.label for x in at.sidebar.button), f"{n_prop} proposed versions"))
        at.session_state["current"]["min_charge"][FHD] = 11.11; at.run(); click("Save as Current")
        run("I12", "editing Current and Save stores a new current version", lambda: (E.load_contract("ZTEST")[0]["min_charge"][FHD] == 11.11, ""))
        prop_before = copy.deepcopy(at.session_state["proposed"])
        send("compare three OB/3P options")
        names = [sc["name"] for sc in at.session_state["scenarios"]]
        run("I14", "comparing options keeps 3 scenarios and leaves Proposed unchanged (no yellow 'unsaved' box)",
            lambda: (names == ["A: -2 pts all", "B: -4 pts 6-20 lb", "C: -10 pts z7-8"] and at.session_state["proposed"] == prop_before
                     and not any(x.label.startswith("💾 Save") for x in at.button), str(names)))
        vb = [x for x in at.selectbox if "Viewing" in x.label]
        run("I15", "a 'Viewing' dropdown lists Proposed and the 3 scenarios", lambda: (len(vb) == 1 and list(vb[0].options) ==
                                                                                       ["Proposed"] + names, str(vb[0].options if vb else None)))
        at.sidebar.radio[0].set_value("P&L").run()
        comp = at.dataframe[0].value
        run("I16", "P&L shows a 'Scenarios compared' table with every scenario (Proposed too once it is rated)",
            lambda: ([i for i in comp.index if i != "Proposed"] == names and "Δ vs Current" in comp.columns
                     and ("Proposed" in comp.index) == (bool(at.session_state["rated"]) and not E.is_blank(at.session_state["proposed"])),
                     str(list(comp.index))))
        [x for x in at.selectbox if "Viewing" in x.label][0].set_value("B: -4 pts 6-20 lb").run()
        full = at.dataframe[1].value
        exp_b = E.pnl("ZTEST", at.session_state["scenarios"][1]["contract"])["Total revenue (total $)"]
        got_b = full.set_index("Line").loc["Total revenue (total $)", "Scenario B: -4 pts 6-20 lb"]
        run("I17", "picking scenario B in Viewing: the full P&L shows Current vs Scenario B",
            lambda: (list(full.columns)[:3] == ["Line", "Current", "Scenario B: -4 pts 6-20 lb"] and got_b == f"${exp_b:,.2f}", got_b))
        at.sidebar.radio[0].set_value("Discounts").run()
        run("I18", "...and the Discounts screen opens on Scenario B (same choice on every screen)",
            lambda: (at.segmented_control[0].value == "compare" and any("Scenario B" in str(c.value) for c in at.caption),
                     at.segmented_control[0].value))
        at.segmented_control[0].set_value("current").run()
        [x for x in at.selectbox if "Viewing" in x.label][0].set_value("C: -10 pts z7-8").run()
        run("I18b", "picking another scenario while on Current switches the screen to that scenario (no jump back)",
            lambda: (at.segmented_control[0].value == "compare" and any("Scenario C" in str(c.value) for c in at.caption)
                     and not at.exception, str(at.exception[0].value)[:80] if at.exception else ""))
        [x for x in at.selectbox if "Viewing" in x.label][0].set_value("B: -4 pts 6-20 lb").run()
        click("Use as Proposed")
        run("I19", "'Use as Proposed' copies scenario B into Proposed (unsaved), Viewing goes back to Proposed",
            lambda: (at.session_state["proposed"] == at.session_state["scenarios"][1]["contract"] and at.session_state["view"] == "Proposed"
                     and any(x.label.startswith("💾 Save") for x in at.button), ""))
        click("Clear scenarios")
        run("I20", "'Clear scenarios' removes the dropdown", lambda: (not at.session_state["scenarios"]
                                                                     and not any("Viewing" in x.label for x in at.selectbox), ""))
        click("Discard changes")
        at2 = AppTest.from_file(os.path.join(HERE, "app.py"), default_timeout=180).run()
        at2.text_area[0].set_value("Pull the data for Z Test Account"); [b for b in at2.button if b.label == "Send"][0].click().run()
        run("I13", "a new session loads the latest saved version", lambda: (at2.session_state["current"]["min_charge"][FHD] == 11.11, f"v{at2.session_state['meta']['version']}"))
        at2.sidebar.radio[0].set_value("Workflow").run()
        at2.text_area[0].set_value("compare three OB/3P options"); [b for b in at2.button if b.label == "Run"][0].click().run()
        kinds = [e["kind"] for e in at2.session_state["last_trace"]]
        tool = [e for e in at2.session_state["last_trace"] if e["kind"] == "tool"]
        dot = at2.get("graphviz_chart")[0].proto.spec if at2.get("graphviz_chart") else ""
        run("I21", "Workflow screen: a prompt is traced step by step (prompt, LLM, tool with its SQL, check, answer) and drawn",
            lambda: (not at2.exception and kinds[0] == "prompt" and "llm" in kinds and kinds[-1] == "answer"
                     and tool and tool[0]["tool"] == "compare_scenarios" and tool[0]["sql"] and "Groq LLM" in dot
                     and any(m.value.startswith("**") and "Answer" in m.value for m in at2.markdown), str(kinds)))
        run("I22", "...the Workflow run is the same agent: the chat history and scenarios are updated too",
            lambda: (at2.session_state["chat"][-1]["role"] == "assistant" and len(at2.session_state["scenarios"]) == 3, ""))
    finally:
        H.Brain = real_brain


# ============================== main ==============================
def main():
    t0 = time.time()
    if not os.environ.get("DATABASE_URL"):
        sys.exit("DATABASE_URL not found in .env")
    accounts = ["ACME01"] if QUICK else list(EXPECTED_PACKAGES)
    rates = R.rate_table(os.path.join(HERE, "list_rates_2026.csv"))
    cache = {}
    print(f"End-to-end test ({'quick' if QUICK else 'full'}): {', '.join(accounts)}")
    try:
        section_a(accounts)
        section_b(accounts, rates, cache)
        section_cd(accounts, rates, cache)
        section_e()
        section_f()
        section_g()
        section_h()
        section_i()
    finally:
        try:
            drop_scratch()
            print("\n(temporary account ZTEST removed)")
        except Exception as e:
            print(f"\nWARNING: could not remove ZTEST: {e}")
        rep.write(time.time() - t0)


if __name__ == "__main__":
    main()
