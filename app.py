"""Pricing agent (SQL edition).  Run:  streamlit run app.py
Two contracts per account: CURRENT (live) and PROPOSED (what-if; 0 = default). Every number comes from SQL (engine.py).
The agent chat is on every screen. The agent changes PROPOSED directly (unsaved); the user saves or discards."""
import copy, os
import numpy as np
import pandas as pd
import streamlit as st
from dotenv import load_dotenv
import engine as E
import harness as H
import workflow_view as W
from tools import Tools

load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))
st.set_page_config(page_title="Pricing Agent", layout="wide")

# ---------------- state ----------------
S = st.session_state
for k, v in {"account": None, "meta": None, "pmeta": None, "saved_current": None, "current": None,
             "saved_proposed": None, "proposed": None, "change_note": None,
             "rated": False, "chat": [], "ver": 0, "scenarios": [], "view": "Proposed", "session_log": []}.items():
    S.setdefault(k, v)


def recalc():
    """Freeze what the P&L shows (it only changes when this runs = 'Rerate')."""
    S.calc = {"current": copy.deepcopy(S.current),
              "proposed": copy.deepcopy(S.proposed) if S.rated else None}


def note_event(text):
    """A user action for the session log (the agent's long memory of this session)."""
    S.session_log.append(f"#{len(S.session_log) + 1} [{S.account}] user {text}")


def open_account(account_id, keep_rated=False, keep_scenarios=False):
    cur, meta = E.load_contract(account_id)
    prop = E.blank_contract(cur)                         # Proposed is a scratch pad: it always opens empty
    S.account, S.meta, S.pmeta = account_id, meta, None
    S.saved_current, S.current = cur, copy.deepcopy(cur)
    S.saved_proposed, S.proposed = prop, copy.deepcopy(prop)
    S.rated, S.change_note = (S.rated if keep_rated else False), None
    if not keep_scenarios:
        S.scenarios, S.view_reset = [], True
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


def status_strip():
    """Top of every screen: are there unsaved changes? The ONE place to save or discard them."""
    if not (cur_unsaved or prop_unsaved):
        st.caption(f"Current v{S.meta['version']} · Proposed: empty · nothing to save")
        return
    nxt = S.meta["version"] + 1
    who = "The agent changed" if (S.change_note or "").startswith("agent") else "You changed"
    if prop_unsaved:
        st.warning(f"**{who} Proposed — not saved yet.** Yellow cells = different from Current. "
                   f"**Save** makes Proposed the new Current (v{nxt}); **Discard** empties it."
                   + (" Your direct edits to Current will be replaced." if cur_unsaved else ""))
    else:
        st.warning(f"**You changed Current — not saved yet.** Save it as Current v{nxt}, or discard.")
    a, b, _ = st.columns([1.3, 1, 2])
    if a.button(f"💾 Save as Current v{nxt}", type="primary", width="stretch"):
        note = S.change_note or "edited in app"
        E.save_contract(S.account, S.proposed if prop_unsaved else S.current, note, "app", "current")
        note_event(f"saved {'Proposed' if prop_unsaved else 'Current edits'} as Current v{nxt} (note: {note[:60]})")
        accounts.clear()
        open_account(S.account)                       # reload: Current = the new version, Proposed empty again
        S.flash = f"Saved as Current v{nxt}. Proposed is empty again."
        st.rerun()
    if b.button("↩ Discard changes", width="stretch"):
        note_event("discarded the unsaved changes (Proposed is empty again)")
        open_account(S.account, keep_rated=True, keep_scenarios=True)
        st.rerun()


def view_contract():
    """What the second column shows on every screen: Proposed, or the scenario picked in the 'Viewing' dropdown."""
    for sc in S.scenarios:
        if S.view == sc["name"]:
            return f"Scenario {sc['name']}", sc["contract"], True
    return "Proposed", S.proposed, False


