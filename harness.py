"""The harness, written with LangGraph. It wraps the LLM and decides what it sees, what it may call, and when it stops.

One chat message = one run of this graph:

    START -> llm --(tool asked)-------> tools -> back to llm      (the loop)
              |---(text answer)-------> check_answer -> END
              |                              '--(breaks user limits, 1st time)-> back to llm
              '---(budget / call limit)-> final_answer -> END

  llm           one LLM call (ChatGroq). Skipped when a limit says "stop": then we go to final_answer.
  tools         runs the tools the LLM asked for: budget, duplicate-call block, stuck-solver stop.
  check_answer  checks the text answer: user limits respected? empty answer?
  final_answer  forced answer in a clean conversation with no tools (never crashes).

Read it in this order: build_graph() (the map) -> the nodes -> run_turn() (how one message starts).
"""
import copy, json, re, time
from datetime import datetime
from typing import Annotated, Optional, TypedDict

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langgraph.graph import END, START, StateGraph, add_messages

import engine as E
import settings as S
from tools import PARAMS


# =============================== helpers ===============================
class DailyLimit(Exception):
    """Groq's per-day quota is used up."""


class RequestTooLarge(Exception):
    """One request is over Groq's per-request size limit even after trimming."""


def nullable(schema):
    """Optional inputs may be sent as null by the model; allow it (Groq rejects the call otherwise)."""
    s = copy.deepcopy(schema)
    req = set(s.get("required", []))
    for name, prop in s.get("properties", {}).items():
        if name not in req and isinstance(prop.get("type"), str):
            prop["type"] = [prop["type"], "null"]
    return s


def build_menu():
    return [{"type": "function", "function": {
        "name": name, "description": f"{rule['about']} (cost: {rule['cost']} point{'s' if rule['cost'] != 1 else ''})",
        "parameters": nullable(PARAMS[name])}} for name, rule in S.TOOL_RULES.items()]


# =============================== keeping requests small ===============================
def approx_tokens(messages, menu=None):
    """Rough token count (4 characters ~ 1 token), including the tool menu."""
    chars = sum(len(str(m.content)) + 40 * len(getattr(m, "tool_calls", None) or []) for m in messages)
    return (chars + (len(json.dumps(menu)) if menu else 0)) // 4


def fit(messages, menu, limit, hard=False):
    """Keep one request under Groq's per-request token limit. Trims, in this order, until it fits:
    1) older tool results (the last 2 stay whole)  2) earlier chat history  3) all tool results except the last
    4) the newest tool result itself. The system rules and the user's current request are never cut."""
    if not hard and approx_tokens(messages, menu) <= limit:
        return messages
    msgs = list(messages)
    req = max(i for i, m in enumerate(msgs) if isinstance(m, HumanMessage))            # the current request
    tool_idx = [i for i, m in enumerate(msgs) if isinstance(m, ToolMessage)]
    for i in tool_idx[:-2]:
        msgs[i] = ToolMessage(str(msgs[i].content)[:400] + " …(older result trimmed)", tool_call_id=msgs[i].tool_call_id)
    if hard or approx_tokens(msgs, menu) > limit:                                      # drop earlier chat history
        msgs = [m for i, m in enumerate(msgs) if not (0 < i < req and (
            (isinstance(m, (HumanMessage, AIMessage)) and not getattr(m, "tool_calls", None))
            or (isinstance(m, SystemMessage) and str(m.content).startswith("Earlier in this chat"))))]
    if hard or approx_tokens(msgs, menu) > limit:
        for i, m in enumerate(msgs):
            if isinstance(m, ToolMessage) and i != max(j for j, x in enumerate(msgs) if isinstance(x, ToolMessage)):
                msgs[i] = ToolMessage(str(m.content)[:200] + " …(trimmed)", tool_call_id=m.tool_call_id)
    over = approx_tokens(msgs, menu) - limit                                           # 4) last resort: the newest result
    if over > 0 and any(isinstance(m, ToolMessage) for m in msgs):
        k = max(j for j, x in enumerate(msgs) if isinstance(x, ToolMessage))
        keep = max(1000, len(str(msgs[k].content)) - 4 * over - 100)
        msgs[k] = ToolMessage(str(msgs[k].content)[:keep] + " …(cut to fit)", tool_call_id=msgs[k].tool_call_id)
    return msgs


# =============================== the LLM ===============================
EXHAUSTED = {}      # model -> time its daily limit was hit (shared by every chat in this app process)


