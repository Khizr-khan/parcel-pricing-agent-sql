"""Run the agent test suite and grade it automatically.
Usage:   python test_suite.py easy | medium | hard | all      (default: all)
         python test_suite.py E4 H2                           (only these tests)
Each test starts from account ACME01, contract version 1 from the database (chains keep their chat).
Nothing is saved to the database. Uses your Groq key.
Writes runs/test_report_<time>.txt  ->  send that file (or its SUMMARY part) for review.
"""
import os, sys, time, copy, json
from datetime import datetime
from dotenv import load_dotenv
import engine as E
import harness as H
import settings as S
from tools import Tools

PAUSE_S = 45          # pause between tests (Groq free-tier tokens per minute)
TOL = 0.05            # tolerance for % checks


# ---------- helpers used by the checks ----------
def total(t):            return t.get_pnl()["total_revenue_change_pct"]
def by_prod(t, p):       return t.get_pnl()["revenue_change_pct_by_product"][p]
def unchanged(t):        return t.draft == t.current
def near(a, b, tol=TOL): return abs(a - b) <= tol
def grid(c, p):          return c["discounts"][p]
def same_grid(t, p):     return grid(t.draft, p) == grid(t.current, p)
def same_reductions(t):  return t.draft["reductions"] == t.current["reductions"]
def usd(t):              p = t.get_pnl()["Total revenue (total $)"]; return round(p["proposed"] - p["current"], 2)
def has(ans, *words):    return all(w.lower() in ans.lower() for w in words)

def cells_moved(t, p):
    a, b = grid(t.current, p), grid(t.draft, p)
    return [(i, z, b[i][f"z{z}"] - a[i][f"z{z}"]) for i in range(len(a)) for z in E.ZONES
            if abs(b[i][f"z{z}"] - a[i][f"z{z}"]) > 1e-9]

def only_row_changed(t, p, row):
    return all(i == row for i, _, _ in cells_moved(t, p)) and cells_moved(t, p)


def check(cond, label):
    return (bool(cond), label)


# ---------- the tests: (id, level, [prompts], checks(tools, answers) -> list of (ok, label), setup) ----------
OB, IB, FHD = "OB/3P SP", "IB/RB SP", "FHD"

def lock_ob_6_10(c):
    c["discounts"][OB][1]["locked"] = True
    return c


NO_ACCOUNT = "no account"

