"""Database layer. Every number comes from a SQL query; Python only sends queries and reshapes results.
A contract is a Python dict:
  {"fuel_pct": 25, "min_charge": {product: $}, "reductions": {surcharge: %},
   "discounts": {product: [{"from_lb", "to_lb", "z2".."z8", "locked"}, ...]}}
"""
import copy, json, os, re
import psycopg
from psycopg.rows import dict_row

DAYS = 255
PRODUCTS = ["OB/3P SP", "IB/RB SP", "FHD"]
ZONES = [2, 3, 4, 5, 6, 7, 8]
BANDS = ["Zone 2", "Zones 3-4", "Zones 5-6", "Zones 7-8"]
LINES = [("gross", "Gross revenue"), ("incentive", "Effective incentive"), ("net", "Net revenue"),
         ("esc", "ESC revenue"), ("fsc", "FSC revenue"), ("total_rev", "Total revenue"),
         ("c_pickup", "Pickup cost"), ("c_delivery", "Delivery cost"), ("c_linehaul", "Linehaul cost"),
         ("c_other", "Other cost"), ("c_var", "Total variable cost"), ("c_fixed", "Fixed cost"), ("c_total", "Total cost")]

_con = None
SQL_LOG = []        # every query's SQL functions / tables, so the app's Workflow screen can show what really ran
_SQL_FUNCS = re.compile(r"\b(price_packages|pnl|revenue|dilution|cell_stats|stats|derive_shipments)\s*\(")
_SQL_TABLES = re.compile(r"\bFROM\s+([a-z_]+)", re.I)


def con():
    """One shared connection (reconnects if the database dropped it, e.g. Neon waking from sleep)."""
    global _con
    if _con is None or _con.closed or _con.broken:
        url = os.environ.get("DATABASE_URL")
        if not url:
            raise RuntimeError("DATABASE_URL not set (put it in .env, or in Streamlit secrets)")
        _con = psycopg.connect(url, autocommit=True, row_factory=dict_row, connect_timeout=30)
    return _con


def q(sql, args=None):
    funcs = _SQL_FUNCS.findall(sql)
    SQL_LOG.append(", ".join(dict.fromkeys(f + "()" for f in funcs)) if funcs
                   else "table " + ", ".join(dict.fromkeys(t.lower() for t in _SQL_TABLES.findall(sql))))
    del SQL_LOG[:-2000]
    try:
        return con().execute(sql, args).fetchall()
    except psycopg.OperationalError:                  # dropped connection: reconnect once
        global _con
        _con = None
        return con().execute(sql, args).fetchall()


def payload(contract):
    """Contract dict -> JSON for the SQL pricing functions."""
    rows = [{"product": p, "ord": i, "from_lb": r["from_lb"], "to_lb": r["to_lb"], **{f"z{z}": r[f"z{z}"] for z in ZONES}}
            for p in PRODUCTS for i, r in enumerate(contract["discounts"].get(p, []))]
    return json.dumps({"fuel_pct": contract["fuel_pct"], "min_charge": contract["min_charge"],
                       "dim_divisor": contract.get("dim_divisor") or {p: 139 for p in PRODUCTS},
                       "reductions": contract["reductions"], "discounts": rows})


# ---------------- accounts & versioned contracts ----------------
def list_accounts():
    return q("""SELECT a.account_id, a.name, a.segment, a.description,
                       (SELECT count(*) FROM shipments s WHERE s.account_id = a.account_id) AS packages,
                       (SELECT max(version) FROM contracts c WHERE c.account_id = a.account_id AND c.kind = 'current') AS version
                FROM accounts a ORDER BY a.account_id""")


def find_account(text):
    """Match an account by id or (part of) its name, case-insensitive."""
    t = str(text).strip().lower()
    accts = list_accounts()
    exact = [a for a in accts if t in (a["account_id"].lower(), a["name"].lower())]
    if exact:
        return exact[0]
    part = [a for a in accts if t in a["account_id"].lower() or t in a["name"].lower()
            or any(w and w in a["name"].lower() for w in t.split() if len(w) > 3)]
    return part[0] if len(part) == 1 else None


def closest_account(text):
    """The account whose ID or name is closest to a mistyped one ('bolt01' -> BOLT02), or None."""
    import difflib
    t, best = str(text).strip().lower(), (0.0, None)
    for a in list_accounts():
        for key in (a["account_id"].lower(), a["name"].lower(), a["name"].lower().split()[0]):
            r = difflib.SequenceMatcher(None, t, key).ratio()
            if r > best[0]:
                best = (r, a)
    return best[1] if best[0] >= 0.6 else None


def blank_contract(like):
    """An empty proposal: same weight breaks as `like`, every value 0 (= the defaults: 0% discount, 0% reduction,
    no minimum, dim divisor 139, fuel 25%)."""
    return {"fuel_pct": 0.0,
            "min_charge": {p: 0.0 for p in PRODUCTS},
            "reductions": {n: 0.0 for n in like["reductions"]},
            "dim_divisor": {p: 0.0 for p in PRODUCTS},
            "discounts": {p: [{"from_lb": r["from_lb"], "to_lb": r["to_lb"], **{f"z{z}": 0.0 for z in ZONES},
                               "locked": False} for r in like["discounts"][p]] for p in PRODUCTS}}