def available_models():
    """The model chain without the models whose daily limit was hit recently."""
    now = time.time()
    return [m for m in S.MODEL_CHAIN if now - EXHAUSTED.get(m, 0) > S.EXHAUSTED_HOURS * 3600]


class Brain:
    """The LLM, via LangChain's ChatGroq. Only this class talks to Groq.
    ask(messages, menu, force_answer) -> (AIMessage, tokens used). Our retry rules wrap the call."""

    def __init__(self, api_key):
        models = available_models()
        self.api_key, self.model, self.log = api_key, (models[0] if models else S.MODEL), print

    def _next_model(self, why):
        """Move to the next model in the chain. False if there is none left."""
        EXHAUSTED[self.model] = time.time()
        rest = available_models()
        if not rest:
            return False
        self.log(f"[harness] {self.model}: {why} -> switching to {rest[0]}")
        self.model = rest[0]
        return True

    def _chat(self):
        from langchain_groq import ChatGroq
        return ChatGroq(model=self.model, api_key=self.api_key, temperature=S.TEMPERATURE, max_retries=1)

    def ask(self, messages, menu, force_answer=False):
        retries_left, switched, waits_left, shrunk = 2, False, 8, False
        messages = fit(messages, menu, S.REQUEST_TOKEN_LIMIT)
        while True:
            try:
                llm = self._chat()
                if menu:                                    # attach the tool menu ("none" = may not call tools)
                    llm = llm.bind_tools(menu, tool_choice="none" if force_answer else "auto")
                msg = llm.invoke(messages)
                return msg, (msg.usage_metadata or {}).get("total_tokens", 0)
            except Exception as e:
                text = str(e).lower()
                if "request too large" in text or "413" in text:                # one request over the size limit
                    if not shrunk:                                              # trim hard once, same model
                        shrunk, messages = True, fit(messages, menu, S.REQUEST_TOKEN_LIMIT, hard=True)
                        self.log("[harness] request too large -> trimmed older results and history, retrying")
                        continue
                    raise RequestTooLarge("This request is too large for Groq's free tier. Start a new, shorter "
                                          "question (one task at a time) and try again.") from None
                if "per day" in text or "tpd" in text or "rpd" in text:         # DAILY limit: next model in the chain
                    if self._next_model("daily limit reached"):
                        continue
                    raise DailyLimit("Groq's daily limit is used up for every model the agent can use. It resets "
                                     "gradually over 24 hours; try again later.") from None
                if ("model" in text and ("not found" in text or "does not exist" in text or "decommissioned" in text)):
                    if self._next_model("model not available"):                 # a model Groq no longer offers
                        continue
                    raise
                if ("rate limit" in text or "429" in text) and waits_left > 0:  # per-minute limit: wait, same model
                    waits_left -= 1
                    m = re.search(r"try again in ([\d.]+)(ms|s)", text)
                    wait = float(m.group(1)) / (1000 if m and m.group(2) == "ms" else 1) if m else 15
                    self.log(f"[harness] Groq rate limit -> waiting {min(wait + 1, 60):.0f}s, same model")
                    time.sleep(min(wait + 1, 60))
                    continue
                if not force_answer and ("tool_use_failed" in text or "tool call validation failed" in text):
                    rescued = rescue_tool_call(str(e))                            # Groq rejected a tool call it could
                    if rescued is not None:                                       # have run (e.g. 'tool.get_stats'):
                        self.log(f"[harness] repaired a rejected tool call -> {rescued.tool_calls[0]['name']}")
                        return rescued, 0                                         # repair it instead of failing
                if force_answer and "tool choice is none" in text and retries_left > 0:   # model ignored "no tools"
                    retries_left -= 1
                    messages = messages + [SystemMessage("No more tools. Write your final answer now, "
                                                         "using only the tool results above.")]
                    menu = None
                    continue
                if "tool call validation failed" in text and retries_left > 0:  # bad tool inputs: retry once
                    retries_left -= 1
                    messages = messages + [SystemMessage("Your last tool call had invalid inputs. Leave out optional "
                                                         f"inputs you don't need; don't send null. Error: {str(e)[:300]}")]
                    continue
                if force_answer and ("tool choice is none" in text or "tool_use_failed" in text):
                    return AIMessage(content=""), 0                               # no text answer: the caller writes one
                if "tool_use_failed" in text and retries_left > 0:                # any other rejected tool call: retry once
                    retries_left -= 1
                    messages = messages + [SystemMessage("Your last tool call was rejected. Use the exact tool names from "
                                                         "the menu (e.g. get_stats, no prefixes) and valid inputs.")]
                    continue
                if "rate limit" in text or "429" in text:                       # still limited: give up, don't downgrade
                    raise
                if not switched and self.model == S.MODEL:                      # one switch to the fallback model
                    switched = True
                    self.model = next((m for m in available_models() if m != S.MODEL), S.FALLBACK_MODEL)
                    continue
                raise