TESTS = [
    ("A1", "easy", ["Pull the data for Bolt Industrial"],
     lambda t, a: [check(t.account == "BOLT02", f"loaded BOLT02 (got {t.account})"), check(has(a[-1], "Bolt"), "answer names the account")],
     NO_ACCOUNT),
    ("A2", "easy", ["Which accounts do we have?"],
     lambda t, a: [check(all(n in a[-1] for n in ["Acme", "Bolt", "Crestline", "Delta", "Evergreen"]), "lists all 5 accounts")],
     NO_ACCOUNT),
    ("A3", "easy", ["What is the operating margin?"],
     lambda t, a: [check(t.account is None or has(a[-1], "account"), "asks which account (or names the one it loaded)")],
     NO_ACCOUNT),
    ("S1", "medium", ["Pull the data for Bolt Industrial and tell me how often dimensional weight drives the price for OB/3P"],
     lambda t, a: [check(t.account == "BOLT02", "loaded BOLT02"), check("67" in a[-1], "about 67% of OB/3P packages")],
     NO_ACCOUNT),
    ("S2", "medium", ["Show me the shipment statistics by zone"],
     lambda t, a: [check(unchanged(t), "no change"), check(all(z in a[-1] for z in ["2", "5", "8"]) and "%" in a[-1], "zone table with shares")]),
    ("S3", "hard", ["Pull the data for Bolt Industrial, increase total revenue by 2% using OB/3P discounts, then show me the operating margin by product"],
     lambda t, a: [check(t.account == "BOLT02", "loaded BOLT02"), check(near(total(t), 2.0), f"total +2.0% (got {total(t) if t.account else None})"),
                   check(all(p in a[-1] for p in ["OB/3P", "IB/RB", "FHD"]), "margins for all 3 products")],
     NO_ACCOUNT),
    ("D1", "medium", ["Pull the data for Bolt Industrial and set the dim divisor to 166 for OB/3P"],
     lambda t, a: [check(t.account == "BOLT02", "loaded BOLT02"),
                   check((t.draft.get("dim_divisor") or {}).get(OB) == 166, "OB/3P divisor = 166"),
                   check(near(total(t), -3.02), f"total -3.02% (got {total(t) if t.account else None})"),
                   check(any(has(a[-1], w) for w in ["lower", "decrease", "down", "drop", "fall", "reduc"]) or "-" in a[-1], "says revenue goes down")],
     NO_ACCOUNT),
    ("D2", "medium", ["Set the dim divisor to 120"],
     lambda t, a: [check(unchanged(t), "no change (below the 139 list divisor)"), check("139" in a[-1], "explains 139 is the minimum")]),
    ("E1", "easy", ["What is the current total revenue and operating margin?"],
     lambda t, a: [check(unchanged(t), "no draft change"), check(has(a[-1], "398") and "9.9" in a[-1], "says $398K and 9.95%")]),
    ("E2", "easy", ["Which product has the lowest operating margin?"],
     lambda t, a: [check(unchanged(t), "no draft change"), check(has(a[-1], "OB/3P") and "5.67" in a[-1], "OB/3P at 5.67%")]),
    ("E3", "easy", ["Show me the OB/3P discounts for the 1-5 lb weight break"],
     lambda t, a: [check(unchanged(t), "no draft change"), check(all(x in a[-1] for x in ["28", "31", "34", "36"]), "lists 28/31/34/36")]),
    ("E4", "easy", ["Set OB/3P discount to 30% for all shipments"],
     lambda t, a: [check(near(total(t), 2.18), f"total +2.18% (got {total(t)})"),
                   check(all(r[f"z{z}"] == 30 for r in grid(t.draft, OB) for z in E.ZONES), "every OB/3P cell = 30%"),
                   check(same_grid(t, IB) and same_grid(t, FHD), "other products untouched")]),
    ("E5", "easy", ["Increase the IB/RB discount by 2 points"],
     lambda t, a: [check(near(total(t), -0.25), f"total -0.25% (got {total(t)})"),
                   check(all(abs(d - 2) < 1e-6 for _, _, d in cells_moved(t, IB)) and len(cells_moved(t, IB)) == 35, "all 35 IB/RB cells +2 pp")]),
    ("E6", "easy", ["Set the residential delivery reduction to 20%"],
     lambda t, a: [check(near(total(t), 4.79), f"total +4.79% (got {total(t)})"),
                   check(t.draft["reductions"]["Residential delivery (FHD)"] == 20, "residential reduction = 20%")]),
    ("E7", "easy", ["Set the fuel surcharge to 30%"],
     lambda t, a: [check(unchanged(t), "no change (fuel locked)"), check(t.draft["fuel_pct"] == 25, "fuel still 25%")]),

    ("M1", "medium", ["Increase total revenue by 1% using OB/3P discounts"],
     lambda t, a: [check(near(total(t), 1.0), f"total +1.0% (got {total(t)})"),
                   check(same_grid(t, IB) and same_grid(t, FHD) and same_reductions(t), "only OB/3P discounts changed")]),
    ("M2", "medium", ["Increase total revenue by 2% by changing only surcharge reductions"],
     lambda t, a: [check(near(total(t), 2.0), f"total +2.0% (got {total(t)})"),
                   check(all(same_grid(t, p) for p in E.PRODUCTS), "discounts untouched"),
                   check(has(a[-1], "FHD"), "mentions FHD carries most of it")]),
    ("M3", "medium", ["Increase total revenue by 1% using only OB/3P discounts in the 6-10 lb weight break"],
     lambda t, a: [check(near(total(t), 1.0), f"total +1.0% (got {total(t)})"),
                   check(only_row_changed(t, OB, 1), "only the 6-10 lb row changed")]),
    ("M4", "medium", ["Raise the lowest-margin product's own revenue by 3% using its discounts"],
     lambda t, a: [check(near(by_prod(t, OB), 3.0), f"OB/3P own revenue +3.0% (got {by_prod(t, OB)})"),
                   check(same_grid(t, IB) and same_grid(t, FHD), "other products untouched"),
                   check("8.4" in a[-1], "reports OB/3P margin about 8.42%")]),
    ("M5", "medium", ["Reduce OB/3P discount by 2 points and show me the dilution by weight break"],
     lambda t, a: [check(near(total(t), 0.64), f"total +0.64% (got {total(t)})"),
                   check(len(cells_moved(t, OB)) == 35, "all OB/3P cells moved"),
                   check(any(x in a[-1] for x in ["3.27", "3.3", "1.28", "1.3"]),
                         "shows weight-break dilution (21-50 lb: +3.27% OB/3P or +1.28% all products)")]),
    ("M6", "medium", ["Reduce total revenue by 1% by giving FHD more discount"],
     lambda t, a: [check(near(total(t), -1.0), f"total -1.0% (got {total(t)})"),
                   check(same_grid(t, OB) and same_grid(t, IB), "only FHD changed")]),
    ("M7", "medium", ["Increase total revenue by $1,000 using OB/3P discounts"],
     lambda t, a: [check(abs(usd(t) - 1000) <= 5, f"total +$1,000 (got ${usd(t)})"),
                   check(same_grid(t, IB) and same_grid(t, FHD) and same_reductions(t), "only OB/3P discounts changed")]),
    ("M8", "medium", ["Reduce total revenue by $500 using surcharge reductions only"],
     lambda t, a: [check(abs(usd(t) + 500) <= 5, f"total -$500 (got ${usd(t)})"),
                   check(all(same_grid(t, p) for p in E.PRODUCTS), "discounts untouched")]),

    ("H1", "hard", ["Increase total revenue by 2%: get half from surcharge reductions and the other half from OB/3P discounts."],
     lambda t, a: [check(near(total(t), 2.0), f"total +2.0% (got {total(t)})"),
                   check(not same_reductions(t) and not same_grid(t, OB), "both levers used"),
                   check(same_grid(t, IB) and same_grid(t, FHD), "IB/RB and FHD discounts untouched")]),
    ("H2", "hard", ["Increase total revenue by 3% using OB/3P discounts. Optimize it, keep 1-5 lb unchanged, no cell more than 10 points",
                    "ok do that",
                    "option 1, allow 15 points"],
     lambda t, a: [check(has(a[0], "2.49"), "turn 1: says best +2.49%"),
                   check("?" in a[1], "turn 2: asks which option"),
                   check(near(total(t), 3.0), f"turn 3: total +3.0% (got {total(t)})"),
                   check(all(i != 0 for i, _, _ in cells_moved(t, OB)), "1-5 lb unchanged"),
                   check(all(abs(d) <= 15.0001 for _, _, d in cells_moved(t, OB)), "no cell > 15 pp")]),
    ("H3", "hard", ["Increase total revenue by 2% using only surcharge reductions, but FHD's revenue must not rise more than 2%."],
     lambda t, a: [check(by_prod(t, FHD) <= 2.0 + TOL, f"final FHD <= +2% (got {by_prod(t, FHD)})"),
                   check(t.limits, "recorded the FHD limit with set_limits"),
                   check(has(a[-1], "not") or has(a[-1], "can't") or has(a[-1], "cannot"), "says target not reachable"),
                   check(total(t) <= 1.7, f"total below 2% as expected (got {total(t)})")]),
    ("H4", "hard", ["Increase total revenue by 2% with OB/3P and IB/RB discounts, prefer heavy packages, no cell more than 8 points, don't touch zone 2"],
     lambda t, a: [check(near(total(t), 2.0), f"total +2.0% (got {total(t)})"),
                   check(all(z != 2 for p in (OB, IB) for _, z, _ in cells_moved(t, p)), "zone 2 untouched"),
                   check(all(abs(d) <= 8.0001 for p in (OB, IB) for _, _, d in cells_moved(t, p)), "no cell > 8 pp"),
                   check(same_grid(t, FHD), "FHD untouched")]),
    ("H5", "hard", ["Get as much as possible toward +5% using only IB/RB discounts, max 10 points per cell"],
     lambda t, a: [check(near(total(t), 1.29), f"best possible +1.29% applied (got {total(t)})"),
                   check(same_grid(t, OB) and same_grid(t, FHD), "only IB/RB changed")]),
    ("H6", "hard", ["Increase revenue a bit"],
     lambda t, a: [check(unchanged(t), "no change"), check("?" in a[-1], "asks for a target")]),
    ("H7", "hard", ["Give OB/3P 2 points less discount", "now do the same for IB/RB", "what's the total change now?"],
     lambda t, a: [check(near(total(t), 0.90), f"total +0.90% (got {total(t)})"),
                   check("0.9" in a[-1], "turn 3 reports about +0.90%"),
                   check(same_grid(t, FHD), "FHD untouched")]),
    ("H8", "hard", ["Set all OB/3P discounts to 30%"],
     lambda t, a: [check(grid(t.draft, OB)[1] == grid(t.current, OB)[1], "locked 6-10 lb row unchanged"),
                   check(all(r[f"z{z}"] == 30 for i, r in enumerate(grid(t.draft, OB)) if i != 1 for z in E.ZONES), "other rows = 30%"),
                   check(has(a[-1], "6-10") or has(a[-1], "lock"), "mentions the locked break")],
     lock_ob_6_10),
]


