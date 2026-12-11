"""Pricing agent (SQL edition).  Run:  streamlit run app.py
Two contracts per account: CURRENT (live) and PROPOSED (what-if; 0 = default). Every number comes from SQL (engine.py).
The agent chat is on every screen; the agent works on the proposal and never saves."""
import copy, os
import pandas as pd
import streamlit as st
from dotenv import load_dotenv
import engine as E
import harness as H
from tools import Tools

load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))
st.set_page_config(page_title="Pricing Agent (SQL)", layout="wide")

# ---------------- state ----------------
S = st.session_state
for k, v in {"account": None, "meta": None, "pmeta": None, "saved_current": None, "current": None,
             "saved_proposed": None, "proposed": None, "draft": None, "draft_base": "proposed",
             "rated": False, "chat": [], "ver": 0}.items():
    S.setdefault(k, v)


def recalc():
    """Freeze what the P&L shows (it only changes when this runs = 'Rerate')."""
    S.calc = {"current": copy.deepcopy(S.current),
              "proposed": copy.deepcopy(S.proposed) if S.rated else None,
              "draft": copy.deepcopy(S.draft) if S.draft else None}


def open_account(account_id):
    cur, meta = E.load_contract(account_id)
    prop, pmeta = E.load_contract(account_id, kind="proposed")
    S.account, S.meta, S.pmeta = account_id, meta, pmeta
    S.saved_current, S.current = cur, copy.deepcopy(cur)
    S.saved_proposed, S.proposed = prop, copy.deepcopy(prop)
    S.draft, S.rated = None, False
    S.ver += 1
    recalc()


@st.cache_data(ttl=300)
def accounts():
    return E.list_accounts()


@st.cache_data
def surcharge_table():
    return E.surcharge_list()


@st.cache_data(ttl=600)
def surcharge_counts(account_id):
    return E.surcharge_counts(account_id)


if "calc" not in S:
    recalc()
loaded = S.account is not None
stale = loaded and (S.calc["current"] != S.current or (S.rated and S.calc["proposed"] != S.proposed))
cur_unsaved = loaded and S.current != S.saved_current
prop_unsaved = loaded and S.proposed != S.saved_proposed
prop_blank = loaded and E.is_blank(S.proposed)


def money(v): return f"${v:,.2f}"
def pct(v): return f"{v:,.1f}%"


def filters(page_key):
    f1, f2, f3 = st.columns([1.2, 1.4, 1.2])
    pick = f1.selectbox("Product", ["All products (total)"] + E.PRODUCTS, key=f"{page_key}_prod")
    lb = f2.slider("Billable weight (lb)", 1, 150, (1, 150), key=f"{page_key}_lb")
    zn = f3.slider("Zone", 2, 8, (2, 8), key=f"{page_key}_zone")
    sel = None if pick.startswith("All") else [pick]
    return sel, lb, zn, f"{pick} · {lb[0]}-{lb[1]} lb · zones {zn[0]}-{zn[1]}"


def apply_draft():
    S.proposed, S.draft, S.rated, S.ver = S.draft, None, True, S.ver + 1
    recalc()


def draft_buttons(where):
    a, b, _ = st.columns([1, 1, 3])
    if a.button("Apply draft to Proposed", type="primary", key=f"apply_{where}", width="stretch"):
        apply_draft()
        st.rerun()
    if b.button("Discard draft", key=f"discard_{where}", width="stretch"):
        S.draft = None
        recalc()
        st.rerun()


def highlight_changes(new: pd.DataFrame, old: pd.DataFrame):
    same_shape = new.shape == old.shape and list(new.columns) == list(old.columns)
    def color(_):
        if not same_shape:
            return pd.DataFrame("background-color:#fff3b0", index=new.index, columns=new.columns)
        return new.ne(old.values).replace({True: "background-color:#fff3b0;font-weight:700", False: ""})
    return new.style.apply(color, axis=None)


def draft_base():
    return S.current if S.draft_base == "current" else S.proposed