def clean_tool_name(name):
    """Small models sometimes write 'tool.get_stats' or 'functions.get_stats': keep only the tool's real name."""
    name = str(name or "")
    for prefix in ("functions.", "function.", "tools.", "tool."):
        if name.startswith(prefix):
            name = name[len(prefix):]
    return name


def rescue_tool_call(error_text):
    """Groq puts a rejected tool call in 'failed_generation'. If it names a real tool, turn it back into a call."""
    m = re.search(r"'failed_generation': '(.*)'\s*}\s*}\s*$", error_text, re.S) or \
        re.search(r'"failed_generation":\s*"(.*)"\s*}\s*}\s*$', error_text, re.S)
    if not m:
        return None
    try:
        raw = m.group(1).encode().decode("unicode_escape")
        call = json.loads(raw[raw.index("{"): raw.rindex("}") + 1])
    except (ValueError, json.JSONDecodeError):
        return None
    name, args = clean_tool_name(call.get("name")), call.get("arguments") or call.get("parameters") or {}
    if name not in S.TOOL_RULES or not isinstance(args, dict):
        return None
    return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": f"rescued_{int(time.time() * 1000)}"}])


def as_ai_message(msg):
    """Clean up a reply: tool names without prefixes, and tool calls with broken JSON kept with inputs = {}
    (so the tool refuses them and the model sees why, instead of silently dropping them)."""
    good = [{**c, "name": clean_tool_name(c.get("name"))} for c in (msg.tool_calls or [])]
    bad = [{"name": clean_tool_name(c.get("name")), "args": {}, "id": c.get("id")} for c in (msg.invalid_tool_calls or [])]
    if not bad and all(g["name"] == c.get("name") for g, c in zip(good, msg.tool_calls or [])):
        return msg
    return AIMessage(content=msg.content or "", tool_calls=good + bad)


# =============================== helpers used by the nodes ===============================
def enforce_limits(tools, best_ok, turn_start, log):
    """Last line of defence: never end a turn on a draft that breaks the user's limits."""
    if not tools.limits or not tools.violations():
        return ""
    bad = tools.violations()
    tools.draft = copy.deepcopy(best_ok[1]) if best_ok else copy.deepcopy(turn_start)
    p = tools.get_pnl()
    msg = (f"[Harness] The agent's final draft broke your limits ({'; '.join(bad)}). "
           + ("Restored the best draft that meets them" if best_ok else "Restored the draft from before this request")
           + f": total revenue {p['total_revenue_change_pct']:+.2f}%, by product {p['revenue_change_pct_by_product']}.\n\n")
    log("[harness] " + msg.strip())
    return msg


def fallback_answer(tools):
    """Written by the harness if the model gives no answer: plain facts from the tools."""
    p = tools.get_pnl()
    tr, om = p["Total revenue (total $)"], p["Operating margin %"]
    return (f"(The model gave no answer; summary written by the harness.) Draft vs current: total revenue "
            f"${tr['current']:,.0f} -> ${tr['proposed']:,.0f} ({p['total_revenue_change_pct']:+.2f}%), operating margin "
            f"{om['current']:.2f}% -> {om['proposed']:.2f}%. Proposed is not saved yet.")


def short(result):
    """One-line preview of a tool result for the log."""
    if "error" in result:
        return f"ERROR {result['error']}"
    bits = [f"{k}={result[k]}" for k in ("done", "reachable", "discount_change_points", "reduction_change_points",
                                         "best_possible_extra_change_pct", "total_revenue_change_pct",
                                         "revenue_change_pct_by_product") if k in result and result[k] is not None]
    return ", ".join(bits) or json.dumps(result)[:120]


def sql_summary(entries):
    """['pnl()', 'pnl()', 'table accounts'] -> {'pnl()': 2, 'table accounts': 1}: what the database really ran."""
    out = {}
    for e in entries:
        e = "table reads" if e.startswith("table") else e          # plain table reads: one count, not one line each
        out[e] = out.get(e, 0) + 1
    return out


def save_log(lines):
    S.LOG_DIR.mkdir(exist_ok=True)
    path = S.LOG_DIR / f"chat_{datetime.now():%Y%m%d_%H%M%S}.txt"
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


