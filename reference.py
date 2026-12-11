"""INDEPENDENT reference implementation of the pricing rules, in plain Python/pandas.
It does NOT use any SQL function or anything in engine.py: it starts from the raw shipment columns and the public
rate file, and re-implements every rule from its written definition. e2e_test.py compares the SQL results with it.
"""
import numpy as np
import pandas as pd

PRODUCTS = ["OB/3P SP", "IB/RB SP", "FHD"]
ZONES = [2, 3, 4, 5, 6, 7, 8]
DEFAULT_DIVISOR, DEFAULT_FUEL = 139.0, 25.0

# public 2026 surcharges by zone band [zone 2, zones 3-4, zones 5-6, zones 7-8] (typed in again on purpose)
SURCHARGES = {
    "Residential delivery (FHD)": [6.45, 6.45, 6.45, 6.45], "DAS Commercial": [4.45, 4.45, 4.45, 4.45],
    "DAS Extended Commercial": [5.55, 5.55, 5.55, 5.55], "DAS Residential": [6.60, 6.60, 6.60, 6.60],
    "DAS Extended Residential": [8.80, 8.80, 8.80, 8.80], "DAS Remote": [16.75, 16.75, 16.75, 16.75],
    "AHS Dimension": [29.50, 32.75, 38.50, 40.75], "AHS Weight": [46.00, 50.25, 56.25, 58.75],
    "Oversize": [255.0, 275.0, 320.0, 330.0],
}
# made-up cost model (same inputs as setup_db.COSTS, typed in again on purpose)
COSTS = {"pickup": {"OB/3P SP": 1.8, "IB/RB SP": 3.0, "FHD": 1.8}, "linehaul_fixed": 1.2, "linehaul_per_lb_zone": 0.135,
         "delivery_commercial": 3.0, "delivery_residential": 8.3,
         "das_extra": {"none": 0.0, "DAS": 4.0, "DAS Extended": 6.5, "DAS Remote": 15.0},
         "ahs_extra": 40.0, "oversize_extra": 200.0, "other": 0.9, "fixed": 2.4}


def rate_table(csv_path):
    """List rates as {(lb, zone): rate} straight from the CSV made from FedEx's Excel."""
    r = pd.read_csv(csv_path)
    return {(int(row.lb), z): float(row[f"z{z}"]) for _, row in r.iterrows() for z in ZONES}


def band(zone):
    return 0 if zone == 2 else 1 if zone <= 4 else 2 if zone <= 6 else 3


def billable(actual_lb, cube, oversize, ahs_dim, divisor):
    dim = int(np.ceil(cube / divisor))
    lb = max(int(np.ceil(actual_lb)), dim)
    if oversize:
        lb = max(lb, 90)              # oversize minimum billable weight
    elif ahs_dim:
        lb = max(lb, 40)              # AHS-dimension minimum billable weight
    return min(lb, 150), dim


def derive(raw: pd.DataFrame, rates: dict) -> pd.DataFrame:
    """Per package: handling flags, list billable weight (divisor 139), list rate, list surcharges, costs."""
    rows = []
    for r in raw.itertuples(index=False):
        d = sorted([r.l_in, r.w_in, r.h_in], reverse=True)
        cube = r.l_in * r.w_in * r.h_in
        oversize = d[0] > 96 or d[0] + 2 * (d[1] + d[2]) > 130
        ahs_dim = (not oversize) and (d[0] > 48 or d[1] > 30 or cube > 10368)
        ahs_wt = (not oversize) and r.actual_lb > 50
        bill, dim = billable(r.actual_lb, cube, oversize, ahs_dim, DEFAULT_DIVISOR)
        b = band(r.zone)
        resi = "Residential delivery (FHD)" if r.residential else None
        das = {"DAS": "DAS Residential" if r.residential else "DAS Commercial",
               "DAS Extended": "DAS Extended Residential" if r.residential else "DAS Extended Commercial",
               "DAS Remote": "DAS Remote"}.get(r.das_type)
        hand = "Oversize" if oversize else "AHS Weight" if ahs_wt else "AHS Dimension" if ahs_dim else None
        k = COSTS
        rows.append(dict(
            package_id=r.package_id, product=r.product, zone=r.zone, actual_lb=r.actual_lb, cube=cube,
            oversize=oversize, ahs_dim=ahs_dim, ahs_wt=ahs_wt, dim_lb=dim, billable_lb=bill, gross=rates[(bill, r.zone)],
            resi_name=resi, das_name=das, hand_name=hand,
            resi_list=SURCHARGES[resi][b] if resi else 0.0, das_list=SURCHARGES[das][b] if das else 0.0,
            hand_list=SURCHARGES[hand][b] if hand else 0.0,
            c_pickup=k["pickup"][r.product],
            c_linehaul=k["linehaul_fixed"] + k["linehaul_per_lb_zone"] * bill * r.zone,       # cost: list billable (139)
            c_delivery=(k["delivery_residential"] if r.residential else k["delivery_commercial"])
                       + k["das_extra"][r.das_type] + (k["ahs_extra"] if (ahs_dim or ahs_wt) else 0)
                       + (k["oversize_extra"] if oversize else 0),
            c_other=k["other"], c_fixed=k["fixed"]))
    return pd.DataFrame(rows)