def scenario_bar():
    """Shown on every screen when the agent compared options: pick which one to look at, use one, or clear them."""
    if not S.scenarios:
        return
    names = ["Proposed"] + [sc["name"] for sc in S.scenarios]
    if S.pop("view_reset", False) or S.get("view") not in names:
        S.view = "Proposed"
    a, b, c = st.columns([2.2, 1.1, 1])
    a.selectbox(f"👁 Viewing · {len(S.scenarios)} scenarios", names, key="view",
                help="Pick Proposed or a scenario the agent compared. Every screen shows your pick against Current.")
    is_sc = S.view != "Proposed"
    if b.button("✅ Use as Proposed", disabled=not is_sc, width="stretch",
                help="Copy this scenario into Proposed (not saved until you click Save)"):
        sc = next(x for x in S.scenarios if x["name"] == S.view)
        S.proposed, S.rated, S.change_note = copy.deepcopy(sc["contract"]), True, f"scenario: {sc['name']}"
        S.view_reset, S.ver = True, S.ver + 1
        recalc()
        S.flash = f"Scenario {sc['name']} is now Proposed (not saved yet)."
        note_event(f"picked scenario '{sc['name']}' as Proposed (not saved)")
        st.rerun()
    if c.button("🗑 Clear scenarios", width="stretch"):
        note_event("cleared the scenarios")
        S.scenarios, S.view_reset = [], True
        st.rerun()


def highlight_changes(new: pd.DataFrame, old: pd.DataFrame):
    same_shape = new.shape == old.shape and list(new.columns) == list(old.columns)
    def color(_):
        if not same_shape:
            return pd.DataFrame("background-color:#fff3b0", index=new.index, columns=new.columns)
        changed = new.ne(old.values).to_numpy()                  # plain arrays: pandas' replace() on booleans can crash
        return pd.DataFrame(np.where(changed, "background-color:#fff3b0;font-weight:700", ""),
                            index=new.index, columns=new.columns)
    return new.style.apply(color, axis=None)


# ---------------- agent ----------------
def run_agent(msg, on_event=None):
    """One agent turn. The agent works on the proposal (or on a copy of current if the proposal is blank).
    Every step is kept in S.last_trace (the Workflow screen draws it); on_event gets it live while the agent works."""
    key = os.environ.get("GROQ_API_KEY")
    if not key:
        return "GROQ_API_KEY not found (.env or Streamlit secrets).", [], None
    if S.account:
        seeded = E.is_blank(S.proposed)                       # blank proposal -> the agent starts from a copy of Current
        base = copy.deepcopy(S.current if seeded else S.proposed)
        tools = Tools(S.account, S.current, base, S.meta, seeded=seeded)
        tools.pmeta, tools.proposed = None, copy.deepcopy(S.saved_proposed)
        tools.unsaved_base = not seeded                      # Proposed already holds unsaved changes
    else:
        tools = Tools(None, None)
    try:
        hist = [{"role": m["role"], "content": m["content"]} for m in S.chat[:-1]]
        lines = []
        def keep(trace):                                     # also kept if the turn fails halfway
            S.last_trace = list(trace)
            if on_event:
                on_event(S.last_trace)
        answer, steps = H.run_turn(msg, hist, tools, H.Brain(key), log=lambda x: (print(x), lines.append(x)),
                                   session_log=S.session_log, on_event=keep)
        H.save_log(lines + ["", "ANSWER:", answer])
    except (H.DailyLimit, H.RequestTooLarge) as e:              # a failed turn changes nothing
        S.last_trace = S.get("last_trace", []) + [{"kind": "error", "text": str(e)}]
        return f"⏳ {e}", [], None
    except Exception as e:                                       # a readable message, never raw error text
        print(f"[agent error] {e}")
        short = str(e).split(" - {")[0][:80]
        S.last_trace = S.get("last_trace", []) + [{"kind": "error", "text": f"The model failed: {short}. Nothing was changed."}]
        return ("⚠️ The AI model couldn't finish this request. Nothing was changed. Please try again, or rephrase it "
                f"as a simpler question. _(Details: {short})_"), [], None
    return answer, steps, tools