# =============================== the state ===============================
class TurnState(TypedDict):
    """Everything the graph remembers during ONE chat message."""
    messages: Annotated[list, add_messages]   # the conversation sent to the LLM (add_messages = append)
    budget: int                               # points left (each tool costs points, see settings.TOOL_RULES)
    llm_calls: int                            # LLM calls so far (max settings.MAX_LLM_CALLS)
    tokens: int                               # tokens used, for the log
    steps: list                               # tool calls shown under "tool calls" in the app
    force_next: bool                          # True = next stop is the forced final answer
    forced: bool                              # set by the llm node when a limit says "stop"
    fix_asked: bool                           # the agent already got its one chance to fix a limit break
    turn_start: Optional[dict]                # the draft before this message (to restore if needed)
    best_ok: Optional[tuple]                  # best draft that met the user's limits: (revenue change, draft)
    answer: str                               # the final answer
    next: str                                 # where check_answer wants to go


def ctx(config):
    """The non-graph objects for this run: tools (with the draft), brain (LLM), log, the user's message."""
    c = config["configurable"]
    return c["tools"], c["brain"], c["log"], c["user_msg"]


# =============================== the nodes ===============================
def llm_node(state, config):
    """One LLM call. If a limit is hit, don't call: mark 'forced' so the graph goes to final_answer."""
    tools, brain, log, _ = ctx(config)
    n = state["llm_calls"] + 1
    if n == S.MAX_LLM_CALLS or state["budget"] <= 0 or state["force_next"]:
        log("[harness] limit reached -> asking for the final answer, no more tools")
        return {"forced": True, "llm_calls": n}
    msg, used = brain.ask(state["messages"], build_menu())
    return {"messages": [as_ai_message(msg)], "llm_calls": n, "tokens": state["tokens"] + used}


def tools_node(state, config):
    """Run every tool the LLM asked for, with the harness rules around each call."""
    tools, brain, log, _ = ctx(config)
    budget, steps, out = state["budget"], list(state["steps"]), []
    turn_start, best_ok, force_next = state["turn_start"], state["best_ok"], state["force_next"]

    for tc in state["messages"][-1].tool_calls:
        name = tc["name"]
        args = {k: v for k, v in (tc["args"] or {}).items() if k}          # drop junk like {'': {}}
        log(f"[brain] asks {name}({args})")
        # rule 1: the same change on the same draft again -> blocked, no budget used
        same = [s for s in steps if s["tool"] == name and s["args"] == args and s.get("draft_before") == tools.draft]
        if same and name.startswith(("solve", "set", "change", "optimize")):
            result = {"error": "You already made this exact call on this same draft; the result would be identical: "
                               f"{short(same[-1]['result'])}. Try something different or answer."}
            log("[harness] duplicate call blocked (no budget used)")
            steps.append({"tool": name, "args": args, "result": result, "budget_left": budget})
            out.append(ToolMessage(json.dumps(result), tool_call_id=tc["id"]))
            continue
        # rule 1b: opening the account that is already open -> the earlier result again, free (no reload, no SQL)
        if name == "load_account" and getattr(tools, "load_result", None) and tools.account:
            hit = E.find_account(args.get("account", ""))
            if hit and hit["account_id"] == tools.account:
                result = {**tools.load_result, "done": f"{tools.account} is already open (nothing reloaded). "
                                                       + tools.load_result.get("done", "")}
                log("[harness] account already open -> earlier result returned (no budget used)")
                steps.append({"tool": name, "args": args, "result": result, "budget_left": budget, "sql": {}})
                out.append(ToolMessage(json.dumps(result), tool_call_id=tc["id"]))
                continue
        # rule 2: each tool costs points; not enough points -> refused
        draft_before = copy.deepcopy(tools.draft)
        cost, sql = S.TOOL_RULES.get(name, {}).get("cost", 0), {}
        if name in S.TOOL_RULES and cost > budget:
            result = {"error": f"not enough budget ({budget} left, {name} costs {cost}). Answer with what you have."}
        else:
            budget -= cost
            mark = len(E.SQL_LOG)
            result = tools.call(name, args)                     # unknown tools / bad inputs come back as {"error": ...}
            sql = sql_summary(E.SQL_LOG[mark:])                 # what the database really ran for this tool
            if name == "load_account" and "error" not in result:
                tools.load_result = result
        log(f"[tool]  {short(result)} | budget left {budget}")
        steps.append({"tool": name, "args": args, "result": result, "budget_left": budget, "draft_before": draft_before,
                      "sql": sql})
        out.append(ToolMessage(json.dumps(result)[:S.MAX_RESULT_CHARS], tool_call_id=tc["id"]))

    # rule 3: the agent switched account mid-message -> limits and fallbacks refer to the new account
    if getattr(tools, "loaded", None) and tools.loaded != getattr(tools, "_turn_account", None):
        tools._turn_account = tools.loaded
        turn_start, best_ok = copy.deepcopy(tools.current), None
    # rule 4: remember the compliant draft that moved revenue most (used if the agent ends on a bad one)
    if tools.limits and not tools.violations():
        ch = abs(tools.get_pnl()["total_revenue_change_pct"])
        if best_ok is None or ch > best_ok[0]:
            best_ok = (ch, copy.deepcopy(tools.draft))
    # rule 5: the same solver 3 times in a row = stuck -> stop tools, force the answer
    last3 = [s["tool"] for s in steps[-3:]]
    if len(last3) == 3 and len(set(last3)) == 1 and last3[0].startswith(("solve", "optimize")):
        log(f"[harness] {last3[0]} called 3 times in a row -> stopping tools, asking for the answer")
        out.append(SystemMessage("You are repeating the same solver. Stop. Check total_revenue_change_pct "
                                 "in the last result and write the final answer now."))
        force_next = True
    return {"messages": out, "budget": budget, "steps": steps, "turn_start": turn_start,
            "best_ok": best_ok, "force_next": force_next}


