"""The harness: wraps the LLM and decides what it sees, what it may call, and when it must stop.
This file holds the shared helpers and the ORIGINAL hand-written loop (engine "sdk").
The default engine is LangGraph (harness_lg.py); the switch is settings.ENGINE (see the bottom of this file).
  build_menu()  -> tool list the LLM sees (only TOOL_RULES tools, with cost in the description)
  Brain         -> Groq client with fallback model
  run_turn()    -> the loop: LLM -> tool -> result -> LLM ... -> final answer
"""
import copy, json, re, time
from datetime import datetime
import settings as S
from tools import PARAMS


class DailyLimit(Exception):
    """Groq's per-day quota is used up."""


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


class Brain:
    """The LLM. Only this class talks to Groq."""
    def __init__(self, api_key):
        from openai import OpenAI
        self.client = OpenAI(api_key=api_key, base_url=S.GROQ_BASE_URL, max_retries=1)
        self.model = S.MODEL
        self.log = print

    def ask(self, messages, menu, force_answer=False):
        retries_left, switched, waits_left = 2, False, 8
        while True:
            try:
                extra = {"tools": menu, "tool_choice": "none" if force_answer else "auto"} if menu else {}
                r = self.client.chat.completions.create(model=self.model, messages=messages,
                                                        temperature=S.TEMPERATURE, **extra)
                return r.choices[0].message, r.usage.total_tokens if r.usage else 0
            except Exception as e:
                text = str(e).lower()
                if "per day" in text or "tpd" in text or "rpd" in text:             # DAILY limit: waiting won't help
                    raise DailyLimit("Groq daily token limit reached for this model. It resets gradually over 24 hours; "
                                     "try again later.") from None
                if ("rate limit" in text or "429" in text) and waits_left > 0:      # free-tier limit: wait, same model
                    waits_left -= 1
                    m = re.search(r"try again in ([\d.]+)(ms|s)", text)
                    wait = float(m.group(1)) / (1000 if m and m.group(2) == "ms" else 1) if m else 15
                    self.log(f"[harness] Groq rate limit -> waiting {min(wait + 1, 60):.0f}s, same model")
                    time.sleep(min(wait + 1, 60))
                    continue
                if force_answer and "tool choice is none" in text and retries_left > 0:   # model ignored "no tools"
                    retries_left -= 1
                    messages = messages + [{"role": "system", "content": "No more tools. Write your final answer now, "
                                            "using only the tool results above."}]
                    menu = None                                                    # send no tools at all
                    continue
                if "tool call validation failed" in text and retries_left > 0:   # model sent bad tool inputs: retry
                    retries_left -= 1
                    messages = messages + [{"role": "system", "content":
                        "Your last tool call had invalid inputs. Leave out optional inputs you don't need; "
                        f"don't send null. Error: {str(e)[:300]}"}]
                    continue
                if "rate limit" in text or "429" in text:                   # still limited after ~2 min: give up, don't downgrade
                    raise
                if not switched and self.model == S.MODEL:                  # one switch to the fallback model
                    self.model, switched = S.FALLBACK_MODEL, True
                    continue
                raise


