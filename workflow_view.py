"""Workflow screen: draws ONE agent run as it happens.
Input = the trace that harness.run_turn records (tools.trace): a list of steps such as
  {"kind": "llm", "n": 1, "model": ..., "tool_calls": [...]}, {"kind": "tool", "tool": "get_stats", "sql": {...}}, ...
Two views of the same trace: a diagram (which parts of the system worked, how often) and a step-by-step timeline
(what each part received and sent on). Nothing here calls the model or the database."""
import json
import streamlit as st

# diagram boxes: id -> (title, file / service, kind)   kind "code" = our code, "outside" = outside service
BOXES = {
    "prompt": ("User prompt", "Streamlit app (app.py)", "plain"),
    "guards": ("Code checks", "harness.py, before the model", "code"),
    "llm": ("Groq LLM", "decides the next step", "outside"),
    "tools": ("Tools", "tools.py checks and runs", "code"),
    "sql": ("Fixed SQL", "engine.py → functions.sql", "code"),
    "db": ("Neon Postgres", "rates, shipments, contracts", "outside"),
    "check": ("Answer check", "harness.py, user's limits", "code"),
    "answer": ("Answer", "chat + screens", "plain"),
}
FILL = {"code": ("#EEEDFE", "#534AB7", "#3C3489"), "outside": ("#E1F5EE", "#0F6E56", "#085041"),
        "plain": ("#F1EFE8", "#5F5E5A", "#444441")}
IDLE = ("#FFFFFF", "#B4B2A9", "#888780")
ACTIVE = ("#FAEEDA", "#BA7517", "#633806")


def call(tool, args):
    """get_stats(group_by='product') style, short."""
    inner = ", ".join(f"{k}={v!r}" for k, v in (args or {}).items())
    return f"{tool}({inner[:90] + '…' if len(inner) > 90 else inner})"


def working_on(trace):
    """Which box is busy right now, judged from the last finished step."""
    if not trace:
        return "prompt"
    e = trace[-1]
    k = e["kind"]
    if k == "answer" or k == "error":
        return None
    if k in ("prompt", "guard") or (k == "tool" and e.get("by") == "code"):
        return "guards"
    if k == "context" or (k == "tool") or (k == "check" and not e.get("ok")):
        return "llm"
    if k == "llm":
        return "tools" if e["tool_calls"] else "check"
    if k == "limit":
        return "check"
    if k == "check":
        return "answer"
    return None


def counts(trace):
    """How often each box worked, and what it did (for the labels)."""
    llm = [e for e in trace if e["kind"] == "llm"]
    tools = [e for e in trace if e["kind"] == "tool"]
    sql = {}
    for t in tools:
        for q, n in (t.get("sql") or {}).items():
            sql[q] = sql.get(q, 0) + n
    names = {}
    for t in tools:
        names[t["tool"]] = names.get(t["tool"], 0) + 1
    return {
        "prompt": 1 if trace else 0,
        "guards": sum(e["kind"] in ("guard", "context") for e in trace),
        "llm": len(llm), "tools": len(tools),
        "sql": sum(sql.values()), "db": sum(sql.values()),
        "check": sum(e["kind"] in ("check", "limit") for e in trace),
        "answer": sum(e["kind"] == "answer" for e in trace),
    }, llm, names, sql


def dot(trace, running):
    """The diagram as Graphviz DOT text (Streamlit draws it in the browser)."""
    n, llm, names, sql = counts(trace)
    busy = working_on(trace) if running else None
    model = (llm[-1]["model"].split("/")[-1] if llm else "")
    detail = {
        "llm": f"{model} · {n['llm']} call{'s' * (n['llm'] != 1)}" if n["llm"] else "",
        "tools": " · ".join(f"{k} ×{v}" for k, v in names.items())[:60],
        "sql": sql_text(sql)[:70],
        "db": f"{n['db']} queries" if n["db"] else "",
    }
    lines = ['digraph G {', 'rankdir=TB; bgcolor="transparent"; nodesep=0.5; ranksep=0.35;',
             'node [shape=box style="rounded,filled" fontname="Helvetica" fontsize=11 margin="0.18,0.08" width=2.4];',
             'edge [fontname="Helvetica" fontsize=9 color="#888780" fontcolor="#5F5E5A" arrowsize=0.6];']
    for key, (title, sub, kind) in BOXES.items():
        fill, line, text = ACTIVE if key == busy else (FILL[kind] if n[key] else IDLE)
        extra = detail.get(key) or sub
        if key == busy:
            extra = "working…  " + extra
        shape = 'shape=cylinder ' if key == "db" else ""
        pen = 2 if key == busy else 1
        lines.append(f'{key} [{shape}label=<<b>{title}</b><br/><font point-size="9">{esc(extra)}</font>> '
                     f'fillcolor="{fill}" color="{line}" fontcolor="{text}" penwidth={pen}];')
    tc = [c for e in llm for c in e["tool_calls"]]
    edges = [("prompt", "guards", ""), ("guards", "llm", "rules + request + tool menu"),
             ("llm", "tools", (f"asks {tc[-1]['tool']}" if tc else "asks a tool") + "\\n⇅ result (JSON) back"),
             ("tools", "sql", "query ⇅ rows"), ("sql", "db", "query ⇅ rows"),
             ("llm", "check", "writes the answer"), ("check", "answer", "")]
    used = {("prompt", "guards"): min(n["prompt"], 1), ("guards", "llm"): min(n["llm"], 1), ("llm", "tools"): len(tc),
            ("tools", "sql"): n["sql"], ("sql", "db"): n["db"],
            ("llm", "check"): n["check"], ("check", "answer"): n["answer"]}
    for a, b, label in edges:
        on = used[(a, b)] > 0
        style = f'color="#534AB7" penwidth=1.6' if on else 'color="#D3D1C7" style=dashed'
        times = f" (×{used[(a, b)]})" if on and used[(a, b)] > 1 else ""
        extra = ' dir=both' if (a, b) in (("llm", "tools"), ("tools", "sql"), ("sql", "db")) and on else ""
        text = label.replace("\\n", f"{times}\\n", 1) if "\\n" in label else label + times
        lines.append(f'{a} -> {b} [label="{esc(text)}" {style}{extra}];')
    lines.append('{rank=same; tools; check;}')
    lines.append("}")
    return "\n".join(lines)