def check_answer_node(state, config):
    """The LLM answered in text. Check it before it reaches the user."""
    tools, brain, log, _ = ctx(config)
    msg = state["messages"][-1]
    # the draft breaks the user's limits -> ONE chance for the agent to fix it
    if tools.limits and tools.violations() and not state["fix_asked"]:
        log(f"[harness] draft breaks user limits {tools.violations()} -> agent must fix it")
        return {"next": "llm", "fix_asked": True, "force_next": state["budget"] <= 2,
                "messages": [SystemMessage(f"Your draft breaks the user's limits: {tools.violations()}. Fix it with "
                                           "the tools (or reset_draft), then answer. Do not finish with a violating draft.")]}
    note = enforce_limits(tools, state["best_ok"], state["turn_start"], log)
    answer, tokens = (msg.content or "").strip(), state["tokens"]
    if note:
        answer = note + answer
    if not answer:                                              # empty answer: ask once more, else write one ourselves
        log("[harness] empty answer -> asking again")
        try:
            retry, used = brain.ask(state["messages"] + [SystemMessage("Your answer was empty. Write the final answer now in text.")],
                                    None, force_answer=True)
            tokens += used
            answer = (as_ai_message(retry).content or "").strip() or fallback_answer(tools)
        except Exception as e:                                  # never end a turn on a raw error
            log(f"[harness] retry for an empty answer failed ({str(e)[:80]}) -> harness writes the summary")
            answer = fallback_answer(tools)
    log(f"[brain] final answer ({brain.model}, {tokens} tokens, {len(state['steps'])} tool calls)")
    return {"next": "end", "answer": answer, "tokens": tokens}


def final_answer_node(state, config):
    """Forced answer: a clean conversation with NO tools and NO tool history, so the model can only write text.
    If that fails too, the harness writes the summary itself."""
    tools, brain, log, user_msg = ctx(config)
    note = enforce_limits(tools, state["best_ok"], state["turn_start"], log)
    facts = "\n".join(f"- {s['tool']}({s['args']}) -> {short(s['result'])}" for s in state["steps"]) or "- (no tool calls)"
    clean = [SystemMessage(S.SYSTEM_PROMPT + "\n\nNo tools are available now. Answer from the facts given."),
             HumanMessage(f"Request: {user_msg}\n\nWhat was done:\n{facts}\n\n"
                          f"Current draft vs current contract: {json.dumps(tools.get_pnl())}\n\nWrite the final answer.")]
    tokens, text = state["tokens"], ""
    try:
        msg, used = brain.ask(clean, None, force_answer=True)
        tokens += used
        text = (as_ai_message(msg).content or "").strip()
    except Exception as e:
        log(f"[harness] final answer failed ({str(e)[:80]}) -> harness writes the summary")
    answer = text or fallback_answer(tools)
    log(f"[brain] final answer ({brain.model}, {tokens} tokens, {len(state['steps'])} tool calls)")
    return {"answer": (note + answer) if note else answer, "tokens": tokens}