def chat_panel(where):
    st.subheader("Pricing agent")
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
    if sent and msg.strip():
        submit(msg)
    if S.get("pending"):
        process_pending(box.chat_message("assistant"))


def submit(msg):
    """Step 1: show the message right away; the agent runs on the next run of the script."""
    S.chat.append({"role": "user", "content": msg})
    S.pending = msg
    st.rerun()


def process_pending(where, on_event=None):
    """Step 2: run the agent on the waiting message and apply what it did (same for the chat and the Workflow screen)."""
    msg = S.pending
    with where:
        with st.spinner("Working on it…"):
            answer, steps, tools = run_agent(msg, on_event)
    S.pending = None
    if tools is not None:                                # one factual line per turn, from what the tools did
        try:
            S.session_log.append(H.session_entry(msg, steps, tools, len(S.session_log) + 1))
        except Exception:
            pass
    if tools is not None:
        if tools.loaded:                               # the agent opened an account: switch the app to it
            cur, prop = copy.deepcopy(tools.current), copy.deepcopy(tools.proposed)
            S.account, S.meta, S.pmeta = tools.account, tools.meta, None
            S.saved_current, S.current = cur, copy.deepcopy(cur)
            S.saved_proposed, S.proposed = prop, copy.deepcopy(prop)
            S.rated, S.change_note, S.ver = False, None, S.ver + 1
            S.scenarios, S.view_reset = [], True
        if tools.scenarios:                               # options the agent compared: keep them, newest win
            new = {sc["name"] for sc in tools.scenarios}
            S.scenarios = [sc for sc in S.scenarios if sc["name"] not in new] + tools.scenarios
            S.view_reset = True
        if S.account and tools.draft is not None:          # the agent's changes go straight into Proposed
            start = S.current if E.is_blank(S.proposed) else S.proposed
            if tools.draft != start:
                S.proposed, S.rated, S.ver = copy.deepcopy(tools.draft), True, S.ver + 1
                S.change_note = f"agent: {msg[:150]}"
        recalc()
    S.chat.append({"role": "assistant", "content": answer or "(no answer)", "steps": steps})
    st.rerun()


# ---------------- sidebar ----------------
st.sidebar.title("Pricing Agent")
acc = accounts()
labels = {a["account_id"]: f"{a['account_id']} · {a['name']}" for a in acc}
st.sidebar.markdown(f"**Account:** {labels[S.account]}" if S.account in labels
                    else "**Account:** none · ask the agent to load one")

PAGES = ["Shipments", "Discounts", "Surcharges", "P&L", "Workflow"]
if "page" not in S:                                      # first load: take the page from the URL (so refresh keeps it)
    start = st.query_params.get("page", "Shipments")
    S.page = start if start in PAGES else "Shipments"
page = st.sidebar.radio("Screen", PAGES, key="page")      # stable widget identity: every click switches immediately
st.query_params["page"] = page

if loaded:
    st.sidebar.caption(f"Current: **v{S.meta['version']}** · {S.meta['saved_at']:%Y-%m-%d %H:%M}  \n"
                       "Proposed: a scratch pad (not stored until you save it as Current)")
    st.sidebar.divider()
    empty = E.is_blank(S.proposed)                    # an empty Proposed = list price: not an option anyone proposed
    if st.sidebar.button("🔄 Rerate (calculate P&L)", type="primary" if (stale or not S.rated) and not empty else "secondary",
                         width="stretch", disabled=empty,
                         help="Nothing to rerate: Proposed is empty. Edit Proposed, ask the agent, or use a scenario."
                         if empty else "Recalculate the Proposed column of the P&L after your own edits."):
        S.rated = True
        recalc()
        st.rerun()
    if stale:
        st.sidebar.warning("Inputs changed. Click Rerate.")
    st.sidebar.divider()
    with st.sidebar.expander("Saved versions of Current"):
        for h in E.history(S.account):
            if h["kind"] == "current":
                st.write(f"v{h['version']} · {h['created_at']:%Y-%m-%d %H:%M} · {h['created_by']} · {h['note']}")