# ---------------- agent ----------------
def run_agent(msg):
    """One agent turn. The agent works on the proposal (or on a copy of current if the proposal is blank)."""
    key = os.environ.get("GROQ_API_KEY")
    if not key:
        return "GROQ_API_KEY not found (.env or Streamlit secrets).", [], None
    if S.account:
        seeded = E.is_blank(S.proposed)
        base = S.draft or (copy.deepcopy(S.current) if seeded else S.proposed)
        tools = Tools(S.account, S.current, base, S.meta, seeded=seeded and not S.draft)
    else:
        tools = Tools(None, None)
    try:
        hist = [{"role": m["role"], "content": m["content"]} for m in S.chat[:-1]]
        lines = []
        answer, steps = H.run_turn(msg, hist, tools, H.Brain(key), log=lambda x: (print(x), lines.append(x)))
        H.save_log(lines + ["", "ANSWER:", answer])
    except H.DailyLimit as e:
        answer, steps = f"⏳ {e}", []
    except Exception as e:
        answer, steps = f"Error: {e}", []
    return answer, steps, tools


def chat_panel(where):
    st.subheader("Pricing agent")
    if S.draft:
        st.info("The agent has a draft ('Agent draft' column / yellow cells).")
        draft_buttons(f"chat_{where}")
    box = st.container(height=520)
    if not S.chat:
        box.caption("Try: *Pull the data for Acme* · *Which product has the lowest margin?* · "
                    "*Increase total revenue by 2% using OB/3P discounts*")
    for m in S.chat:
        with box.chat_message(m["role"]):
            st.markdown(m["content"])
            if m.get("steps"):
                with st.expander(f"{len(m['steps'])} tool calls"):
                    for s in m["steps"]:
                        st.code(f"{s['tool']}({s['args']})", language="text")
    with st.form(f"ask_{where}", clear_on_submit=True):
        msg = st.text_area("Ask the agent", height=80, placeholder="e.g. Pull the data for Bolt Industrial")
        sent = st.form_submit_button("Send", type="primary", disabled=bool(S.get("pending")))
    if sent and msg.strip():                               # step 1: show the message right away
        S.chat.append({"role": "user", "content": msg})
        S.pending = msg
        st.rerun()
    if S.get("pending"):                                   # step 2: run the agent
        msg = S.pending
        with box.chat_message("assistant"):
            with st.spinner("Working on it… every number comes from SQL"):
                answer, steps, tools = run_agent(msg)
        S.pending = None
        if tools is not None:
            if tools.loaded:                               # the agent opened an account: switch the app to it
                cur, prop = copy.deepcopy(tools.current), copy.deepcopy(tools.proposed)
                S.account, S.meta, S.pmeta = tools.account, tools.meta, E.load_contract(tools.account, kind="proposed")[1]
                S.saved_current, S.current = cur, copy.deepcopy(cur)
                S.saved_proposed, S.proposed = prop, copy.deepcopy(prop)
                S.draft, S.rated, S.ver = None, False, S.ver + 1
            if S.account and tools.draft is not None:
                base = S.current if tools.seeded or (tools.loaded and E.is_blank(S.proposed)) else S.proposed
                S.draft_base = "current" if base is S.current else "proposed"
                S.draft = tools.draft if tools.draft != base else None
            recalc()
        S.chat.append({"role": "assistant", "content": answer or "(no answer)", "steps": steps})
        st.rerun()


# ---------------- sidebar ----------------
st.sidebar.title("Pricing Agent · SQL")
acc = accounts()
labels = {a["account_id"]: f"{a['account_id']} · {a['name']}" for a in acc}
options = ["— none —"] + list(labels)
choice = st.sidebar.selectbox("Account", options, index=options.index(S.account) if S.account in options else 0,
                              format_func=lambda k: labels.get(k, k), key=f"acct_{S.ver}")
if choice != "— none —" and choice != S.account:
    open_account(choice)
    st.rerun()