# =============================== the routes (edges) ===============================
def after_llm(state):
    """Where to go after the llm node."""
    if state["forced"]:
        return "final_answer"
    if state["messages"][-1].tool_calls:
        return "tools"
    return "check_answer"


def after_check(state):
    return "llm" if state["next"] == "llm" else END


# =============================== the graph ===============================
def build_graph():
    g = StateGraph(TurnState)
    g.add_node("llm", llm_node)
    g.add_node("tools", tools_node)
    g.add_node("check_answer", check_answer_node)
    g.add_node("final_answer", final_answer_node)
    g.add_edge(START, "llm")
    g.add_conditional_edges("llm", after_llm, ["tools", "check_answer", "final_answer"])
    g.add_edge("tools", "llm")                                  # the loop
    g.add_conditional_edges("check_answer", after_check, ["llm", END])
    g.add_edge("final_answer", END)
    return g.compile()


GRAPH = build_graph()


# =============================== session log (long memory) ===============================
def _args(a):
    """Tool inputs in a short readable form: product=OB/3P SP, points=-2, zones=7,8"""
    return ", ".join(f"{k}={','.join(map(str, v)) if isinstance(v, list) else v}" for k, v in (a or {}).items()
                     if v not in (None, [], {}, ""))[:120]


def session_entry(user_msg, steps, tools, n):
    """ONE factual line for the session log, built by code from what the tools actually did (no LLM, can't invent)."""
    acts = []
    for s in steps:
        name, r = s["tool"], s["result"]
        if isinstance(r, dict) and r.get("error"):
            if "On top of Current" in r["error"] or "no number" in r["error"]:
                acts.append("asked the user for details, no change")
            continue
        if name == "load_account":
            acts.append(f"opened {getattr(tools, 'account', None) or s['args'].get('account')}")
        elif name == "compare_scenarios":
            acts.append(f"compared scenarios {' / '.join(x['scenario'] for x in r.get('scenarios', []))} "
                        f"(most revenue: {r.get('most_revenue')}; Proposed unchanged)")
        elif name == "reset_draft":
            acts.append("reset Proposed to Current")
        elif name == "set_limits":
            acts.append(f"set limits ({_args(s['args'])})")
        elif name in tools.CHANGE_TOOLS:
            extra = (" -> NOT reachable, no change" if r.get("reachable") is False
                     else f" -> {r['discount_change_points']:+g} pts" if isinstance(r.get("discount_change_points"), (int, float))
                     else f" -> {r['cells_changed']} cells changed" if "cells_changed" in r else "")
            acts.append(f"{name}({_args(s['args'])}){extra}")
    acts = [a for i, a in enumerate(acts) if i == 0 or a != acts[i - 1]]
    status = ""
    if getattr(tools, "account", None) and tools.current is not None:
        if tools.draft is not None and tools.draft != tools.current:
            cur, new = E.revenue(tools.account, tools.current), E.revenue(tools.account, tools.draft)
            status = f" | Proposed now {100 * (new / cur - 1):+.2f}% revenue vs Current"
        else:
            status = " | Proposed: no changes"
    return (f"#{n} [{getattr(tools, 'account', None) or 'no account'}] \"{user_msg[:70]}\" -> "
            + ("; ".join(acts) if acts else "answered a question, no change") + status)


def log_message(session_log):
    """The session log as one note for the model: newest lines kept if it gets long."""
    lines = list(session_log or [])[-30:]
    while lines and sum(len(x) for x in lines) > 2500:
        lines.pop(0)
    return SystemMessage("Session log (facts of what was done earlier in this session, oldest first. This is your "
                         "reliable memory; the chat excerpt below may be cut):\n" + "\n".join(lines)) if lines else None


def mentioned_accounts(text):
    """Accounts named in the message. The list is read from the database every time, so a new account
    works with no code change. Same rule for every account, no word lists:
      - the ID ("BOLT02") or the first two words of the name ("Bolt Industrial"): any case
      - the short name ("Bolt"): only if written with a capital letter, like a name, and only if no
        other account starts with the same word. So "show the delta vs current" doesn't open Delta Furniture."""
    accounts = E.list_accounts()
    first = [a["name"].split()[0] for a in accounts if a["name"].split()]
    found = []
    for a in accounts:
        words = a["name"].split()
        full_keys = [a["account_id"]] + ([" ".join(words[:2])] if len(words) >= 2 else [])
        named = any(re.search(rf"\b{re.escape(k)}\b", text, re.I) for k in full_keys if len(k) > 3)
        short = words[0] if words and len(words[0]) > 3 and first.count(words[0]) == 1 else None
        if named or (short and re.search(rf"\b{re.escape(short)}(?:'s)?\b", text)):   # case-sensitive on purpose
            found.append(a["account_id"])
    return found


