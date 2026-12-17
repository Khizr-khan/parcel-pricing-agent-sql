"""Tools the agent can call. No AI and no business math in here: every number comes from a SQL query (engine.py).
Every write goes to the working Proposed contract (self.draft); only the user's Save stores it in the database.
Guardrails (limits, names, locked fuel, locked weight breaks) are enforced here."""
import copy
import engine as E
import settings as S

KEY_LINES = ["Total revenue (total $)", "Operating margin %", "Effective incentive %", "Packages at minimum"]

# input schema for each tool (descriptions and costs live in settings.TOOL_RULES)
PARAMS = {'list_accounts': {'type': 'object', 'properties': {}},
 'load_account': {'type': 'object', 'properties': {'account': {'type': 'string', 'description': 'Account id or (part of) its name.'}},
                  'required': ['account']},
 'get_history': {'type': 'object', 'properties': {}},
 'set_dim_divisor': {'type': 'object', 'properties': {
     'divisor': {'type': 'number', 'description': 'e.g. 166. FedEx list = 139; higher = lower dim weight = lower price.'},
     'products': {'type': 'array', 'items': {'type': 'string'}, 'description': 'Products to change; empty = all.'}},
     'required': ['divisor']},
 'get_stats': {'type': 'object', 'properties': {
     'group_by': {'type': 'string', 'enum': ['product', 'zone', 'weight_break', 'month', 'das_type', 'all']},
     'products': {'type': 'array', 'items': {'type': 'string'}, 'description': 'Only these products; empty = all.'},
     'from_lb': {'type': 'integer'}, 'to_lb': {'type': 'integer'},
     'zones': {'type': 'array', 'items': {'type': 'integer'}, 'description': 'Zone range as [from, to], e.g. [5, 8].'},
     'scenario': {'type': 'string', 'enum': ['current', 'draft'], 'description': "Money figures under the saved/current "
                  "contract (default) or the Proposed contract."}}},
 'set_limits': {'type': 'object', 'properties': {'limits': {'type': 'array', 'items': {'type': 'object',
     'properties': {'product': {'type': 'string'}, 'max_revenue_change_pct': {'type': 'number'},
                    'min_revenue_change_pct': {'type': 'number'}}, 'required': ['product']}}}, 'required': ['limits']},
 'optimize_discounts': {'type': 'object', 'properties': {
     'products': {'type': 'array', 'items': {'type': 'string'}, 'description': 'Products whose discounts may change.'},
     'target_change_pct': {'type': 'number', 'description': 'Revenue change to add on top of Proposed, e.g. 3 for +3%.'},
     'target_change_usd': {'type': 'number', 'description': 'Target as dollars, e.g. 1000 for +$1,000 or -1000. Use instead of target_change_pct when the user gives an amount.'},
     'priority': {'type': 'string', 'enum': ['lowest_margin', 'heaviest', 'lightest', 'farthest_zone', 'nearest_zone', 'even'],
                  'description': 'Which cells change first. lowest_margin = least profitable cells first.'},
     'max_change_pp': {'type': 'number', 'description': 'Max discount change per cell in pp (default 10).'},
     'keep_breaks': {'type': 'array', 'items': {'type': 'object', 'properties': {'from_lb': {'type': 'integer'},
                     'to_lb': {'type': 'integer'}}}, 'description': 'Weight ranges the user wants unchanged in all zones.'},
     'keep_zones': {'type': 'array', 'items': {'type': 'integer'}, 'description': 'Zones the user wants unchanged.'},
     'measure': {'type': 'string', 'enum': ['total', 'changed_products']},
     'accept_best': {'type': 'boolean', 'description': "If the target can't be reached, apply the best possible "
                     "result instead (only when the user asked for the best possible / as much as possible)."}},
     'required': ['products']},
 'get_dilution': {'type': 'object', 'properties': {
     'by': {'type': 'string', 'enum': ['product', 'weight_break', 'zone']},
     'product': {'type': 'string', 'description': 'Optional: only this product.'}}},
 'set_discount': {'type': 'object',
                  'properties': {'product': {'type': 'string'},
                                 'discount_pct': {'type': 'number', 'description': 'New discount %, e.g. 90 for 90% off list.'},
                                 'zones': {'type': 'array', 'items': {'type': 'integer'}, 'description': 'Zones 2-8; empty = all.'},
                                 'from_lb': {'type': 'integer'},
                                 'to_lb': {'type': 'integer'}},
                  'required': ['product', 'discount_pct']},
 'get_pnl': {'type': 'object',
             'properties': {'products': {'type': 'array',
                                         'items': {'type': 'string'},
                                         'description': 'Products to roll up; empty = all.'}}},
 'get_discounts': {'type': 'object', 'properties': {'product': {'type': 'string'}}, 'required': ['product']},
 'get_surcharges': {'type': 'object', 'properties': {}},
 'change_discount': {'type': 'object',
                     'properties': {'product': {'type': 'string'},
                                    'points': {'type': 'number'},
                                    'zones': {'type': 'array',
                                              'items': {'type': 'integer'},
                                              'description': 'Zones 2-8; empty = all.'},
                                    'from_lb': {'type': 'integer'},
                                    'to_lb': {'type': 'integer'}},
                     'required': ['product', 'points']},
 'set_surcharge_reduction': {'type': 'object',
                             'properties': {'surcharge': {'type': 'string'}, 'reduction_pct': {'type': 'number'}},
                             'required': ['surcharge', 'reduction_pct']},
 'solve_discount_for_target': {'type': 'object',
                               'properties': {'products': {'type': 'array',
                                                           'items': {'type': 'string'},
                                                           'description': 'Products whose discounts may change.'},
                                              'target_change_pct': {'type': 'number',
                                                                    'description': 'e.g. 1 for +1%, added on top of Proposed.'},
                                              'target_change_usd': {'type': 'number', 'description': 'Target as dollars, e.g. 1000 for +$1,000 or -1000. Use instead of target_change_pct when the user gives an amount.'},
                                              'measure': {'type': 'string', 'enum': ['total', 'changed_products'],
                                                          'description': "'total' (default) = % of ALL products' total "
                                                                         "revenue. 'changed_products' = % of the changed "
                                                                         "products' own revenue (only if the user says so)."},
                                              'zones': {'type': 'array',
                                                        'items': {'type': 'integer'},
                                                        'description': 'Zones 2-8 allowed to change; empty = all.'},
                                              'from_lb': {'type': 'integer',
                                                          'description': 'Only change weight breaks overlapping '
                                                                         'from_lb..to_lb.'},
                                              'to_lb': {'type': 'integer'}},
                               'required': ['products']},
 'solve_reduction_for_target': {'type': 'object',
                                'properties': {'surcharges': {'type': 'array',
                                                              'items': {'type': 'string'},
                                                              'description': 'Surcharge names from get_surcharges; '
                                                                             'empty = all surcharges that currently '
                                                                             'have a reduction.'},
                                               'target_change_pct': {'type': 'number',
                                                                     'description': "% of ALL products' total revenue."},
                                               'target_change_usd': {'type': 'number', 'description': 'Target as dollars, e.g. 1000 for +$1,000 or -1000. Use instead of target_change_pct when the user gives an amount.'},},
                                'required': []},
 'reset_draft': {'type': 'object', 'properties': {}},
 'compare_scenarios': {'type': 'object', 'properties': {'options': {'type': 'array', 'description': 'One entry per option (2-5).',
     'items': {'type': 'object', 'properties': {
         'name': {'type': 'string', 'description': "Short label, e.g. 'A: -2 pts all'."},
         'steps': {'type': 'array', 'description': 'The changes that make this option, applied in order.',
                   'items': {'type': 'object', 'properties': {
                       'tool': {'type': 'string', 'enum': ['change_discount', 'set_discount', 'set_surcharge_reduction',
                                                           'set_dim_divisor', 'solve_discount_for_target', 'optimize_discounts']},
                       'args': {'type': 'object', 'description': "That tool's own inputs, e.g. "
                                "{'product': 'OB/3P SP', 'points': -4, 'from_lb': 6, 'to_lb': 20}."}},
                       'required': ['tool', 'args']}}},
         'required': ['name', 'steps']}}}, 'required': ['options']}}