def is_blank(contract):
    return contract is not None and contract == blank_contract(contract)


def load_contract(account_id, version=None, kind="current"):
    """Latest saved version of an account's contract of this kind ('current' or 'proposed'), or a specific version.
    A proposal that was never saved comes back blank (all 0 = defaults) with meta None."""
    head = q("SELECT contract_id, version, fuel_pct, created_at, created_by, note FROM contracts "
             "WHERE account_id = %s AND kind = %s AND (%s::int IS NULL OR version = %s::int) ORDER BY version DESC LIMIT 1",
             (account_id, kind, version, version))
    if not head:
        if kind == "proposed":
            cur, _ = load_contract(account_id)
            return blank_contract(cur), None
        raise ValueError(f"no {kind} contract for account {account_id}")
    h = head[0]
    disc = {p: [] for p in PRODUCTS}
    for r in q("SELECT product, ord, from_lb, to_lb, zone, pct, locked FROM contract_discounts "
               "WHERE contract_id = %s ORDER BY product, ord, zone", (h["contract_id"],)):
        rows = disc[r["product"]]
        while len(rows) <= r["ord"]:
            rows.append({})
        rows[r["ord"]].update({"from_lb": r["from_lb"], "to_lb": r["to_lb"], f"z{r['zone']}": r["pct"], "locked": r["locked"]})
    contract = {
        "fuel_pct": h["fuel_pct"],
        "min_charge": {p: 0.0 for p in PRODUCTS},
        "reductions": {r["surcharge"]: r["pct"] for r in
                       q("SELECT surcharge, pct FROM contract_reductions WHERE contract_id = %s ORDER BY surcharge", (h["contract_id"],))},
        "discounts": {p: [r for r in rows if r] for p, rows in disc.items()},
        "dim_divisor": {p: (0.0 if kind == "proposed" else 139.0) for p in PRODUCTS},
    }
    for r in q("SELECT product, amount FROM contract_min_charge WHERE contract_id = %s", (h["contract_id"],)):
        contract["min_charge"][r["product"]] = r["amount"]
    for r in q("SELECT product, divisor FROM contract_dim_divisor WHERE contract_id = %s", (h["contract_id"],)):
        contract["dim_divisor"][r["product"]] = r["divisor"]
    meta = {"kind": kind, "version": h["version"], "saved_at": h["created_at"], "saved_by": h["created_by"], "note": h["note"]}
    return contract, meta


def save_contract(account_id, contract, note="", user="app", kind="current"):
    """Save a new version of this kind (old versions are kept as history). Returns the new version number."""
    c = con()
    with c.transaction():
        v = c.execute("SELECT COALESCE(max(version), 0) + 1 AS v FROM contracts WHERE account_id = %s AND kind = %s",
                      (account_id, kind)).fetchone()["v"]
        cid = c.execute("INSERT INTO contracts (account_id, kind, version, fuel_pct, created_by, note) "
                        "VALUES (%s, %s, %s, %s, %s, %s) RETURNING contract_id",
                        (account_id, kind, v, contract["fuel_pct"], user, note)).fetchone()["contract_id"]
        with c.cursor().copy("COPY contract_discounts (contract_id, product, ord, from_lb, to_lb, zone, pct, locked) FROM STDIN") as cp:
            for p in PRODUCTS:
                for i, r in enumerate(contract["discounts"].get(p, [])):
                    for z in ZONES:
                        cp.write_row((cid, p, i, int(r["from_lb"]), int(r["to_lb"]), z, float(r[f"z{z}"] or 0), bool(r.get("locked"))))
        for p, amt in contract["min_charge"].items():
            c.execute("INSERT INTO contract_min_charge VALUES (%s, %s, %s)", (cid, p, float(amt or 0)))
        for n, pct in contract["reductions"].items():
            c.execute("INSERT INTO contract_reductions VALUES (%s, %s, %s)", (cid, n, float(pct or 0)))
        for p, d in (contract.get("dim_divisor") or {}).items():
            c.execute("INSERT INTO contract_dim_divisor VALUES (%s, %s, %s)", (cid, p, float(d or 0)))
    return v


def history(account_id, limit=20):
    return q("SELECT kind, version, created_at, created_by, note FROM contracts WHERE account_id = %s "
             "ORDER BY created_at DESC, kind, version DESC LIMIT %s", (account_id, limit))


def defaults():
    return {r["param"]: r["value"] for r in q("SELECT param, value FROM pricing_defaults")}


# ---------------- calculations (all in SQL) ----------------
def pnl(account_id, contract, products=None, lb=(1, 150), zones=(2, 8), by_product=False):
    """P&L dict (or {group: dict} when by_product). None if no packages match."""
    rows = q("SELECT grp, result FROM pnl(%s, %s::jsonb, %s, %s, %s, %s, %s, %s)",
             (account_id, payload(contract), products, lb[0], lb[1], zones[0], zones[1], by_product))
    out = {r["grp"]: r["result"] for r in rows}
    return out if by_product else out.get("ALL")