def run_turn(user_msg, history, tools, brain, log=print, session_log=None, on_event=None):
    """One chat message. Same inputs and outputs as the old harness: returns (answer, steps).
    The agent's changes stay in tools.draft. Every step is also recorded in tools.trace (and sent to on_event as it
    happens), so the app's Workflow screen can show the run live: guards, LLM calls, tools, SQL, checks, answer."""
    trace = tools.trace = []

    def emit(kind, **data):
        trace.append({"kind": kind, **data})
        if on_event:
            try:
                on_event(trace)
            except Exception:
                pass

    emit("prompt", text=user_msg)
    log(f"[harness] new request: {user_msg!r} | budget {S.BUDGET}, max {S.MAX_LLM_CALLS} LLM calls (LangGraph)")
    brain.log = log
    # earlier chat = context only, in ONE note, so the model can't mistake an old request for the current one
    earlier = history[-S.HISTORY_MESSAGES:]
    past = [SystemMessage("Earlier in this chat (ALREADY HANDLED, context only; do NOT act on these again):\n" +
                          "\n".join(f"{'User' if m['role'] == 'user' else 'Agent'}: {m['content'][:400]}" for m in earlier))
            ] if earlier else []
    # a change with no number ("increase revenue a bit") -> the change tools refuse, so the agent must ask
    tools.needs_number = bool(re.search(r"\b(increase|raise|grow|boost|reduce|decrease|lower|cut|improve)\b", user_msg, re.I)
                              and not re.search(r"\d|\b(one|two|three|four|five|six|seven|eight|nine|ten|half|double)\b",
                                                user_msg, re.I))
    # the message names one account that isn't open -> open it now, so every model starts on the right account
    pre = []
    named = mentioned_accounts(user_msg)
    switch = bool(re.search(r"\b(open|load|switch|pull|change to|go to|move to)\b", user_msg, re.I))
    other = [a for a in named if a != tools.account]
    if tools.account and other and not switch:
        # an account is open and the message is about ANOTHER one: no answer, no model call. The user decides.
        acc = E.find_account(tools.account) or {"name": ""}
        oth = E.find_account(other[0]) or {"name": ""}
        unsaved = bool(not tools.seeded and tools.draft != tools.current)
        answer = (f"The active account is **{tools.account} · {acc['name']}**, but your question is about "
                  f"**{other[0]} · {oth['name']}**. I didn't answer, so the numbers can't get mixed up.\n\n"
                  f"To switch, say **“open {other[0]}”** and ask again." +
                  (f" Note: {tools.account} has unsaved Proposed changes; switching discards them, so save them "
                   "first if you want to keep them." if unsaved else "") +
                  (" (The agent works on one account at a time.)" if len(named) > 1 else ""))
        log(f"[harness] {tools.account} is open but the message is about {other[0]} -> no answer, asked the user")
        emit("guard", text=f"{tools.account} is open but the message names {other[0]}: no model call, the user is asked")
        emit("answer", text=answer, model="(no model call)", tokens=0, llm_calls=0, tool_calls=0)
        return answer, []
    tools.lock_account = tools.account if tools.account and not switch else None   # the model can't switch on its own
    if len(named) == 1 and named[0] != tools.account:
        mark = len(E.SQL_LOG)
        r = tools.call("load_account", {"account": named[0]})
        sql = sql_summary(E.SQL_LOG[mark:])
        tools.load_result = r if "error" not in r else None
        pre.append({"tool": "load_account", "args": {"account": named[0]}, "result": r, "budget_left": S.BUDGET, "sql": sql})
        tools._turn_account = getattr(tools, "loaded", None)
        log(f"[harness] the message names {named[0]} -> opened it before asking the model")
        emit("guard", text=f"The message names {named[0]}, so the code opened it before asking the model")
        emit("tool", tool="load_account", args={"account": named[0]}, result=r, sql=sql, by="code", budget_left=S.BUDGET)
    # Proposed already has changes and the request is relative ("+2 points", "increase … by 1%") without saying
    # what to build on -> the change tools refuse, so the agent must ask "on Current or on Proposed?"
    tools.needs_base = bool(tools.account and not tools.seeded and not pre and tools.draft != tools.current
                            and re.search(r"\b(increase|raise|reduce|decrease|lower|cut|add|more|less|compare)\b", user_msg, re.I)
                            and not re.search(r"\b(current|proposed|proposal|scenario|on top|from scratch)\b", user_msg, re.I))
    if tools.account and not tools.seeded and tools.draft != tools.current and re.search(r"\b(on|from|to) (the )?current\b", user_msg, re.I):
        tools.reset_draft()                         # "… on Current": start again from Current, as the user said
        log("[harness] the user said 'on Current' -> Proposed restarted from Current")
        emit("guard", text="The message says to start from Current, so Proposed restarted from Current")
    if tools.needs_number:
        emit("guard", text="A change with no number: the change tools will refuse, so the agent must ask how much")
    if tools.needs_base:
        emit("guard", text="Proposed already has changes: the agent must ask 'on Current or on Proposed?'")
    request = user_msg
    if tools.account:                     # the app's open account, inside the request so the model can't miss it
        try:
            name = E.find_account(tools.account)["name"]
        except Exception:
            name = ""
        request = (f"[Open in the app: account {tools.account} {name} · Proposed = {tools._draft_source()}]\n{user_msg}")
    memory = [m for m in [log_message(session_log)] if m]
    opened = []                           # the code already opened the account: show the model that call and its result
    if pre and "error" not in pre[0]["result"]:
        opened = [AIMessage(content="", tool_calls=[{"name": "load_account", "args": pre[0]["args"], "id": "opened_by_code"}]),
                  ToolMessage(json.dumps(pre[0]["result"], default=str), tool_call_id="opened_by_code")]
    start = {"messages": [SystemMessage(S.SYSTEM_PROMPT)] + memory + past + [HumanMessage(request)] + opened,
             "budget": S.BUDGET, "llm_calls": 0, "tokens": 0, "steps": [], "force_next": False, "forced": False,
             "fix_asked": False, "turn_start": copy.deepcopy(tools.draft), "best_ok": None, "answer": "", "next": ""}
    emit("context", text=f"{len(start['messages'])} messages: rules, " + ("session memory, " if memory else "")
         + ("earlier chat, " if past else "") + "your request" + (f" (open account {tools.account})" if tools.account else "")
         + (" and the account data the code already loaded" if opened else ""),
         tools=len(build_menu()))
    config = {"configurable": {"tools": tools, "brain": brain, "log": log, "user_msg": user_msg},
              "recursion_limit": 4 * S.MAX_LLM_CALLS + 10}
    end, tokens_seen, steps_seen = start, 0, 0
    for mode, chunk in GRAPH.stream(start, config=config, stream_mode=["updates", "values"]):
        if mode == "values":
            end = chunk
            continue
        for node, upd in chunk.items():                     # one finished graph node -> one trace entry
            upd = upd or {}
            if node == "llm":
                if upd.get("forced"):
                    emit("limit", text="A limit was reached (calls, budget or a stuck solver): no more tools")
                else:
                    m = upd["messages"][-1]
                    emit("llm", n=upd["llm_calls"], model=brain.model, tokens=upd["tokens"] - tokens_seen,
                         tool_calls=[{"tool": c["name"], "args": c["args"]} for c in (m.tool_calls or [])],
                         text=(m.content or "")[:400])
                    tokens_seen = upd["tokens"]
            elif node == "tools":
                for s in upd.get("steps", [])[steps_seen:]:
                    emit("tool", tool=s["tool"], args=s["args"], result=s["result"], sql=s.get("sql", {}),
                         budget_left=s["budget_left"], by="model")
                steps_seen = len(upd.get("steps", []))
            elif node == "check_answer":
                if upd.get("next") == "llm":
                    emit("check", ok=False, text="The draft breaks the user's limits, so it goes back to the model to fix")
                else:
                    emit("check", ok=True, text="Checked: within the user's limits and not empty")
                tokens_seen = upd.get("tokens", tokens_seen)
            elif node == "final_answer":
                emit("check", ok=True, text="Forced answer: written from the tool results, with no tools allowed")
    answer = end["answer"] or "Stopped: step limit reached."
    if brain.model in S.MODEL_CHAIN and brain.model != S.MODEL:   # be open: backup models follow the rules less reliably
        answer += (f"\n\n_Answered by the backup model **{brain.model.split('/')[-1]}** (the main model's free daily "
                   "limit is used up). Double-check the numbers in the P&L._")
    emit("answer", text=answer, model=brain.model, tokens=end["tokens"], llm_calls=end["llm_calls"],
         tool_calls=len(pre) + len(end["steps"]))
    return answer, pre + end["steps"]