if S.session_log:
    with st.sidebar.expander(f"🧠 Session memory ({len(S.session_log)})"):
        st.caption("What the agent remembers from this session (built from its actions, not written by the model). "
                   "A browser refresh clears it.")
        for line in S.session_log[-30:]:
            st.caption(line)
st.sidebar.caption("FedEx Ground single-piece, 2026 public list rates and surcharges. "
                   "Accounts, shipments, contracts and costs are made up. Independent demo.")

# ---------------- Workflow: one prompt, drawn step by step (no account needed) ----------------
if page == "Workflow":
    W.page(S, submit, process_pending, {
        "Margins": "Pull the data for Bolt Industrial and show me total revenue, operating margin and the operating margin by product.",
        "Why break-even?": "Why is Bolt at break-even? Which product, weight breaks and zones lose money, and what drives it?",
        "Compare options": "Starting from the current contract, compare three options for Bolt OB/3P: lower all discounts by 2 points, "
                           "lower discounts by 5 points only on 21–150 lb, or reach +3% total revenue using OB/3P discounts. "
                           "Which gives the most revenue with the smallest price increase for the customer?"})
    st.stop()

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
                "or **“Which accounts do we have?”**")
        st.dataframe(pd.DataFrame(acc)[["account_id", "name", "segment", "packages", "version"]]
                     .rename(columns={"version": "current version"}), hide_index=True, width="stretch")
        st.stop()
    name = labels[S.account]
    status_strip()
    scenario_bar()
    vlabel, vcontract, viewing_scenario = view_contract()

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
        st.caption("Values are discount % for each weight break (rows) and zone (columns).")
        # a switch, not tabs: tabs jump back to the first one whenever their names change (e.g. picking a scenario)
        if S.get("last_view") != S.view:                 # a new pick in Viewing: show it right away
            S.disc_side, S.last_view = "compare", S.view
        S.setdefault("disc_side", "compare")
        side = st.segmented_control("Show", ["current", "compare"], key="disc_side", required=True,
                                    format_func=lambda o: "Current" if o == "current" else vlabel,
                                    label_visibility="collapsed")
        cfg = {"from_lb": st.column_config.NumberColumn("From lb", min_value=1, max_value=150, step=1),
               "to_lb": st.column_config.NumberColumn("To lb", min_value=1, max_value=150, step=1),
               **{f"z{z}": st.column_config.NumberColumn(f"Zone {z}", min_value=0, max_value=90, format="%.2f")
                  for z in E.ZONES},
               "locked": st.column_config.CheckboxColumn("🔒 Locked", default=False)}

        def grid_editor(kind):
            contract, saved = (S.current, S.saved_current) if kind == "current" else (S.proposed, S.saved_proposed)
            grid = pd.DataFrame(contract["discounts"][prod])
            if "locked" not in grid:
                grid["locked"] = False
            grid["locked"] = grid["locked"].fillna(False).astype(bool)
            grid = grid[["from_lb", "to_lb"] + [f"z{z}" for z in E.ZONES] + ["locked"]]   # lock column always last
            edited = st.data_editor(grid, column_config=cfg, num_rows="dynamic", hide_index=True, width="stretch",
                                    key=f"disc_{kind}_{prod}_{S.ver}")
            minc = st.number_input("Minimum net charge per package ($)" + (" (0 = no minimum)" if kind == "proposed" else ""),
                                   value=float(contract["min_charge"].get(prod, 0)), step=0.25, key=f"min_{kind}_{prod}_{S.ver}")
            edited["locked"] = edited["locked"].fillna(False).astype(bool)
            rows = edited.dropna().sort_values("from_lb").to_dict("records")
            for p in E.check_breaks(rows):
                st.warning(p)
            b1, b4, _ = st.columns([1, 1.4, 2])
            if b1.button("Apply edits", type="primary", key=f"apply_{kind}", width="stretch"):
                contract["discounts"][prod] = [{k: (int(v) if k in ("from_lb", "to_lb") else bool(v) if k == "locked"
                                                    else float(v)) for k, v in r.items()} for r in rows]
                contract["min_charge"][prod] = float(minc)
                S.ver += 1
                S.change_note = "edited in app"
                note_event(f"edited {kind.title()} {prod} discounts by hand (not saved)")
                S.flash = f"{kind.title()} {prod} edits applied (not saved). Rerate to see them in the P&L."
                st.rerun()
            if kind == "proposed" and b4.button("Copy current → proposed", key="copy_disc", width="stretch"):
                S.proposed["discounts"][prod] = copy.deepcopy(S.current["discounts"][prod])
                S.proposed["min_charge"][prod] = S.current["min_charge"].get(prod, 0)
                S.ver += 1
                st.rerun()

        if side == "current":
            st.caption("The live contract. Click **Apply edits**, then **💾 Save** at the top.")
            grid_editor("current")
        else:
            if viewing_scenario:
                st.caption(f"**{vlabel}** (read-only). **Yellow = different from Current.** "
                           "To edit it, click **✅ Use as Proposed** above.")
                zc = [f"z{z}" for z in E.ZONES]
                new = pd.DataFrame(vcontract["discounts"][prod]).set_index(["from_lb", "to_lb"])[zc]
                old = pd.DataFrame(S.current["discounts"][prod]).set_index(["from_lb", "to_lb"])[zc]
                new.columns = old.columns = [f"Zone {z}" for z in E.ZONES]
                new.index.names = old.index.names = ["From lb", "To lb"]
                st.dataframe(highlight_changes(new, old).format("{:.2f}"), width="stretch")
            elif E.is_blank(S.proposed):
                st.caption("What-if contract, empty for now. **0 = default** (0% discount = list price; minimum 0 = none). "
                           "Fill it by hand, with *Copy current → proposed*, or ask the agent.")
                grid_editor("proposed")
            else:
                st.caption("**Yellow = different from Current.**")
                zc = [f"z{z}" for z in E.ZONES]
                new = pd.DataFrame(S.proposed["discounts"][prod]).set_index(["from_lb", "to_lb"])[zc]
                old = pd.DataFrame(S.current["discounts"][prod]).set_index(["from_lb", "to_lb"])[zc]
                new.columns = old.columns = [f"Zone {z}" for z in E.ZONES]
                new.index.names = old.index.names = ["From lb", "To lb"]
                st.dataframe(highlight_changes(new, old).format("{:.2f}"), width="stretch")
                mp, mc = S.proposed["min_charge"].get(prod, 0), S.current["min_charge"].get(prod, 0)
                st.write(f"Minimum net charge: **${mp:.2f}**" + ("" if abs(mp - mc) < 1e-9 else f" (Current ${mc:.2f})"))
                with st.expander("✏️ Edit Proposed"):
                    grid_editor("proposed")

    # ---------------- Surcharges ----------------
    elif page == "Surcharges":
        st.header(f"Surcharges · {name}")
        st.caption("2026 list amounts by zone band. Current = live contract; Proposed = what-if (**0 = default**: "
                   "0% reduction, dim divisor 139, fuel 25%).")
        if not E.is_blank(vcontract):
            eff = lambda v, d: v if v else d                     # 0 in Proposed = the default
            diffs = [f"{n}: {S.current['reductions'].get(n, 0):g}% → {vcontract['reductions'].get(n, 0):g}%"
                     for n in S.current["reductions"] if abs(S.current["reductions"].get(n, 0) - vcontract["reductions"].get(n, 0)) > 1e-9]
            diffs += [f"{p} dim divisor: {S.current['dim_divisor'].get(p, 139):g} → {eff(vcontract['dim_divisor'].get(p, 0), 139):g}"
                      for p in E.PRODUCTS if abs(S.current["dim_divisor"].get(p, 139) - eff(vcontract["dim_divisor"].get(p, 0), 139)) > 1e-9]
            st.info(f"**{vlabel} differs from Current:** " + (" · ".join(diffs) if diffs else "no surcharge or dim divisor changes"))
        if viewing_scenario:
            st.caption("The table below is Current and Proposed (editable). Pick **Proposed** in *Viewing* to edit.")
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
        b1, b4, _ = st.columns([1, 1.4, 2])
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
            S.change_note = "edited in app"
            note_event("edited surcharge reductions / dim divisor / fuel by hand (not saved)")
            S.flash = "Edits applied (not saved). Rerate to see them in the P&L."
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
        second = vlabel                                          # "Proposed" or "Scenario …" (the Viewing dropdown)
        cols = {"Current": S.calc["current"]}
        if viewing_scenario:
            cols[second] = vcontract
        elif S.calc["proposed"] is not None:
            cols[second] = S.calc["proposed"]
        res = {k: E.pnl(S.account, c, sel, lb, zn) for k, c in cols.items()}       # one SQL query per column
        if res["Current"] is None:
            st.warning(f"No packages in {scope}. Widen the filters.")
            st.stop()
        if S.scenarios:                                          # all scenarios at a glance
            base = res["Current"]
            comp = []
            for nm_, c_ in [("Proposed", S.calc["proposed"])] + [(sc["name"], sc["contract"]) for sc in S.scenarios]:
                if c_ is None or E.is_blank(c_):                     # a blank proposal (= list price) is no option
                    continue
                r_ = E.pnl(S.account, c_, sel, lb, zn)
                d_ = r_["Total revenue (total $)"] - base["Total revenue (total $)"]
                comp.append({"Scenario": nm_, "Total revenue": money(r_["Total revenue (total $)"]),
                             "Δ vs Current": money(d_).replace("$-", "-$"),
                             "Δ %": f"{100 * d_ / base['Total revenue (total $)']:+.2f}%",
                             "Operating margin": pct(r_["Operating margin %"]),
                             "Effective incentive": pct(r_["Effective incentive %"]),
                             "Packages at minimum": f"{r_['Packages at minimum']:,.0f}"})
            st.subheader("Scenarios compared")
            st.dataframe(pd.DataFrame(comp).set_index("Scenario").style.apply(
                lambda r: ["background-color:#fff3b0;font-weight:700" if r.name == S.view else "" for _ in r], axis=1),
                width="stretch")
            st.caption("Pick a row in **Viewing** at the top to see it in the full P&L below and on the other screens.")
            st.subheader(f"Full P&L · Current vs {second}")
        st.caption(f"Showing: **{scope}** · Δ = {second} minus Current"
                   + ("" if second in cols else " · **Proposed is blank until you click 🔄 Rerate** (or ask the agent)"))

        def fmt(label, v):
            if label.startswith("Packages"): return f"{v:,.0f}"
            if label.startswith("ADV"): return f"{v:,.1f}"
            return pct(v) if label.endswith("%") else money(v)

        def fmt_delta(label, d):                       # a change in a % line is in points
            if label.endswith("%"):
                return f"{d:+.1f} pts"
            return fmt(label, d).replace("$-", "-$")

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
                if second not in cols:
                    row[second] = ""
                else:
                    d = res[second][lab] - res["Current"][lab]
                    row[f"Δ {second.lower()} vs current" if second == "Proposed" else "Δ vs current"] = \
                        "" if abs(d) < 1e-9 else fmt_delta(lab, d)
                out.append(row)
        table = pd.DataFrame(out).fillna("")
        order = ["Line", "Current", second] + [c for c in table.columns if c not in ("Line", "Current", second)]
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