_SURCH = None


def surch_list():
    """Public surcharge list from the database (read once)."""
    global _SURCH
    if _SURCH is None:
        _SURCH = E.surcharge_list()
    return _SURCH


def target_amount(base_rev, pct=None, usd=None):
    """Revenue change in $ from a % target OR a $ target (exactly one)."""
    if (pct is None) == (usd is None):
        raise ValueError("give exactly one of target_change_pct or target_change_usd")
    return float(usd) if usd is not None else base_rev * float(pct) / 100


def norm_product(name):
    """Accept loose names like 'Ob/3P', 'home delivery'."""
    s = str(name).lower().replace(" ", "")
    for p in E.PRODUCTS:
        if s == p.lower().replace(" ", ""):
            return p
    if s.startswith("ob") or "3p" in s or "outbound" in s:
        return "OB/3P SP"
    if s.startswith("ib") or "rb" in s or "return" in s or "inbound" in s:
        return "IB/RB SP"
    if "fhd" in s or "home" in s or "resi" in s:
        return "FHD"
    raise ValueError(f"unknown product '{name}'. Use one of {E.PRODUCTS}")


class Tools:
    limits = None

    def __init__(self, account, current, draft=None, meta=None, seeded=False):
        """current = the live contract (baseline); draft = where the agent works (the proposal, or a copy of current
        when the proposal is blank: seeded=True)."""
        self.scenarios = []                          # options from compare_scenarios: [{name, contract, row}]
        self.account, self.current, self.meta = account, current, meta or {}
        self.draft = copy.deepcopy(draft or current) if current else None
        self.seeded = seeded
        self.loaded = None                          # set when the agent loads another account (the app switches to it)
        self.proposed = None                        # the loaded account's saved proposal (blank if none)

    def _need(self):
        if not self.account:
            raise ValueError("no account loaded. Ask the user which account, or call list_accounts / load_account first.")

    def _pnl(self, contract, products):
        self._need()
        return E.pnl(self.account, contract, products)

    def _rev(self, contract, products):
        self._need()
        return E.revenue(self.account, contract, products)

    # ---------------- accounts (database) ----------------
    def list_accounts(self):
        return [{"account": a["account_id"], "name": a["name"], "segment": a["segment"], "packages": a["packages"],
                 "saved_version": a["version"]} for a in E.list_accounts()]

    def load_account(self, account):
        a = E.find_account(account)
        if not a:
            close = E.closest_account(account)
            return {"error": f"no single account matches '{account}'." + (
                        f" Did you mean {close['account_id']} ({close['name']})? Ask the user to confirm; don't guess."
                        if close else " Ask the user which account."), "accounts": self.list_accounts()}
        contract, meta = E.load_contract(a["account_id"])
        proposed = E.blank_contract(contract)               # Proposed is a scratch pad: always starts empty
        self.account, self.current, self.meta, self.proposed = a["account_id"], contract, meta, proposed
        self.seeded = True
        self.draft, self.limits, self.scenarios = copy.deepcopy(contract), None, []
        self.loaded, self.pmeta, self.unsaved_base = a["account_id"], None, False
        p = E.pnl(self.account, contract)
        proposal = {"status": "empty", "proposal_starts_from": "a copy of the current contract",
                    "how_saving_works": "Proposed is not stored. The user's Save button makes it the new Current version."}
        return {"done": f"loaded {a['account_id']} ({a['name']}), contract version {meta['version']} "
                        f"saved {meta['saved_at']:%Y-%m-%d %H:%M} by {meta['saved_by']}",
                "segment": a["segment"], "description": a["description"], "packages": p["Packages"],
                "adv": round(p["ADV (pkgs/day)"], 1), "total_revenue": round(p["Total revenue (total $)"], 2),
                "operating_margin_pct": round(p["Operating margin %"], 2),
                "effective_incentive_pct": round(p["Effective incentive %"], 2),
                "proposal": proposal}

    def _draft_source(self):
        if self.seeded:
            return "empty (changes start from a copy of Current)"
        return "has unsaved changes on top of Current"

    @staticmethod
    def _diff_cells(a, b, product=None):
        """Discount cells that differ between two contracts, as short lines (product weight-break zone: a -> b)."""
        out = []
        for p in ([product] if product else E.PRODUCTS):
            rb = {(r["from_lb"], r["to_lb"]): r for r in b["discounts"].get(p, [])}
            for r in a["discounts"].get(p, []):
                s = rb.get((r["from_lb"], r["to_lb"]))
                for z in E.ZONES:
                    x, y = r.get(f"z{z}", 0), (s or {}).get(f"z{z}", 0)
                    if s is None or abs(x - y) > 1e-9:
                        out.append(f"{p} {r['from_lb']}-{r['to_lb']} lb z{z}: {x:g} -> {y:g}")
        return out

    def get_stats(self, group_by="product", products=None, from_lb=None, to_lb=None, zones=None, scenario="current"):
        """Statistics of the account's shipments and money, grouped (computed in SQL)."""
        self._need()
        ps = [norm_product(p) for p in products] if products else None
        zr = (min(zones), max(zones)) if zones else (2, 8)
        c = self.draft if scenario == "draft" else self.current
        rows = E.stats(self.account, c, group_by or "product", ps, (from_lb or 1, to_lb or 150), zr)
        return {"account": self.account, "group_by": group_by, "scenario": scenario,
                "filters": {"products": ps or "all", "billable_lb": [from_lb or 1, to_lb or 150], "zones": list(zr)},
                "groups": {r["grp"]: r["result"] for r in rows}}

    def get_history(self):
        self._need()
        return [{"version": h["version"], "saved_at": f"{h['created_at']:%Y-%m-%d %H:%M}", "by": h["created_by"],
                 "note": h["note"]} for h in E.history(self.account)]

    def get_pnl(self, products=None):
        self._need()
        ps = [norm_product(p) for p in products] if products else None
        A = E.pnl(self.account, self.current, ps, by_product=not ps)
        B = E.pnl(self.account, self.draft, ps, by_product=not ps)
        a, b = (A["ALL"], B["ALL"]) if not ps else (A, B)
        by_prod, inc_prod, mar_prod = {}, {}, {}
        if not ps:                                   # per-product numbers, so limits per product can be checked
            for p in E.PRODUCTS:
                if p not in A:
                    continue
                x, y = A[p], B[p]
                by_prod[p] = round(100 * (y["Total revenue (total $)"] / x["Total revenue (total $)"] - 1), 2)
                inc_prod[p] = f"{x['Effective incentive %']:.2f}% -> {y['Effective incentive %']:.2f}%"
                mar_prod[p] = {"current": round(x["Operating margin %"], 2), "proposed": round(y["Operating margin %"], 2)}
        viol = self.violations() if self.limits else None
        return {"account": self.account, "comparison": "Current contract vs Proposed contract",
                "proposal_started_from": self._draft_source(),
                "products": ps or "ALL products combined (not one product)",
                "limit_violations": viol or ("none" if self.limits else None),
                "revenue_change_pct_by_product": by_prod or None,
                "effective_incentive_by_product": inc_prod or None,
                "operating_margin_by_product": mar_prod or None,
                "lowest_margin_product": ({"current": min(mar_prod, key=lambda p: mar_prod[p]["current"]),
                                           "proposed": min(mar_prod, key=lambda p: mar_prod[p]["proposed"])} if mar_prod else None),
                **{k: {"current": round(a[k], 2), "proposed": round(b[k], 2),
                                              "change": round(b[k] - a[k], 2)} for k in KEY_LINES},
                "total_revenue_change_pct": round(100 * (b["Total revenue (total $)"] / a["Total revenue (total $)"] - 1), 2)}

    def _summary(self, ps):
        out = {}
        A, B = E.pnl(self.account, self.current, by_product=True), E.pnl(self.account, self.draft, by_product=True)
        for p in ps:
            if p not in A:
                continue
            x, y = A[p], B[p]
            out[p] = {"own_revenue_change_pct": round(100 * (y["Total revenue (total $)"] / x["Total revenue (total $)"] - 1), 2),
                      "operating_margin": f"{x['Operating margin %']:.2f}% -> {y['Operating margin %']:.2f}%",
                      "effective_incentive": f"{x['Effective incentive %']:.2f}% -> {y['Effective incentive %']:.2f}%"}
        return out

    def set_dim_divisor(self, divisor, products=None):
        """Contract dim divisor (per product). Billable weight = max(actual, L x W x H / divisor), recomputed in SQL."""
        self._need()
        lo, hi = S.DIM_DIVISOR_LIMITS
        if not lo <= float(divisor) <= hi:
            raise ValueError(f"dim divisor must be between {lo} and {hi} (FedEx list is 139)")
        ps = [norm_product(p) for p in products] if products else list(E.PRODUCTS)
        old = {p: self.draft.setdefault("dim_divisor", {}).get(p, 139) for p in ps}
        for p in ps:
            self.draft["dim_divisor"][p] = float(divisor)
        return {"done": f"dim divisor {old} -> {float(divisor)} for {ps}",
                "note": "higher divisor = lower dimensional weight = lower billable weight and price; cost does not change",
                **self.get_pnl(), "changed_products_summary": self._summary(ps)}

    def get_discounts(self, product):
        self._need()
        p = norm_product(product)
        diff = self._diff_cells(self.current, self.draft, p)
        return {"showing": "the Proposed contract (working copy)", "proposal_starts_from": self._draft_source(),
                "cells_different_from_current": len(diff), "differences_from_current": diff[:20] or "none",
                "product": p, "min_charge": self.draft["min_charge"][p],
                "dim_divisor": (self.draft.get("dim_divisor") or {}).get(p, 139), "grid": self.draft["discounts"][p],
                "note": "rows with locked=true are locked by the user: no tool can change them"}

    def get_surcharges(self):
        self._need()
        return [{"surcharge": n, "list_by_band": dict(zip(E.BANDS, v)), "reduction_pct": self.draft["reductions"][n]}
                for n, v in surch_list().items()]

    def _shift(self, contract, product, points, zones=None, from_lb=None, to_lb=None):
        zs = zones or E.ZONES
        for r in contract["discounts"][product]:
            if from_lb and r["to_lb"] < from_lb or to_lb and r["from_lb"] > to_lb or r.get("locked"):
                continue
            for z in zs:
                r[f"z{z}"] = round(min(max(r[f"z{z}"] + points, S.DISCOUNT_LIMITS[0]), S.DISCOUNT_LIMITS[1]), 4)

    def change_discount(self, product, points, zones=None, from_lb=None, to_lb=None):
        self._need()
        p = norm_product(product)
        bad = [z for z in (zones or []) if z not in E.ZONES]
        if bad:
            raise ValueError(f"zones must be 2-8, got {bad}")
        self._shift(self.draft, p, float(points), zones, from_lb, to_lb)
        return {"done": f"{p}: discount {points:+} pts", **self.get_pnl(), "changed_product_view": self.get_pnl([p])}

    def set_discount(self, product, discount_pct, zones=None, from_lb=None, to_lb=None):
        """Set the discount to an exact % (not add). Whole weight breaks that overlap from_lb..to_lb are set."""
        self._need()
        p = norm_product(product)
        bad = [z for z in (zones or []) if z not in E.ZONES]
        if bad:
            raise ValueError(f"zones must be 2-8, got {bad}")
        lo, hi = S.DISCOUNT_LIMITS
        val = float(min(max(discount_pct, lo), hi))
        touched, locked = [], []
        for r in self.draft["discounts"][p]:
            if from_lb and r["to_lb"] < from_lb or to_lb and r["from_lb"] > to_lb:
                continue
            if r.get("locked"):
                locked.append(f"{r['from_lb']}-{r['to_lb']} lb")
                continue
            touched.append(f"{r['from_lb']}-{r['to_lb']} lb")
            for z in zones or E.ZONES:
                r[f"z{z}"] = val
        if not touched:
            raise ValueError("no unlocked weight break overlaps that weight range" + (f" (locked: {locked})" if locked else ""))
        note = "" if val == discount_pct else f" (capped at the {lo}-{hi}% limit)"
        return {"done": f"{p}: discount set to {val}%{note} in breaks {touched}, zones {zones or 'all'}",
                "locked_breaks_skipped": locked or None,
                **self.get_pnl(), "changed_product_view": self.get_pnl([p])}

    def set_surcharge_reduction(self, surcharge, reduction_pct):
        self._need()
        if surcharge not in surch_list():
            raise ValueError(f"unknown surcharge. Use one of {list(surch_list())}")
        self.draft["reductions"][surcharge] = float(min(max(reduction_pct, S.REDUCTION_LIMITS[0]), S.REDUCTION_LIMITS[1]))
        return {"done": f"{surcharge} reduction = {self.draft['reductions'][surcharge]}%", **self.get_pnl()}

    def solve_discount_for_target(self, products, target_change_pct=None, measure="total", zones=None,
                                  from_lb=None, to_lb=None, target_change_usd=None):
        self._need()
        ps = [norm_product(p) for p in products]
        ms = ps if measure == "changed_products" else None
        start = copy.deepcopy(self.draft)
        base_rev = self._rev(self.current, ms)
        # target is ADDED on top of the draft, in % of current revenue: two +1% steps = +2% total
        goal = self._rev(start, ms) + target_amount(base_rev, target_change_pct, target_change_usd)

        def rev_at(shift):
            c = copy.deepcopy(start)
            for p in ps:
                self._shift(c, p, shift, zones, from_lb, to_lb)
            return c, self._rev(c, ms)

        lo, hi = -90.0, 90.0                         # revenue falls as discount points rise
        c_lo, r_lo = rev_at(lo)
        c_hi, r_hi = rev_at(hi)
        tol = base_rev * 0.00006                      # rounding tolerance (0.006%)
        if not (r_hi - tol <= goal <= r_lo + tol):    # impossible: report the limit, DON'T touch the draft
            best = r_lo if goal > r_lo else r_hi
            start_rev = self._rev(start, ms)
            return {"reachable": False, "proposal_changed": False,
                    "note": "target not reachable with these discounts; Proposed left unchanged",
                    "best_possible_extra_change_pct": round(100 * (best - start_rev) / base_rev, 2),
                    "at_limit": ("even with NO discount at all (0% = full list price, the highest possible price) on the chosen "
                                 "cells, revenue only rises this much" if goal > r_lo else
                                 "even at the maximum 90% discount (lowest possible price) revenue only falls this much"),
                    "options": "add more products, allow surcharge reductions as a lever, or accept the best possible result"}
        for _ in range(26):
            mid = (lo + hi) / 2
            c, r = rev_at(mid)
            lo, hi = (mid, hi) if r > goal else (lo, mid)
        self.draft, _ = rev_at(round(hi, 4))
        return {"reachable": True, "this_step_change_pct": round(100 * (goal - self._rev(start, ms)) / base_rev, 3), "this_step_change_usd": round(goal - self._rev(start, ms), 2), "discount_change_points": round(hi, 2),
                "products_changed": ps,
                "zones_changed": zones or "all", "weights_changed": f"{from_lb or 1}-{to_lb or 150} lb", **self.get_pnl(),
                "changed_product_view": self.get_pnl(ps), "changed_products_summary": self._summary(ps)}

    def solve_reduction_for_target(self, target_change_pct=None, surcharges=None, target_change_usd=None):
        names = surcharges or [n for n, v in self.draft["reductions"].items() if v > 0]
        self._need()
        bad = [n for n in names if n not in surch_list()]
        if bad:
            raise ValueError(f"unknown surcharge(s) {bad}. Use names from {list(surch_list())}")
        ms = None                                   # always measured on all products' total revenue
        start = copy.deepcopy(self.draft)
        base_rev = self._rev(self.current, ms)
        goal = self._rev(start, ms) + target_amount(base_rev, target_change_pct, target_change_usd)

        def rev_at(shift):
            c = copy.deepcopy(start)
            for n in names:
                c["reductions"][n] = round(min(max(c["reductions"][n] + shift, S.REDUCTION_LIMITS[0]), S.REDUCTION_LIMITS[1]), 4)
            return c, self._rev(c, ms)

        lo, hi = -100.0, 100.0                       # revenue falls as reductions rise
        (c_lo, r_lo), (c_hi, r_hi) = rev_at(lo), rev_at(hi)
        tol = base_rev * 0.00006                      # rounding tolerance (0.006%)
        if not (r_hi - tol <= goal <= r_lo + tol):    # impossible: report the limit, DON'T touch the draft
            best = r_lo if goal > r_lo else r_hi
            start_rev = self._rev(start, ms)
            return {"reachable": False, "proposal_changed": False,
                    "note": "target not reachable with these surcharges; Proposed left unchanged",
                    "surcharges_considered": names,
                    "best_possible_extra_change_pct": round(100 * (best - start_rev) / base_rev, 2),
                    "at_limit": ("even with NO surcharge reduction (0% = full list surcharges, the highest price) revenue only rises this much"
                                 if goal > r_lo else "even at 100% reduction (surcharges waived) revenue only falls this much"),
                    "options": "add discount changes, more surcharges, or accept the best possible result"}
        for _ in range(26):
            mid = (lo + hi) / 2
            _, r = rev_at(mid)
            lo, hi = (mid, hi) if r > goal else (lo, mid)
        self.draft, _ = rev_at(round(hi, 4))
        return {"reachable": True, "this_step_change_pct": round(100 * (goal - self._rev(start, ms)) / base_rev, 3), "this_step_change_usd": round(goal - self._rev(start, ms), 2), "reduction_change_points": round(hi, 2),
                "surcharges_changed": names,
                "new_reductions": {n: self.draft["reductions"][n] for n in names}, **self.get_pnl()}

    # ---------------- user limits (enforced by the harness) ----------------
    def set_limits(self, limits):
        """limits: [{'product': 'FHD', 'max_revenue_change_pct': 2, 'min_revenue_change_pct': -1}, ...]"""
        self._need()
        clean = []
        for l in limits or []:
            p = norm_product(l["product"])
            clean.append({"product": p, "max": l.get("max_revenue_change_pct"), "min": l.get("min_revenue_change_pct")})
        self.limits = clean
        return {"done": f"limits recorded: {clean}", "limit_violations": self.violations() or "none"}

    def violations(self, contract=None):
        c = contract or self.draft
        out = []
        if not self.limits:
            return out
        A, B = E.pnl(self.account, self.current, by_product=True), E.pnl(self.account, c, by_product=True)
        for l in self.limits:
            x, y = A[l["product"]], B[l["product"]]
            ch = 100 * (y["Total revenue (total $)"] / x["Total revenue (total $)"] - 1)
            if l["max"] is not None and ch > l["max"] + 0.005:
                out.append(f"{l['product']} revenue {ch:+.2f}% > max {l['max']}%")
            if l["min"] is not None and ch < l["min"] - 0.005:
                out.append(f"{l['product']} revenue {ch:+.2f}% < min {l['min']}%")
        return out

    # ---------------- optimizer ----------------
    def _cells(self, contract, products, keep_breaks, keep_zones):
        """Changeable cells (product, row, zone) with packages and margin per cell (computed in SQL)."""
        keep = [(int(k.get("from_lb", 1)), int(k.get("to_lb", 150))) for k in (keep_breaks or [])]
        out = []
        for s in E.cell_stats(self.account, contract, products):
            r = contract["discounts"][s["product"]][s["ord"]]
            if r.get("locked") or any(not (r["to_lb"] < a or r["from_lb"] > b) for a, b in keep):
                continue
            if s["zone"] in (keep_zones or []) or s["margin"] is None:
                continue
            out.append({"product": s["product"], "row": s["ord"], "zone": s["zone"], "lb": (r["from_lb"], r["to_lb"]),
                        "margin": s["margin"], "packages": s["packages"]})
        return out

    def optimize_discounts(self, products, target_change_pct=None, priority="lowest_margin", max_change_pp=10,
                           keep_breaks=None, keep_zones=None, measure="total", accept_best=False, target_change_usd=None):
        self._need()
        ps = [norm_product(p) for p in products]
        ms = ps if measure == "changed_products" else None
        start = copy.deepcopy(self.draft)
        base_rev = self._rev(self.current, ms)
        start_rev = self._rev(start, ms)
        delta = target_amount(base_rev, target_change_pct, target_change_usd)
        goal = start_rev + delta
        up = delta > 0                       # revenue up -> discounts go DOWN
        step = -abs(float(max_change_pp)) if up else abs(float(max_change_pp))
        cells = self._cells(start, ps, keep_breaks, keep_zones)
        if not cells:
            raise ValueError("no cells left to change (all locked or kept)")
        orders = {"lowest_margin": lambda c: c["margin"] if up else -c["margin"],
                  "heaviest": lambda c: -c["lb"][0], "lightest": lambda c: c["lb"][0],
                  "farthest_zone": lambda c: -c["zone"], "nearest_zone": lambda c: c["zone"]}
        if priority not in orders and priority != "even":
            raise ValueError(f"priority must be one of {list(orders) + ['even']}")

        def apply(c, cell, pts):
            r = c["discounts"][cell["product"]][cell["row"]]
            k = f"z{cell['zone']}"
            r[k] = round(min(max(start["discounts"][cell["product"]][cell["row"]][k] + pts, S.DISCOUNT_LIMITS[0]),
                             S.DISCOUNT_LIMITS[1]), 4)

        def rev(c):
            return self._rev(c, ms)

        tol = base_rev * 0.00006                       # rounding tolerance (0.006%): the reported max (2 decimals) is reachable

        def reached(r):                               # exact, used while searching
            return r >= goal if up else r <= goal

        def feasible(r):                              # with tolerance, used only to decide possible / impossible
            return r >= goal - tol if up else r <= goal + tol

        def bisect(make):                             # make(f) -> contract with fraction f of the step; find f
            lo, hi = 0.0, 1.0
            for _ in range(26):
                mid = (lo + hi) / 2
                lo, hi = (lo, mid) if reached(rev(make(mid))) else (mid, hi)
            return make(round(hi, 7))

        if priority == "even":
            def make(f):
                c = copy.deepcopy(start)
                for cell in cells:
                    apply(c, cell, step * f)
                return c
            full = make(1.0)
            if not feasible(rev(full)):
                return self._not_reached(full, start_rev, base_rev, ms, len(cells), max_change_pp, accept_best)
            final, changed = (bisect(make) if reached(rev(full)) else full), cells
        else:
            cells.sort(key=orders[priority])
            c, changed, final = copy.deepcopy(start), [], None
            for cell in cells:
                trial = copy.deepcopy(c)
                apply(trial, cell, step)
                changed.append(cell)
                if reached(rev(trial)):
                    base_c = c
                    final = bisect(lambda f: (lambda x: (apply(x, cell, step * f), x)[1])(copy.deepcopy(base_c)))
                    break
                c = trial
            if final is None and feasible(rev(c)):        # within rounding of the maximum: take everything
                final = c
            if final is None:
                return self._not_reached(c, start_rev, base_rev, ms, len(cells), max_change_pp, accept_best)

        self.draft = final
        moves = []
        for cell in changed:
            k = f"z{cell['zone']}"
            old, new = start["discounts"][cell["product"]][cell["row"]][k], final["discounts"][cell["product"]][cell["row"]][k]
            if abs(new - old) > 1e-9:
                moves.append(f"{cell['product']} {cell['lb'][0]}-{cell['lb'][1]} lb z{cell['zone']}: {old}->{new}")
        return {"reachable": True, "priority": priority, "max_change_pp": max_change_pp, "cells_changed": len(moves),
                "changes": moves[:25] + (["..."] if len(moves) > 25 else []), **self.get_pnl(),
                "changed_product_view": self.get_pnl(ps), "changed_products_summary": self._summary(ps)}

    def _not_reached(self, best, start_rev, base_rev, ms, n_cells, cap, accept_best=False):
        r = self._rev(best, ms)
        if accept_best:                              # user asked for 'the best possible': write it to the draft
            self.draft = best
            return {"reachable": False, "proposal_changed": True, "note": f"target not reachable; BEST POSSIBLE applied "
                    f"({n_cells} cells at max {cap} pp)", **self.get_pnl()}
        return {"reachable": False, "proposal_changed": False,
                "note": f"target not reachable with {n_cells} changeable cells at max {cap} pp each; Proposed left unchanged. "
                        "Options: allow a bigger max_change_pp, more products, or unlock breaks.",
                "best_possible_extra_change_pct": round(100 * (r - start_rev) / base_rev, 2)}

    # ---------------- dilution ----------------
    def get_dilution(self, by="product", product=None):
        """Dilution = (draft total revenue - current) / current, same volume, grouped (computed in SQL)."""
        self._need()
        if by not in ("product", "weight_break", "zone"):
            raise ValueError("by must be product, weight_break or zone")
        p = norm_product(product) if product else None
        rows = E.dilution(self.account, self.current, self.draft, by, p)
        tot = E.dilution(self.account, self.current, self.draft, "product", p)
        cur, new = sum(r["current_rev"] for r in tot), sum(r["new_rev"] for r in tot)
        return {"by": by, "product": p or "all products combined",
                "rows": [{"group": r["grp"], "current_rev": round(r["current_rev"], 2), "new_rev": round(r["new_rev"], 2),
                          "change": round(r["change"], 2), "dilution_pct": round(r["dilution_pct"], 2)} for r in rows],
                "total_dilution_pct": round(100 * (new / cur - 1), 2)}

    def reset_draft(self):
        self._need()
        self.draft = copy.deepcopy(self.current)
        return {"done": "Proposed reset: it is now a copy of Current (earlier Proposed changes are gone)"}

    # ---- scenarios: compare options side by side without stacking them ----
    def compare_scenarios(self, options):
        """Run each option from the SAME starting Proposed, keep each result as a named scenario, then put Proposed
        back exactly as it was. Returns one comparison table."""
        self._need()
        if not options:
            return {"error": "give at least one option"}
        start, rows = copy.deepcopy(self.draft), []
        base_rev = E.revenue(self.account, self.current)
        for opt in options[:5]:
            name = str(opt.get("name") or f"Option {len(rows) + 1}")[:40]
            self.draft, errors = copy.deepcopy(start), []
            for st in opt.get("steps") or []:
                tool, args = st.get("tool"), dict(st.get("args") or {})
                if tool not in self.CHANGE_TOOLS:
                    errors.append(f"{tool}: not a change tool")
                    continue
                if tool == "optimize_discounts":
                    args.setdefault("accept_best", True)          # in a comparison, show the best this option can do
                r = self.call(tool, args)
                if isinstance(r, dict) and r.get("error"):
                    errors.append(f"{tool}: {r['error']}")
            pn = self.get_pnl()
            tot = pn["Total revenue (total $)"]
            row = {"scenario": name, "total_revenue": tot["proposed"],
                   "change_vs_current_usd": round(tot["proposed"] - base_rev, 2),
                   "change_vs_current_pct": round(100 * (tot["proposed"] / base_rev - 1), 2),
                   "operating_margin_pct": pn["Operating margin %"]["proposed"],
                   "customer_price_change_pct_by_product": {p: v for p, v in (pn.get("revenue_change_pct_by_product") or {}).items() if v},
                   "packages_at_minimum": pn["Packages at minimum"]["proposed"]}
            worst = max(row["customer_price_change_pct_by_product"].values(), default=0)
            row["usd_per_1pct_customer_price_change"] = round(row["change_vs_current_usd"] / worst, 0) if worst > 0 else None
            if errors:
                row["errors"] = errors
            rows.append(row)
            self.scenarios = [s for s in self.scenarios if s["name"] != name] + [{"name": name, "contract": copy.deepcopy(self.draft), "row": row}]
        self.draft = start                                             # Proposed is left exactly as it was
        ok = [r for r in rows if not r.get("errors")]
        best = max(ok, key=lambda r: r["total_revenue"])["scenario"] if ok else None
        return {"scenarios": rows, "most_revenue": best,
                "note": "Proposed was NOT changed. Each scenario was run from the same start; the user can view each one "
                        "with the 'Viewing' dropdown in the app and click 'Use as Proposed' to pick one."}

    CHANGE_TOOLS = ("set_discount", "change_discount", "set_surcharge_reduction", "set_dim_divisor",
                    "solve_discount_for_target", "solve_reduction_for_target", "optimize_discounts")

    def call(self, name, args):
        if name not in S.TOOL_RULES:
            return {"error": f"unknown tool {name}"}
        if getattr(self, "needs_base", False) and name in self.CHANGE_TOOLS + ("compare_scenarios",):
            return {"error": "Proposed already has unsaved changes and the user did not say what to build on. Ask: "
                             "'On top of Current, or on top of your Proposed changes?' and change nothing yet."}
        if getattr(self, "needs_number", False) and name in self.CHANGE_TOOLS + ("compare_scenarios",):  # set per request
            return {"error": "The user's request has no number (e.g. 'a bit'). Do not guess: ask the user how much "
                             "(e.g. +1% or +$5,000) and change nothing yet."}
        if name == "load_account" and getattr(self, "lock_account", None):       # set per request, see harness.run_turn
            hit = E.find_account((args or {}).get("account", ""))
            if not hit or hit["account_id"] != self.lock_account:
                other = f"{hit['account_id']} ({hit['name']})" if hit else f"'{(args or {}).get('account', '')}'"
                return {"error": f"The active account is {self.lock_account} and the user did not ask to switch. Do not "
                                 f"switch and do not answer about {other}. Tell the user the active account is "
                                 f"{self.lock_account} and that they can say 'open <account>' to switch."}
        try:
            return getattr(self, name)(**args)
        except Exception as e:                       # tool errors go back to the model, not crash the app
            return {"error": str(e)}