def revenue(account_id, contract, products=None):
    """Total revenue only (fast), for the solvers' search loops."""
    return q("SELECT revenue(%s, %s::jsonb, %s) AS r", (account_id, payload(contract), products))[0]["r"]


def dilution(account_id, old, new, by="product", product=None):
    return q("SELECT grp, current_rev, new_rev, change, dilution_pct FROM dilution(%s, %s::jsonb, %s::jsonb, %s, %s)",
             (account_id, payload(old), payload(new), by, product))


def stats(account_id, contract, group="product", products=None, lb=(1, 150), zones=(2, 8)):
    """Shipment + money statistics per group (all computed in SQL)."""
    return q("SELECT grp, result FROM stats(%s, %s::jsonb, %s, %s, %s, %s, %s, %s)",
             (account_id, payload(contract), group, products, lb[0], lb[1], zones[0], zones[1]))


def cell_stats(account_id, contract, products):
    return q("SELECT product, ord, zone, packages, margin FROM cell_stats(%s, %s::jsonb, %s)",
             (account_id, payload(contract), products))


def surcharge_list():
    out = {}
    for r in q("SELECT surcharge, band, amount FROM surcharge_list ORDER BY surcharge, band"):
        out.setdefault(r["surcharge"], [0, 0, 0, 0])[r["band"]] = r["amount"]
    order = ["Residential delivery (FHD)", "DAS Commercial", "DAS Extended Commercial", "DAS Residential",
             "DAS Extended Residential", "DAS Remote", "AHS Dimension", "AHS Weight", "Oversize"]
    return {k: out[k] for k in order if k in out}


def surcharge_counts(account_id):
    rows = q("""SELECT name, count(*) AS n FROM (
                  SELECT resi_name AS name FROM shipments WHERE account_id = %(a)s AND resi_name IS NOT NULL
                  UNION ALL SELECT das_name  FROM shipments WHERE account_id = %(a)s AND das_name  IS NOT NULL
                  UNION ALL SELECT hand_name FROM shipments WHERE account_id = %(a)s AND hand_name IS NOT NULL) t
                GROUP BY name""", {"a": account_id})
    return {r["name"]: r["n"] for r in rows}


def shipment_summary(account_id, products=None, lb=(1, 150), zones=(2, 8)):
    where = ("account_id = %(a)s AND (%(p)s::text[] IS NULL OR product = ANY(%(p)s)) "
             "AND billable_lb BETWEEN %(l0)s AND %(l1)s AND zone BETWEEN %(z0)s AND %(z1)s")
    args = {"a": account_id, "p": products, "l0": lb[0], "l1": lb[1], "z0": zones[0], "z1": zones[1]}
    head = q(f"""SELECT count(*) AS packages, count(*) / {DAYS}.0 AS adv, avg(billable_lb) AS avg_lb,
                        100.0 * avg(residential::int) AS resi_pct, 100.0 * avg((das_name IS NOT NULL)::int) AS das_pct,
                        count(*) FILTER (WHERE hand_name IS NOT NULL) AS handling
                 FROM shipments WHERE {where}""", args)[0]
    by_zone = q(f"SELECT zone, product, count(*) AS n FROM shipments WHERE {where} GROUP BY zone, product ORDER BY zone", args)
    by_prod = q(f"SELECT product, count(*) / {DAYS}.0 AS adv FROM shipments WHERE {where} GROUP BY product ORDER BY product", args)
    detail = q(f"""SELECT package_id, ship_date, product, zone, actual_lb, l_in, w_in, h_in, dim_lb, billable_lb,
                          residential, das_name, hand_name, gross AS list_rate
                   FROM shipments WHERE {where} ORDER BY package_id LIMIT 2000""", args)
    return head, by_zone, by_prod, detail


# ---------------- small helpers (no business math) ----------------
def check_breaks(rows):
    """Problems with a product's weight breaks (gaps, overlaps, bad values) - input validation only."""
    problems, covered = [], [0] * 151
    for r in rows:
        a, b = int(r["from_lb"]), int(r["to_lb"])
        if not (1 <= a <= b <= 150):
            problems.append(f"break {a}-{b} lb is not inside 1-150 lb")
            continue
        for lb in range(a, b + 1):
            covered[lb] += 1
        for z in ZONES:
            if not (0 <= float(r[f"z{z}"]) <= 90):
                problems.append(f"break {a}-{b} lb, zone {z}: discount must be 0-90%")
    gaps = [lb for lb in range(1, 151) if covered[lb] == 0]
    overlaps = [lb for lb in range(1, 151) if covered[lb] > 1]
    if gaps:
        problems.append(f"no discount for {len(gaps)} weights (e.g. {gaps[0]} lb) -> 0% used")
    if overlaps:
        problems.append(f"{len(overlaps)} weights are in more than one break (e.g. {overlaps[0]} lb) -> last row wins")
    return problems