PAGES = ["Shipments", "Discounts", "Surcharges", "P&L"]
if "page" not in S:                                      # first load: take the page from the URL (so refresh keeps it)
    start = st.query_params.get("page", "Shipments")
    S.page = start if start in PAGES else "Shipments"
page = st.sidebar.radio("Screen", PAGES, key="page")      # stable widget identity: every click switches immediately
st.query_params["page"] = page

if loaded:
    st.sidebar.caption(f"Current: **v{S.meta['version']}** · {S.meta['saved_at']:%Y-%m-%d %H:%M}  \n"
                       + (f"Proposed: **v{S.pmeta['version']}** · {S.pmeta['saved_at']:%Y-%m-%d %H:%M}"
                          if S.pmeta else "Proposed: not saved yet"))
    st.sidebar.divider()
    if st.sidebar.button("🔄 Rerate (calculate P&L)", type="primary" if (stale or not S.rated) else "secondary",
                         width="stretch"):
        S.rated = True
        recalc()
        st.rerun()
    if stale:
        st.sidebar.warning("Inputs changed. Click Rerate.")
    st.sidebar.divider()
    note = st.sidebar.text_input("Note for the save", placeholder="e.g. +2% via OB/3P discounts", key=f"note_{S.ver}")
    c1, c2 = st.sidebar.columns(2)
    if c1.button("💾 Save current", disabled=not cur_unsaved, width="stretch"):
        E.save_contract(S.account, S.current, note or "current saved from app", "app", "current")
        S.saved_current, S.meta = copy.deepcopy(S.current), E.load_contract(S.account)[1]
        accounts.clear()
        S.flash = f"Saved Current as v{S.meta['version']}."
        st.rerun()
    if c2.button("💾 Save proposed", disabled=not prop_unsaved, width="stretch"):
        E.save_contract(S.account, S.proposed, note or "proposal saved from app", "app", "proposed")
        S.saved_proposed, S.pmeta = copy.deepcopy(S.proposed), E.load_contract(S.account, kind="proposed")[1]
        S.flash = f"Saved Proposed as v{S.pmeta['version']}."
        st.rerun()
    if st.sidebar.button("✅ Make proposed the current contract", disabled=prop_blank, width="stretch"):
        v = E.save_contract(S.account, S.proposed, note or "accepted proposal", "app", "current")
        E.save_contract(S.account, E.blank_contract(S.proposed), f"cleared after acceptance (current v{v})", "app", "proposed")
        open_account(S.account)
        accounts.clear()
        S.flash = f"Proposed is now Current (v{v}). Proposed is blank again."
        st.rerun()
    st.sidebar.caption(("Unsaved: " + ", ".join(x for x, f in [("current", cur_unsaved), ("proposed", prop_unsaved)] if f))
                       if (cur_unsaved or prop_unsaved) else "No unsaved changes.")
    if st.sidebar.button("↩ Discard unsaved changes", width="stretch", disabled=not (cur_unsaved or prop_unsaved or S.draft)):
        open_account(S.account)
        st.rerun()
    with st.sidebar.expander("Saved versions"):
        for h in E.history(S.account):
            st.write(f"{h['kind']} v{h['version']} · {h['created_at']:%Y-%m-%d %H:%M} · {h['created_by']} · {h['note']}")
st.sidebar.caption("FedEx Ground single-piece, 2026 public list rates and surcharges. "
                   "Accounts, shipments, contracts and costs are made up. Independent demo.")

# ---------------- layout: page left, chat right (every screen) ----------------
main, side = st.columns([2.3, 1])
with side:
    chat_panel(page)