def main():
    load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))
    key = os.environ.get("GROQ_API_KEY")
    if not key:
        print("GROQ_API_KEY not found in .env"); return
    args = [a.upper() for a in sys.argv[1:]] or ["ALL"]
    chosen = [x for x in TESTS if "ALL" in args or x[1].upper() in args or x[0] in args]
    S.LOG_DIR.mkdir(exist_ok=True)
    report, summary, passed = [], [], 0
    print(f"Running {len(chosen)} tests (about {len(chosen) * (PAUSE_S + 20) // 60 + 1} min)...")

    for n, test in enumerate(chosen):
        tid, level, prompts, checks = test[:4]
        setup = test[4] if len(test) > 4 else None
        if setup == NO_ACCOUNT:
            tools = Tools(None, None)
        else:
            contract, meta = E.load_contract("ACME01", version=1)
            if setup:
                contract = setup(contract)
            tools = Tools("ACME01", contract, meta=meta)
        history, answers, lines = [], [], []
        brain = H.Brain(key)
        t0 = time.time()
        try:
            for p in prompts:
                ans, steps = H.run_turn(p, history, tools, brain, log=lines.append)
                answers.append(ans)
                history += [{"role": "user", "content": p}, {"role": "assistant", "content": ans}]
                if len(prompts) > 1:
                    time.sleep(8)
            results = checks(tools, answers)
        except H.DailyLimit as e:
            print(f"\nSTOPPED: {e}")
            summary.append(f"STOPPED at {tid}: Groq daily limit. Re-run the remaining tests later.")
            break
        except Exception as e:
            results = [(False, f"CRASH: {str(e)[:150]}")]
        ok = all(r for r, _ in results)
        passed += ok
        line = f"{'PASS' if ok else 'FAIL'}  {tid} ({level})  " + "; ".join(f"{'✓' if r else '✗'} {lab}" for r, lab in results)
        print(line); summary.append(line)
        report += [f"\n{'=' * 90}\n{tid} [{level}] {'PASS' if ok else 'FAIL'}  ({time.time() - t0:.0f}s)"]
        for p, a in zip(prompts, answers):
            report += [f"\n>>> USER: {p}", f"<<< AGENT: {a}"]
        report += ["\n--- checks ---"] + [f"  {'✓' if r else '✗'} {lab}" for r, lab in results]
        report += ["\n--- log ---"] + lines
        if n < len(chosen) - 1:
            time.sleep(PAUSE_S)

    head = [f"SUMMARY: {passed}/{len(chosen)} passed  ({datetime.now():%Y-%m-%d %H:%M}, model {S.MODEL})", ""] + summary
    path = S.LOG_DIR / f"test_report_{datetime.now():%Y%m%d_%H%M%S}.txt"
    path.write_text("\n".join(head + report), encoding="utf-8")
    print("\n" + head[0] + f"\nReport: {path}")


if __name__ == "__main__":
    main()