def sql_text(sql):
    """{'pnl()': 1, 'table reads': 6} -> 'pnl() ×1 · 6 table reads'."""
    return " · ".join([f"{k} ×{v}" for k, v in sql.items() if k.endswith("()")] +
                      [f"{v} table reads" for k, v in sql.items() if not k.endswith("()")])


def esc(text):
    return (str(text).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "'"))


def timeline(trace):
    """Step-by-step: what each part received and sent downstream."""
    if not trace:
        st.caption("No run yet. Type a prompt on the left and click **Run**.")
        return
    for i, e in enumerate(trace, 1):
        k = e["kind"]
        if k == "prompt":
            st.markdown(f"**{i}. 🧑 Prompt** — “{e['text']}”")
        elif k == "guard":
            st.markdown(f"**{i}. 🛡️ Code check** (harness.py) — {e['text']}")
        elif k == "context":
            st.markdown(f"**{i}. 📦 Sent to the LLM** — {e['text']}, plus a menu of **{e['tools']} tools** "
                        "(name, purpose, inputs as JSON schema)")
        elif k == "llm":
            head = f"**{i}. 🧠 LLM call {e['n']}** · {e['model'].split('/')[-1]} · {e['tokens']:,} tokens"
            if e["tool_calls"]:
                st.markdown(head + " — asks for:")
                for c in e["tool_calls"]:
                    st.code(call(c["tool"], c["args"]), language="text")
            else:
                st.markdown(head + " — writes the answer")
        elif k == "tool":
            who = "the code (before the model)" if e.get("by") == "code" else "tools.py"
            sql = sql_text(e.get("sql") or {}) or "none (answered from memory, no database call)"
            err = isinstance(e.get("result"), dict) and "error" in e["result"]
            st.markdown(f"**{i}. 🔧 Tool run** by {who}: `{e['tool']}` {'— ❌ refused' if err else ''}  \n"
                        f"SQL run: {sql}" + (f" · budget left {e['budget_left']}/20" if "budget_left" in e else ""))
            with st.expander("Output sent back to the LLM"):
                st.code(json.dumps(e.get("result"), indent=1, default=str)[:4000], language="json")
        elif k == "limit":
            st.markdown(f"**{i}. ⛔ Limit** — {e['text']}")
        elif k == "check":
            st.markdown(f"**{i}. {'✅' if e['ok'] else '↩️'} Answer check** — {e['text']}")
        elif k == "error":
            st.markdown(f"**{i}. ⚠️ Stopped** — {e['text']}")
        elif k == "answer":
            st.markdown(f"**{i}. 💬 Answer** · {e['llm_calls']} LLM calls · {e['tool_calls']} tool calls · "
                        f"{e['tokens']:,} tokens")
            with st.container(border=True):
                st.markdown(e["text"])


def page(S, submit, process_pending, examples):
    """The Workflow screen: a prompt box, the diagram and the step list, updated live while the agent works."""
    st.header("Workflow · watch one prompt travel through the agent")
    st.caption("Type a prompt and click Run. The diagram lights up each part as it works (amber = working now); "
               "the list on the right shows what each part received and sent on. It is the same agent as the chat: "
               "changes go into Proposed, nothing is saved.")
    left, right = st.columns([1.05, 1])
    with left:
        with st.form("ask_workflow", clear_on_submit=True):
            msg = st.text_area("Your prompt", height=80, placeholder="e.g. Why is Bolt at break-even?")
            sent = st.form_submit_button("Run", type="primary", disabled=bool(S.get("pending")))
        cols = st.columns(len(examples))
        for c, (label, text) in zip(cols, examples.items()):
            if c.button(label, key=f"wf_{label}", width="stretch", help=text, disabled=bool(S.get("pending"))):
                submit(text)
        spin = st.empty()
        diagram = st.empty()
    with right:
        st.subheader("Step by step")
        steps = st.container(height=620).empty()
    if sent and msg.strip():
        submit(msg)

    def draw(trace, running):
        diagram.graphviz_chart(dot(trace, running), width="stretch")
        with steps.container():
            timeline(trace)

    trace = S.get("last_trace") or []
    if S.get("pending"):
        draw([{"kind": "prompt", "text": S.pending}], True)
        process_pending(spin, on_event=lambda tr: draw(tr, True))
    else:
        draw(trace, False)