def run_turn(user_msg, history, tools, brain, log=print):
    """One chat message. Returns (answer, steps). The agent's changes stay in tools.draft."""
    menu, budget, steps, tokens = build_menu(), S.BUDGET, [], 0
    msgs = [{"role": "system", "content": S.SYSTEM_PROMPT}] + history[-S.HISTORY_MESSAGES:] + \
           [{"role": "user", "content": user_msg}]
    log(f"[harness] new request: {user_msg!r} | budget {budget}, max {S.MAX_LLM_CALLS} LLM calls")
    brain.log, force_next = log, False
    turn_start = copy.deepcopy(tools.draft)
    best_ok = None                                       # best draft that met the user's limits (if any are set)
    fix_asked = False

    for call_no in range(1, S.MAX_LLM_CALLS + 1):
        force = call_no == S.MAX_LLM_CALLS or budget <= 0 or force_next
        if force:
            log("[harness] limit reached -> asking for the final answer, no more tools")
        if force:
            note = enforce_limits(tools, best_ok, turn_start, log)
            answer, used = final_answer(brain, user_msg, steps, tools, log)
            tokens += used
            log(f"[brain] final answer ({brain.model}, {tokens} tokens, {len(steps)} tool calls)")
            return (note + answer) if note else answer, steps
        msg, used = brain.ask(msgs, menu)
        tokens += used
        if not msg.tool_calls:
            if tools.limits and tools.violations() and not fix_asked:       # ONE chance for the agent to fix it
                fix_asked = True
                log(f"[harness] draft breaks user limits {tools.violations()} -> agent must fix it")
                msgs.append({"role": "assistant", "content": msg.content or ""})
                msgs.append({"role": "system", "content": f"Your draft breaks the user's limits: {tools.violations()}. "
                             "Fix it with the tools (or reset_draft), then answer. Do not finish with a violating draft."})
                force_next = budget <= 2
                continue
            note = enforce_limits(tools, best_ok, turn_start, log)
            answer = (msg.content or "").strip()
            if note:
                answer = note + answer
            if not answer:                                   # empty answer: ask once more, then write one ourselves
                log("[harness] empty answer -> asking again")
                msgs.append({"role": "system", "content": "Your answer was empty. Write the final answer now in text."})
                msg, used = brain.ask(msgs, None, force_answer=True)
                tokens += used
                answer = (msg.content or "").strip() or fallback_answer(tools)
            log(f"[brain] final answer ({brain.model}, {tokens} tokens, {len(steps)} tool calls)")
            return answer, steps

        msgs.append({"role": "assistant", "content": msg.content or "",
                     "tool_calls": [tc.model_dump() for tc in msg.tool_calls]})
        for tc in msg.tool_calls:
            name = tc.function.name
            try:
                args = json.loads(tc.function.arguments or "{}")
            except json.JSONDecodeError:
                args = {}
            args = {k: v for k, v in args.items() if k} if isinstance(args, dict) else {}   # drop junk like {'': {}}
            same = [s for s in steps if s["tool"] == name and s["args"] == args and s.get("draft_before") == tools.draft]
            if same and name.startswith(("solve", "set", "change", "optimize")):
                result = {"error": "You already made this exact call on this same draft; the result would be identical: "
                                   f"{short(same[-1]['result'])}. Try something different or answer."}
                log(f"[brain] asks {name}({args})")
                log(f"[harness] duplicate call blocked (no budget used)")
                steps.append({"tool": name, "args": args, "result": result, "budget_left": budget})
                msgs.append({"role": "tool", "tool_call_id": tc.id, "content": json.dumps(result)})
                continue
            draft_before = copy.deepcopy(tools.draft)
            cost = S.TOOL_RULES.get(name, {}).get("cost", 0)
            if name in S.TOOL_RULES and cost > budget:
                result = {"error": f"not enough budget ({budget} left, {name} costs {cost}). Answer with what you have."}
            else:
                budget -= cost
                result = tools.call(name, args)              # unknown tools/bad args come back as {"error": ...}
            log(f"[brain] asks {name}({args})")
            log(f"[tool]  {short(result)} | budget left {budget}")
            steps.append({"tool": name, "args": args, "result": result, "budget_left": budget, "draft_before": draft_before})
            msgs.append({"role": "tool", "tool_call_id": tc.id, "content": json.dumps(result)[:S.MAX_RESULT_CHARS]})
        if getattr(tools, "loaded", None) and tools.loaded != getattr(tools, "_turn_account", None):
            tools._turn_account = tools.loaded            # switched account mid-turn: limits/fallbacks refer to the new one
            turn_start, best_ok = copy.deepcopy(tools.current), None
        if tools.limits and not tools.violations():         # remember the compliant draft that moved revenue most
            ch = abs(tools.get_pnl()["total_revenue_change_pct"])
            if best_ok is None or ch > best_ok[0]:
                best_ok = (ch, copy.deepcopy(tools.draft))
        last3 = [s["tool"] for s in steps[-3:]]
        if len(last3) == 3 and len(set(last3)) == 1 and last3[0].startswith(("solve", "optimize")):   # stuck repeating a solver
            log(f"[harness] {last3[0]} called 3 times in a row -> stopping tools, asking for the answer")
            msgs.append({"role": "system", "content": "You are repeating the same solver. Stop. Check total_revenue_change_pct "
                         "in the last result and write the final answer now."})
            force_next = True
    return "Stopped: step limit reached.", steps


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


def final_answer(brain, user_msg, steps, tools, log):
    """Forced answer: a clean conversation with NO tools and NO tool history, so the model can only write text.
    If that still fails, the harness writes the summary itself. Never crashes."""
    facts = "\n".join(f"- {s['tool']}({s['args']}) -> {short(s['result'])}" for s in steps) or "- (no tool calls)"
    p = tools.get_pnl()
    msgs = [{"role": "system", "content": S.SYSTEM_PROMPT + "\n\nNo tools are available now. Answer from the facts given."},
            {"role": "user", "content": f"Request: {user_msg}\n\nWhat was done:\n{facts}\n\n"
                                        f"Current draft vs current contract: {json.dumps(p)}\n\nWrite the final answer."}]
    try:
        msg, used = brain.ask(msgs, None, force_answer=True)
        text = (msg.content or "").strip()
        if text:
            return text, used
    except Exception as e:
        log(f"[harness] final answer failed ({str(e)[:80]}) -> harness writes the summary")
    return fallback_answer(tools), 0


def fallback_answer(tools):
    """Written by the harness if the model gives no answer: plain facts from the tools."""
    p = tools.get_pnl()
    tr, om = p["Total revenue (total $)"], p["Operating margin %"]
    return (f"(The model gave no answer; summary written by the harness.) Draft vs current: total revenue "
            f"${tr['current']:,.0f} -> ${tr['draft']:,.0f} ({p['total_revenue_change_pct']:+.2f}%), operating margin "
            f"{om['current']:.2f}% -> {om['draft']:.2f}%. Check the draft before applying.")


def short(result):
    """One-line preview of a tool result for the log."""
    if "error" in result:
        return f"ERROR {result['error']}"
    bits = [f"{k}={result[k]}" for k in ("done", "reachable", "discount_change_points", "reduction_change_points",
                                         "best_possible_extra_change_pct", "total_revenue_change_pct",
                                         "revenue_change_pct_by_product") if k in result and result[k] is not None]
    return ", ".join(bits) or json.dumps(result)[:120]


def save_log(lines):
    S.LOG_DIR.mkdir(exist_ok=True)
    path = S.LOG_DIR / f"chat_{datetime.now():%Y%m%d_%H%M%S}.txt"
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


# ---------------- engine switch: everyone imports Brain and run_turn from here ----------------
SDKBrain, run_turn_sdk = Brain, run_turn
if S.ENGINE == "langgraph":                                   # LangGraph + ChatGroq (harness_lg.py)
    def Brain(api_key):                                      # noqa: F811
        from harness_lg import GroqBrain
        return GroqBrain(api_key)

    def run_turn(user_msg, history, tools, brain, log=print):    # noqa: F811
        from harness_lg import run_turn as lg_run_turn
        return lg_run_turn(user_msg, history, tools, brain, log)