with main:
    if S.get("flash"):
        st.success(S.pop("flash"))
    if not loaded:
        st.header(page)
        st.info("No account loaded. Ask the agent on the right, e.g. **“Pull the data for Acme Home Goods”**, "
                "or pick one in the side panel.")
        st.dataframe(pd.DataFrame(acc)[["account_id", "name", "segment", "packages", "version"]]
                     .rename(columns={"version": "current version"}), hide_index=True, width="stretch")
        st.stop()
    name = labels[S.account]

    # ---------------- Shipments ----------------
    if page == "Shipments":
        st.header(f"Shipments 2026 · {name}")
        sel, lb, zn, scope = filters("ship")
        head, by_zone, by_prod, detail = E.shipment_summary(S.account, sel, lb, zn)
        st.caption(f"Showing: **{scope}** (billable weight at the list divisor 139)")
        if not head["packages"]:
            st.warning("No packages match. Widen the filters.")
            st.stop()
        c = st.columns(6)
        c[0].metric("Packages", f"{head['packages']:,}")
        c[1].metric("ADV (÷255 days)", f"{head['adv']:,.1f}")
        c[2].metric("Avg billable lb", f"{head['avg_lb']:.1f}")
        c[3].metric("Residential", pct(head["resi_pct"]))
        c[4].metric("With DAS", pct(head["das_pct"]))
        c[5].metric("AHS / oversize", f"{head['handling']:,}")
        a, b = st.columns(2)
        a.subheader("Packages by zone")
        a.bar_chart(pd.DataFrame(by_zone).pivot(index="zone", columns="product", values="n").fillna(0))
        b.subheader("ADV by product")
        b.dataframe(pd.DataFrame(by_prod).set_index("product").round(1).rename(columns={"adv": "ADV"}), width="stretch")
        st.subheader("Package detail (first 2,000)")
        st.dataframe(pd.DataFrame(detail), width="stretch", hide_index=True, height=380)

    # ---------------- Discounts ----------------
    elif page == "Discounts":
        st.header(f"Discounts · {name}")
        prod = st.selectbox("Product", E.PRODUCTS)
        tab_cur, tab_prop = st.tabs(["Current", "Proposed"])
        cfg = {"from_lb": st.column_config.NumberColumn("From lb", min_value=1, max_value=150, step=1),
               "to_lb": st.column_config.NumberColumn("To lb", min_value=1, max_value=150, step=1),
               **{f"z{z}": st.column_config.NumberColumn(f"Zone {z} %", min_value=0, max_value=90, format="%.2f")
                  for z in E.ZONES},
               "locked": st.column_config.CheckboxColumn("🔒 Locked", default=False)}

        def grid_editor(kind):
            contract, saved = (S.current, S.saved_current) if kind == "current" else (S.proposed, S.saved_proposed)
            grid = pd.DataFrame(contract["discounts"][prod])
            if "locked" not in grid:
                grid["locked"] = False
            grid["locked"] = grid["locked"].fillna(False).astype(bool)
            edited = st.data_editor(grid, column_config=cfg, num_rows="dynamic", hide_index=True, width="stretch",
                                    key=f"disc_{kind}_{prod}_{S.ver}")
            minc = st.number_input("Minimum net charge per package ($)" + (" (0 = no minimum)" if kind == "proposed" else ""),
                                   value=float(contract["min_charge"].get(prod, 0)), step=0.25, key=f"min_{kind}_{prod}_{S.ver}")
            edited["locked"] = edited["locked"].fillna(False).astype(bool)
            rows = edited.dropna().sort_values("from_lb").to_dict("records")
            for p in E.check_breaks(rows):
                st.warning(p)
            b1, b2, b3, b4 = st.columns([1, 1, 1.2, 1.6])
            if b1.button("Apply edits", type="primary", key=f"apply_{kind}", width="stretch"):
                contract["discounts"][prod] = [{k: (int(v) if k in ("from_lb", "to_lb") else bool(v) if k == "locked"
                                                    else float(v)) for k, v in r.items()} for r in rows]
                contract["min_charge"][prod] = float(minc)
                S.ver += 1
                S.flash = f"{kind.title()} {prod} edits applied (not saved). Rerate to see them in the P&L."
                st.rerun()
            if b2.button("Undo edits", key=f"undo_{kind}", width="stretch"):
                S.ver += 1
                st.rerun()
            if b3.button("Reset to saved", key=f"reset_{kind}", width="stretch"):
                contract["discounts"][prod] = copy.deepcopy(saved["discounts"][prod])
                contract["min_charge"][prod] = saved["min_charge"].get(prod, 0)
                S.ver += 1
                st.rerun()
            if kind == "proposed" and b4.button("Copy current → proposed", key="copy_disc", width="stretch"):
                S.proposed["discounts"][prod] = copy.deepcopy(S.current["discounts"][prod])
                S.proposed["min_charge"][prod] = S.current["min_charge"].get(prod, 0)
                S.ver += 1
                st.rerun()

        with tab_cur:
            st.caption("The live contract. Edits here change Current once you **Save current**.")
            grid_editor("current")
        with tab_prop:
            if S.draft:
                base = draft_base()
                st.info(f"The agent's DRAFT (yellow = changed vs {S.draft_base}). Apply it to Proposed or Discard it.")
                draft_buttons("disc")
                zc = [f"z{z}" for z in E.ZONES]
                new = pd.DataFrame(S.draft["discounts"][prod]).set_index(["from_lb", "to_lb"])[zc]
                old = pd.DataFrame(base["discounts"][prod]).set_index(["from_lb", "to_lb"])[zc]
                new.columns = old.columns = [f"Zone {z} %" for z in E.ZONES]
                st.dataframe(highlight_changes(new, old).format("{:.2f}"), width="stretch")
                st.write(f"Minimum net charge: **${S.draft['min_charge'].get(prod, 0):.2f}**")
            else:
                st.caption("What-if contract. **0 = default** (0% discount = list price; minimum 0 = none). "
                           "Fill it by hand, with *Copy current → proposed*, or ask the agent.")
                grid_editor("proposed")

    # ---------------- Surcharges ----------------
    elif page == "Surcharges":
        st.header(f"Surcharges · {name}")
        st.caption("2026 list amounts by zone band. Current = live contract; Proposed = what-if (**0 = default**: "
                   "0% reduction, dim divisor 139, fuel 25%).")
        if S.draft:
            base = draft_base()
            st.info(f"The agent's DRAFT (yellow = changed vs {S.draft_base}). Apply it to Proposed or Discard it.")
            draft_buttons("sur")
            new = pd.DataFrame({"Reduction %": S.draft["reductions"]})
            old = pd.DataFrame({"Reduction %": base["reductions"]})
            st.dataframe(highlight_changes(new, old).format("{:.2f}"), width="stretch")
            dn = pd.DataFrame({"Dim divisor": S.draft["dim_divisor"]})
            do = pd.DataFrame({"Dim divisor": base["dim_divisor"]})
            st.dataframe(highlight_changes(dn, do).format("{:.0f}"), width="stretch")
            st.write(f"Fuel %: **{S.draft['fuel_pct']:.2f}**")
            st.stop()
        counts = surcharge_counts(S.account)
        tbl = pd.DataFrame([{"Surcharge": n, **{b: v for b, v in zip(E.BANDS, vals)},
                             "Current reduction %": float(S.current["reductions"].get(n, 0)),
                             "Proposed reduction %": float(S.proposed["reductions"].get(n, 0)),
                             "Packages hit": int(counts.get(n, 0))} for n, vals in surcharge_table().items()])
        cfg = {b: st.column_config.NumberColumn(b, format="$%.2f", disabled=True) for b in E.BANDS}
        cfg.update({"Surcharge": st.column_config.TextColumn(disabled=True),
                    "Packages hit": st.column_config.NumberColumn(disabled=True),
                    "Current reduction %": st.column_config.NumberColumn(min_value=0, max_value=100, format="%.2f"),
                    "Proposed reduction %": st.column_config.NumberColumn(min_value=0, max_value=100, format="%.2f")})
        sur_ed = st.data_editor(tbl, column_config=cfg, hide_index=True, width="stretch", key=f"sur_{S.ver}")

        st.caption("**Dim divisor:** dimensional weight = L × W × H ÷ divisor; billable weight = the larger of actual and "
                   "dimensional weight. List = 139; a **higher** divisor lowers billable weight and price (cost unchanged).")
        dims_c = {r["grp"]: r["result"] for r in E.stats(S.account, S.current, "product")}          # SQL
        dims_p = {r["grp"]: r["result"] for r in E.stats(S.account, S.proposed, "product")} if S.rated else {}
        terms = pd.DataFrame([{"Product": p,
                               "Current dim divisor": float(S.current["dim_divisor"].get(p, 139)),
                               "Proposed dim divisor": float(S.proposed["dim_divisor"].get(p, 0)),
                               "Packages": dims_c.get(p, {}).get("packages", 0),
                               "Priced on dim weight % (current)": dims_c.get(p, {}).get("dim_weight_drives_price_pct", 0.0),
                               "Priced on dim weight % (proposed)": dims_p.get(p, {}).get("dim_weight_drives_price_pct")}
                              for p in E.PRODUCTS])
        tcfg = {"Product": st.column_config.TextColumn(disabled=True),
                "Current dim divisor": st.column_config.NumberColumn(min_value=139, max_value=250, step=1, format="%.0f"),
                "Proposed dim divisor": st.column_config.NumberColumn(min_value=0, max_value=250, step=1, format="%.0f",
                                                                      help="0 = default 139; otherwise 139-250"),
                "Packages": st.column_config.NumberColumn(disabled=True, format="%d"),
                "Priced on dim weight % (current)": st.column_config.NumberColumn(disabled=True, format="%.1f%%"),
                "Priced on dim weight % (proposed)": st.column_config.NumberColumn(disabled=True, format="%.1f%%")}
        terms_ed = st.data_editor(terms, column_config=tcfg, hide_index=True, width="stretch", key=f"terms_{S.ver}")
        f1, f2, _ = st.columns([1, 1, 1])
        fuel_c = f1.number_input("Current fuel %", value=float(S.current["fuel_pct"]), step=0.25, key=f"fuelc_{S.ver}")
        fuel_p = f2.number_input("Proposed fuel % (0 = default 25)", value=float(S.proposed["fuel_pct"]), step=0.25,
                                 key=f"fuelp_{S.ver}")
        st.caption("FSC = (Net + ESC) × fuel %.")
        b1, b2, b3, b4 = st.columns([1, 1, 1.2, 1.6])
        if b1.button("Apply edits", type="primary", width="stretch"):
            recs = sur_ed.to_dict("records")
            S.current["reductions"] = {r["Surcharge"]: float(r["Current reduction %"] or 0) for r in recs}
            S.proposed["reductions"] = {r["Surcharge"]: float(r["Proposed reduction %"] or 0) for r in recs}
            for r in terms_ed.to_dict("records"):
                S.current["dim_divisor"][r["Product"]] = float(min(max(r["Current dim divisor"] or 139, 139), 250))
                d = float(r["Proposed dim divisor"] or 0)
                S.proposed["dim_divisor"][r["Product"]] = 0.0 if d == 0 else float(min(max(d, 139), 250))
            S.current["fuel_pct"], S.proposed["fuel_pct"] = float(fuel_c), float(fuel_p)
            S.ver += 1
            S.flash = "Edits applied (not saved). Rerate to see them in the P&L."
            st.rerun()
        if b2.button("Undo edits", width="stretch"):
            S.ver += 1
            st.rerun()
        if b3.button("Reset to saved", width="stretch"):
            for k in ("reductions", "dim_divisor", "fuel_pct"):
                S.current[k], S.proposed[k] = copy.deepcopy(S.saved_current[k]), copy.deepcopy(S.saved_proposed[k])
            S.ver += 1
            st.rerun()
        if b4.button("Copy current → proposed", width="stretch"):
            for k in ("reductions", "dim_divisor", "fuel_pct"):
                S.proposed[k] = copy.deepcopy(S.current[k])
            S.ver += 1
            st.rerun()

    # ---------------- P&L ----------------
    else:
        st.header(f"P&L · {name}")
        sel, lb, zn, scope = filters("pnl")
        if stale:
            st.warning("Inputs changed since the last rerate. Click **🔄 Rerate** in the side panel.")
        cols = {"Current": S.calc["current"]}
        if S.calc["proposed"] is not None:
            cols["Proposed"] = S.calc["proposed"]
        if S.calc["draft"]:
            cols["Agent draft"] = S.calc["draft"]
        res = {k: E.pnl(S.account, c, sel, lb, zn) for k, c in cols.items()}       # one SQL query per column
        if res["Current"] is None:
            st.warning(f"No packages in {scope}. Widen the filters.")
            st.stop()
        st.caption(f"Showing: **{scope}** · every number is calculated in SQL"
                   + ("" if "Proposed" in cols else " · **Proposed is blank until you click 🔄 Rerate** (or ask the agent)"))
        dbase = "Proposed" if (S.draft_base == "proposed" and "Proposed" in cols) else "Current"

        def fmt(label, v):
            if label.startswith("Packages"): return f"{v:,.0f}"
            if label.startswith("ADV"): return f"{v:,.1f}"
            return pct(v) if label.endswith("%") else money(v)

        REV = ["gross", "incentive", "net", "esc", "fsc", "total_rev"]
        nm = dict(E.LINES)

        def lines(keys, suffix):
            return ["Effective incentive %" if k == "incentive" else f"{nm[k]}{suffix}" for k in keys]

        cost_keys = [k for k, _ in E.LINES if k not in REV]
        sections = {"VOLUME": ["Packages", "ADV (pkgs/day)", "Packages at minimum"],
                    "REVENUE / PKG": lines(REV, " /pkg"), "COST / PKG": lines(cost_keys, " /pkg"),
                    "MARGINS": ["Contribution margin %", "Operating margin %"],
                    "TOTAL REVENUE ($ for the year)": lines(REV, " (total $)"),
                    "TOTAL COST ($ for the year)": lines(cost_keys, " (total $)"),
                    "TOTAL PROFIT ($ for the year)": ["Contribution margin (total $)", "Operating profit (total $)"]}
        out = []
        for sec, labs in sections.items():
            out.append({"Line": sec})
            for lab in labs:
                row = {"Line": lab, **{k: fmt(lab, res[k][lab]) for k in cols}}
                if "Proposed" not in cols:
                    row["Proposed"] = ""
                if "Proposed" in cols:
                    d = res["Proposed"][lab] - res["Current"][lab]
                    row["Δ proposed vs current"] = "" if abs(d) < 1e-9 else fmt(lab, d).replace("$-", "-$")
                if "Agent draft" in cols:
                    d2 = res["Agent draft"][lab] - res[dbase][lab]
                    row[f"Δ draft vs {dbase.lower()}"] = "" if abs(d2) < 1e-9 else fmt(lab, d2).replace("$-", "-$")
                out.append(row)
        table = pd.DataFrame(out).fillna("")
        order = ["Line", "Current", "Proposed"] + [c for c in table.columns if c not in ("Line", "Current", "Proposed")]
        table = table[order]
        bold = {"Total revenue /pkg", "Total cost /pkg", "Operating margin %", "Total revenue (total $)",
                "Total cost (total $)", "Operating profit (total $)"}

        def style(row):
            if row["Line"] in sections:
                return ["background-color:#1f3b57;color:white;font-weight:700"] * len(row)
            if row["Line"] in bold:
                return ["font-weight:700;background-color:#eef3f8"] * len(row)
            return [""] * len(row)

        st.dataframe(table.style.apply(style, axis=1), hide_index=True, width="stretch",
                     height=35 * (len(table) + 1) + 3)