def price(derived: pd.DataFrame, contract: dict, rates: dict) -> pd.DataFrame:
    """Per package revenue under a contract. 0 / missing = default (0% discount, 0% reduction, no minimum,
    divisor 139, fuel 25%)."""
    fuel = (contract.get("fuel_pct") or DEFAULT_FUEL) / 100
    out = []
    for r in derived.itertuples(index=False):
        div = (contract.get("dim_divisor") or {}).get(r.product) or DEFAULT_DIVISOR
        bill, dim = billable(r.actual_lb, r.cube, r.oversize, r.ahs_dim, div)
        gross = rates[(bill, r.zone)]
        pct = 0.0
        for row in contract["discounts"].get(r.product, []):              # last matching weight break wins
            if row["from_lb"] <= bill <= row["to_lb"]:
                pct = min(max(row[f"z{r.zone}"] or 0, 0), 90) / 100
        floor = (contract.get("min_charge") or {}).get(r.product) or 0.0
        disc_rate = gross * (1 - pct)
        net = max(disc_rate, floor)
        red = contract.get("reductions") or {}
        esc = sum(lst * (1 - (red.get(name) or 0) / 100) for name, lst in
                  [(r.resi_name, r.resi_list), (r.das_name, r.das_list), (r.hand_name, r.hand_list)] if name)
        fsc = (net + esc) * fuel
        c_var = r.c_pickup + r.c_delivery + r.c_linehaul + r.c_other
        out.append(dict(package_id=r.package_id, product=r.product, zone=r.zone, billable_lb=bill, dim_lb=dim,
                        gross=gross, incentive=gross - net, net=net, esc=esc, fsc=fsc, total_rev=net + esc + fsc,
                        at_min=disc_rate < floor, c_var=c_var, c_total=c_var + r.c_fixed))
    return pd.DataFrame(out)


def pnl_totals(priced: pd.DataFrame, products=None, lb=(1, 150), zones=(2, 8)) -> dict:
    x = priced
    if products:
        x = x[x["product"].isin(products)]
    x = x[x.billable_lb.between(*lb) & x.zone.between(*zones)]
    t = {k: float(x[k].sum()) for k in ["gross", "incentive", "net", "esc", "fsc", "total_rev", "c_var", "c_total"]}
    n = len(x)
    return {"Packages": n, "Packages at minimum": int(x.at_min.sum()),
            "Gross revenue (total $)": t["gross"], "Net revenue (total $)": t["net"], "ESC revenue (total $)": t["esc"],
            "FSC revenue (total $)": t["fsc"], "Total revenue (total $)": t["total_rev"],
            "Total variable cost (total $)": t["c_var"], "Total cost (total $)": t["c_total"],
            "Effective incentive %": 100 * t["incentive"] / t["gross"] if t["gross"] else None,
            "Contribution margin %": 100 * (t["total_rev"] - t["c_var"]) / t["total_rev"] if t["total_rev"] else None,
            "Operating margin %": 100 * (t["total_rev"] - t["c_total"]) / t["total_rev"] if t["total_rev"] else None,
            "Operating profit (total $)": t["total_rev"] - t["c_total"]}
