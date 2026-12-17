"""HARNESS TEST for the LangGraph agent (harness.py). No Groq calls: a scripted stand-in model plays each conversation.
  1. 14 conversations: tool calls, budget, refusals, final draft and answer must match harness_expected.json
     (recorded from the original hand-written loop, which was proven identical before it was removed).
  2. ChatGroq retry rules, with simulated Groq errors.
  3. The messages sent to Groq are in the right format.
Run:  python harness_test.py"""
import copy, json, os, time
from dotenv import load_dotenv
load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))
from langchain_core.messages import AIMessage
import engine as E, harness as H, settings as S, tools as T
LG = H

OB, IB, FHD = "OB/3P SP", "IB/RB SP", "FHD"
results = []


def check(name, ok, info=""):
    results.append(ok)
    print(f"  {'PASS' if ok else 'FAIL'}  {name}" + (f"  [{info}]" if info else ""))


class Fake:
    """Scripted model: each script item = the tool calls of one reply; then a text answer."""
    def __init__(self, script, stubborn=False, empty=False, answer="final answer"):
        self.script, self.model, self.log = [list(s) for s in script], "fake", print
        self.stubborn, self.empty, self.answer = stubborn, empty, answer
    def ask(self, msgs, menu, force_answer=False):
        if force_answer and self.stubborn:
            raise Exception("Error code: 400 - Tool choice is none, but model called a tool")
        if self.script and not force_answer:
            calls = self.script.pop(0)
            return AIMessage(content="", tool_calls=[{"name": n, "args": a, "id": f"c{i}"}
                                                     for i, (n, a) in enumerate(calls)]), 10
        return AIMessage(content="" if self.empty else self.answer), 10


SCRIPTS = {
    "load + solve (multi-step)": dict(start=None, script=[[("load_account", {"account": "bolt"})],
                                                          [("solve_discount_for_target", {"products": [OB], "target_change_pct": 2})],
                                                          [("get_pnl", {})]]),
    "analysis only": dict(script=[[("get_stats", {"group_by": "zone"})], [("get_pnl", {})], [("get_dilution", {"by": "product"})]]),
    "two tools in one reply": dict(script=[[("get_pnl", {}), ("get_discounts", {"product": OB})]]),
    "optimizer heavy-first": dict(script=[[("optimize_discounts", {"products": [OB, IB], "target_change_pct": 2, "priority": "heaviest",
                                                                   "max_change_pp": 8, "keep_zones": [2]})]]),
    "unreachable target": dict(script=[[("optimize_discounts", {"products": [OB], "target_change_pct": 3, "max_change_pp": 10,
                                                                "keep_breaks": [{"from_lb": 1, "to_lb": 5}]})]]),
    "surcharges + dim divisor": dict(script=[[("set_surcharge_reduction", {"surcharge": "Residential delivery (FHD)", "reduction_pct": 20})],
                                             [("set_dim_divisor", {"divisor": 166, "products": [OB]})]]),
    "refusals (divisor 120, made-up tool)": dict(script=[[("set_dim_divisor", {"divisor": 120})], [("set_fuel", {"pct": 30})]]),
    "duplicate call blocked": dict(script=[[("solve_reduction_for_target", {"target_change_pct": 50, "surcharges": ["AHS Weight"]})]] * 2),
    "stuck solver stopped": dict(script=[[("solve_discount_for_target", {"products": [FHD], "target_change_pct": 0.1})]] * 15),
    "budget runs out": dict(script=[[("optimize_discounts", {"products": [OB], "target_change_pct": 0.5 + i / 10})] for i in range(15)]),
    "stubborn model (forced answer fails)": dict(script=[[("get_pnl", {})]] * 30, stubborn=True),
    "empty answer": dict(script=[[("solve_reduction_for_target", {"target_change_pct": 1})]], empty=True),
    "user limit broken, then restored": dict(script=[
        [("set_limits", {"limits": [{"product": FHD, "max_revenue_change_pct": 2}]})],
        [("set_surcharge_reduction", {"surcharge": "Residential delivery (FHD)", "reduction_pct": 38})],
        [("set_surcharge_reduction", {"surcharge": "Residential delivery (FHD)", "reduction_pct": 20})]]),
    "no account loaded": dict(start=None, script=[[("get_pnl", {})], [("list_accounts", {})]]),
}


def play(spec):
    v1, meta = E.load_contract("ACME01", version=1)
    tools = T.Tools(None, None) if spec.get("start", "acme") is None else T.Tools("ACME01", v1, copy.deepcopy(v1), meta)
    brain = Fake(spec["script"], spec.get("stubborn", False), spec.get("empty", False))
    answer, steps = H.run_turn("test request", [{"role": "user", "content": "earlier"}, {"role": "assistant", "content": "ok"}],
                               tools, brain, lambda x: None)
    ch = round(tools.get_pnl()["total_revenue_change_pct"], 4) if tools.account else None
    return {"tools": [s["tool"] for s in steps], "budget_left": [s["budget_left"] for s in steps],
            "errors": [isinstance(s["result"], dict) and "error" in s["result"] for s in steps],
            "account": tools.account, "revenue_change_pct": ch, "answer_start": answer[:40]}


EXPECTED = json.load(open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "harness_expected.json")))
print("1. CONVERSATIONS (expected results recorded from the original loop)")
for name, spec in SCRIPTS.items():
    got, want = play(spec), EXPECTED[name]
    bad = [k for k in want if got[k] != want[k]]
    check(f"{name}", not bad, f"{len(got['tools'])} tool calls, budget left {got['budget_left'][-1] if got['budget_left'] else S.BUDGET}"
          + (f", revenue {got['revenue_change_pct']:+.2f}%" if got["revenue_change_pct"] else "")
          if not bad else f"differs in {bad}: got {[got[k] for k in bad]} expected {[want[k] for k in bad]}")


print("\n2. CHATGROQ RETRY RULES (simulated Groq errors)")


class FakeChat:
    """Stands in for ChatGroq: raises the given errors in order, then answers."""
    def __init__(self, errors, seen):
        self.errors, self.seen = errors, seen
    def bind_tools(self, menu, tool_choice="auto"):
        self.seen.append(("bind", tool_choice))
        return self
    def invoke(self, messages):
        self.seen.append(("invoke", len(messages)))
        if self.errors:
            raise Exception(self.errors.pop(0))
        return AIMessage(content="ok", usage_metadata={"input_tokens": 5, "output_tokens": 5, "total_tokens": 10})


def brain_with(errors):
    b, seen, errs = LG.Brain("not-a-real-key"), [], list(errors)
    b.log = lambda x: seen.append(("log", x))
    b._chat = lambda: FakeChat(errs, seen)
    return b, seen


real_sleep, LG.time.sleep = time.sleep, lambda s: None
try:
    b, seen = brain_with(["Error code: 429 - Rate limit reached ... Please try again in 1.5s"])
    msg, used = b.ask([], H.build_menu())
    check("per-minute rate limit: waits, retries on the SAME model", msg.content == "ok" and b.model == S.MODEL,
          next(x[1] for x in seen if x[0] == "log"))
    H.EXHAUSTED.clear()
    b, _ = brain_with(["Error code: 429 - Rate limit reached for model openai/gpt-oss-120b on tokens per day (TPD): Limit 200000"])
    msg, _ = b.ask([], None)
    check("daily limit on the main model: switches to the next model in the chain, same request", msg.content == "ok"
          and b.model == S.MODEL_CHAIN[1], b.model)
    check("...and the next chat starts on that model right away (no wasted call)", H.Brain("x").model == S.MODEL_CHAIN[1])
    b, _ = brain_with(["Error code: 404 - The model `qwen/qwen3.8-27b` does not exist"] )
    b.model = S.MODEL_CHAIN[2]
    msg, _ = b.ask([], None)
    check("a model Groq no longer offers is skipped", msg.content == "ok" and b.model != S.MODEL_CHAIN[2], b.model)
    H.EXHAUSTED.clear()
    b, _ = brain_with(["tokens per day (TPD)"] * len(S.MODEL_CHAIN))
    try:
        b.ask([], None); ok = False
    except H.DailyLimit as e:
        ok = "every model" in str(e)
    check("every model's daily limit used up: one clear message", ok)
    H.EXHAUSTED.clear()
    b, seen = brain_with(["Error code: 400 - tool call validation failed: parameters for tool get_pnl did not match"])
    msg, _ = b.ask([], H.build_menu())
    check("bad tool inputs: retried once with a correction note", msg.content == "ok" and [x for x in seen if x[0] == "invoke"][-1][1] == 1)
    b, seen = brain_with(["Error code: 400 - Tool choice is none, but model called a tool"])
    msg, _ = b.ask([], H.build_menu(), force_answer=True)
    check("forced answer but model called a tool: retried with NO tools", msg.content == "ok" and seen[0] == ("bind", "none")
          and ("bind", "none") not in seen[2:])
    b, _ = brain_with(["Error code: 503 - service unavailable"])
    msg, _ = b.ask([], None)
    check("other error: one switch to the fallback model", msg.content == "ok" and b.model == S.FALLBACK_MODEL, b.model)
    b, _ = brain_with(["Error code: 429 - Rate limit reached, try again in 1s"] * 9)
    try:
        b.ask([], None); ok = False
    except Exception as e:
        ok = "rate limit" in str(e).lower() and b.model == S.MODEL
    check("rate limit that never clears: gives up WITHOUT downgrading the model", ok)
finally:
    LG.time.sleep = real_sleep


print("\n3. MESSAGES SENT TO GROQ ARE IN THE RIGHT FORMAT")
from langchain_groq.chat_models import _convert_message_to_dict
cap = []


class Capture(Fake):
    def ask(self, msgs, menu, force_answer=False):
        cap.append(list(msgs))
        return super().ask(msgs, menu, force_answer)


v1, meta = E.load_contract("ACME01", version=1)
LG.run_turn("hi", [], T.Tools("ACME01", v1, copy.deepcopy(v1), meta),
            Capture([[("get_pnl", {}), ("get_discounts", {"product": OB})]]), lambda x: None)
payload = [_convert_message_to_dict(m) for m in cap[-1]]
roles = [m["role"] for m in payload]
ai = next(m for m in payload if m["role"] == "assistant")
tool_ids = [m["tool_call_id"] for m in payload if m["role"] == "tool"]
check("conversation order: rules, user, assistant (2 tool calls), tool, tool",
      roles == ["system", "user", "assistant", "tool", "tool"], str(roles))
check("the request starts with the open account", payload[1]["content"].startswith("[Open in the app: account ACME01 Acme Home Goods"),
      payload[1]["content"][:90])
check("each tool result points to its tool call", tool_ids == [c["id"] for c in ai["tool_calls"]], str(tool_ids))
check("tool call inputs are sent as JSON text", json.loads(ai["tool_calls"][1]["function"]["arguments"]) == {"product": OB})
m = AIMessage(content="", tool_calls=[{"name": "get_pnl", "args": {}, "id": "a"}],
              invalid_tool_calls=[{"name": "get_stats", "args": "{bad json", "id": "b", "error": "x"}])
fixed = LG.as_ai_message(m)
check("a tool call with broken JSON is kept (inputs = {}) so the tool can refuse it", [c["name"] for c in fixed.tool_calls] == ["get_pnl", "get_stats"])

print("\n4. EARLIER CHAT IS CONTEXT ONLY")
cap.clear()
LG.run_turn("new question", [{"role": "user", "content": "old request"}, {"role": "assistant", "content": "old answer"}],
            T.Tools("ACME01", v1, copy.deepcopy(v1), meta), Capture([]), lambda x: None)
sent = cap[-1]
humans = [m for m in sent if m.type == "human"]
check("only the latest message is a user request", len(humans) == 1 and humans[0].content.endswith("new question"), humans[0].content[-40:])
check("earlier chat goes in one 'already handled' note", any(m.type == "system" and "ALREADY HANDLED" in m.content
                                                              and "old request" in m.content for m in sent))
t = T.Tools("ACME01", v1, copy.deepcopy(v1), meta)
t.change_discount("OB/3P SP", -5)
pn = t.get_pnl()
check("get_pnl gives operating margin by product and the lowest one",
      set(pn["operating_margin_by_product"]) == {OB, IB, FHD} and pn["lowest_margin_product"]["current"] in (OB, IB, FHD),
      f"lowest now {pn['lowest_margin_product']}, OB/3P {pn['operating_margin_by_product'][OB]}")

t2 = T.Tools("ACME01", v1, copy.deepcopy(v1), meta)
ans, steps = LG.run_turn("Increase revenue a bit", [], t2, Fake([[("solve_discount_for_target", {"products": [OB], "target_change_pct": 1})]]),
                         lambda x: None)
check("'increase revenue a bit' (no number): change tools refuse, nothing changes",
      "no number" in steps[0]["result"].get("error", "") and t2.draft == v1, steps[0]["result"].get("error", "")[:60])
t3 = T.Tools("ACME01", v1, copy.deepcopy(v1), meta)
ans, steps = LG.run_turn("Increase revenue by 1%", [], t3, Fake([[("solve_discount_for_target", {"products": [OB], "target_change_pct": 1})]]),
                         lambda x: None)
check("...with a number the change goes through", steps[0]["result"].get("reachable") is True and t3.draft != v1)

t4 = T.Tools("ACME01", v1, copy.deepcopy(v1), meta)
r = t4.call("compare_scenarios", {"options": [
    {"name": "A", "steps": [{"tool": "change_discount", "args": {"product": OB, "points": -2}}]},
    {"name": "B", "steps": [{"tool": "change_discount", "args": {"product": OB, "points": -4, "from_lb": 6, "to_lb": 20}}]}]})
t5 = T.Tools("ACME01", v1, copy.deepcopy(v1), meta); t5.change_discount(OB, -4, from_lb=6, to_lb=20)
check("compare_scenarios: options don't stack (B = B alone) and Proposed is unchanged",
      t4.scenarios[1]["contract"] == t5.draft and t4.draft == v1 and [x["scenario"] for x in r["scenarios"]] == ["A", "B"],
      f"A {r['scenarios'][0]['change_vs_current_pct']}%, B {r['scenarios'][1]['change_vs_current_pct']}%")
ans, steps = LG.run_turn("Increase revenue a bit", [], T.Tools("ACME01", v1, copy.deepcopy(v1), meta),
                         Fake([[("compare_scenarios", {"options": [{"name": "A", "steps": [{"tool": "change_discount",
                                                                    "args": {"product": OB, "points": -2}}]}]})]]), lambda x: None)
check("...and the no-number guard also refuses a comparison", "no number" in steps[0]["result"].get("error", ""))

t6 = T.Tools(None, None)
ans, steps = LG.run_turn("For Acme OB/3P, compare three options", [], t6, Fake([]), lambda x: None)
check("a message naming an account opens it before the model runs (even a weak model can't miss it)",
      t6.account == "ACME01" and steps[0]["tool"] == "load_account", steps[0]["tool"] if steps else "no steps")
t7 = T.Tools("ACME01", v1, copy.deepcopy(v1), meta)
ans, steps = LG.run_turn("show the delta vs current", [], t7, Fake([]), lambda x: None)
check("...but not for ordinary words ('delta') or the account already open", t7.account == "ACME01" and not steps)

class Seen(Fake):
    """Records what the model was sent."""
    def ask(self, msgs, menu, force_answer=False):
        self.sent = msgs
        return super().ask(msgs, menu, force_answer)


t9 = T.Tools(None, None)
b9 = Seen([[("load_account", {"account": "Acme"})]])
mark = len(E.SQL_LOG)
ans, steps = LG.run_turn("Pull the data for Acme and show me total revenue", [], t9, b9, lambda x: None)
sent = [m for m in b9.sent if m.type == "tool" and m.tool_call_id == "opened_by_code"]
check("the account the code opened is shown to the model as a load_account result (so it needn't ask again)",
      len(sent) == 1 and "398498.23" in sent[0].content)
check("...and if the model opens it again anyway, the earlier result comes back free: no reload, no SQL, no budget",
      steps[1]["tool"] == "load_account" and "already open" in steps[1]["result"]["done"] and steps[1]["sql"] == {}
      and steps[1]["budget_left"] == S.BUDGET and [e["kind"] for e in t9.trace].count("tool") == 2, str(steps[1]["result"]["done"])[:60])
check("the trace counts SQL table reads as one line ('table reads'), next to the SQL functions",
      t9.trace[2]["sql"].get("table reads", 0) > 0 and "pnl()" in t9.trace[2]["sql"], str(t9.trace[2]["sql"]))

t10 = T.Tools("ACME01", v1, copy.deepcopy(v1), meta, seeded=True)
b10 = Seen([[("get_pnl", {})]])
b10.sent = None
ans, steps = LG.run_turn("Why is Bolt at break-even?", [], t10, b10, lambda x: None)
check("Acme open + a question about Bolt: no answer and no model call; the user is told the active account",
      t10.account == "ACME01" and not steps and b10.sent is None and "active account is **ACME01" in ans and "open BOLT02" in ans, ans[:70])
t11 = T.Tools("ACME01", v1, copy.deepcopy(v1), meta, seeded=True)
ans, steps = LG.run_turn("open Bolt", [], t11, Fake([]), lambda x: None)
check("...'open Bolt' switches (the user asked for it)", t11.account == "BOLT02" and steps[0]["tool"] == "load_account")
t12 = T.Tools("ACME01", v1, copy.deepcopy(v1), meta, seeded=True)
ans, steps = LG.run_turn("what is the margin of bolt01?", [], t12, Fake([[("load_account", {"account": "bolt01"})]]), lambda x: None)
check("...a typo the code can't match ('bolt01'): the model can't switch on its own either",
      t12.account == "ACME01" and "active account is ACME01" in steps[0]["result"]["error"], steps[0]["result"].get("error", "")[:60])
t13 = T.Tools(None, None)
r = t13.call("load_account", {"account": "bolt01"})
check("...with no account open, a typo gets 'Did you mean BOLT02?' (the agent asks instead of guessing)",
      "Did you mean BOLT02" in r.get("error", ""), r.get("error", "")[:80])

real_list = LG.E.list_accounts                                               # a NEW account, added only in the data
LG.E.list_accounts = lambda: real_list() + [{"account_id": "FROS06", "name": "Frost Logistics"},
                                            {"account_id": "PRIM07", "name": "Prime Retail"},
                                            {"account_id": "PRIM08", "name": "Prime Outdoor"}]
try:
    check("a new account in the database is found by name with no code change ('Frost')",
          LG.mentioned_accounts("Show Frost's margin by product") == ["FROS06"], str(LG.mentioned_accounts("Show Frost's margin by product")))
    check("...and by ID in any case ('fros06')", LG.mentioned_accounts("open fros06") == ["FROS06"])
    check("...an ordinary lower-case word is not a name ('the frost season')", LG.mentioned_accounts("the frost season") == [])
    check("...a short name shared by two accounts ('Prime') needs the full name",
          LG.mentioned_accounts("Show Prime margins") == [] and LG.mentioned_accounts("Show Prime Outdoor margins") == ["PRIM08"])
    check("...the existing accounts still work ('Bolt', 'Delta Furniture')",
          LG.mentioned_accounts("Why is Bolt at break-even?") == ["BOLT02"]
          and LG.mentioned_accounts("open delta furniture") == ["DELT04"])
finally:
    LG.E.list_accounts = real_list

changed = copy.deepcopy(v1); changed["min_charge"][FHD] = 99.0                 # Proposed already has a change
t8 = T.Tools("ACME01", v1, copy.deepcopy(changed), meta)
ans, steps = LG.run_turn("Increase OB/3P discounts by 2 points", [], t8,
                         Fake([[("change_discount", {"product": OB, "points": 2})]]), lambda x: None)
check("Proposed has changes + '+2 points' without a base: the agent must ask 'on Current or on Proposed?'",
      "On top of Current" in steps[0]["result"].get("error", "") and t8.draft == changed)
t9 = T.Tools("ACME01", v1, copy.deepcopy(changed), meta)
ans, steps = LG.run_turn("Increase OB/3P discounts by 2 points on Current", [], t9,
                         Fake([[("change_discount", {"product": OB, "points": 2})]]), lambda x: None)
check("...'on Current': Proposed restarts from Current, then the change applies",
      t9.draft["min_charge"][FHD] == v1["min_charge"][FHD] and t9.draft != v1 and "error" not in steps[0]["result"])

print("\n4b. SESSION LOG (LONG MEMORY)")
t10 = T.Tools(None, None)
ans, steps = LG.run_turn("Pull the data for Acme and raise revenue 1% with OB/3P", [], t10,
                         Fake([[("solve_discount_for_target", {"products": [OB], "target_change_pct": 1})]]), lambda x: None)
line = H.session_entry("Pull the data for Acme and raise revenue 1% with OB/3P", steps, t10, 1)
check("a turn becomes one factual line: account, what changed, Proposed vs Current",
      line.startswith("#1 [ACME01]") and "opened ACME01" in line and "solve_discount_for_target(products=OB/3P SP" in line
      and "Proposed now +1.00% revenue vs Current" in line, line)
t11 = T.Tools("ACME01", v1, copy.deepcopy(v1), meta)
r = t11.call("compare_scenarios", {"options": [{"name": "A", "steps": [{"tool": "change_discount", "args": {"product": OB, "points": -2}}]},
                                                {"name": "B", "steps": [{"tool": "change_discount", "args": {"product": OB, "points": -4}}]}]})
line2 = H.session_entry("compare A and B", [{"tool": "compare_scenarios", "args": {}, "result": r}], t11, 2)
check("...comparisons are logged with the winner, and Proposed unchanged", "compared scenarios A / B (most revenue: B" in line2
      and "Proposed: no changes" in line2, line2)
line3 = H.session_entry("increase revenue a bit", [{"tool": "solve_discount_for_target", "args": {},
                        "result": {"error": "The user's request has no number"}}], t11, 3)
check("...a question back to the user is logged as 'asked for details, no change'", "asked the user for details, no change" in line3)
cap.clear()
log = [line, line2, line3] + [f"#{i} filler line {'x' * 120}" for i in range(4, 60)]
LG.run_turn("what did we do with Acme?", [], T.Tools("ACME01", v1, copy.deepcopy(v1), meta), Capture([]), lambda x: None, session_log=log)
note = next((m.content for m in cap[-1] if m.type == "system" and m.content.startswith("Session log")), "")
check("the log is sent to the model with every message, newest lines kept, capped in size",
      note and "#59 filler" in note and len(note) < 2800, f"{len(note)} chars")

print("\n4c. SMALL-MODEL MISTAKES ARE REPAIRED")
rej = ("Error code: 400 - {'error': {'message': 'Tool choice is none, but model called a tool', 'type': 'invalid_request_error', "
       "'code': 'tool_use_failed', 'failed_generation': '{\"name\": \"tool.get_stats\", \"arguments\": {\"group_by\": \"zone\"}}'}}")
b6, _ = brain_with([rej])
msg, _ = b6.ask([], H.build_menu())
check("a tool call Groq rejected ('tool.get_stats') is repaired into a real call", msg.tool_calls and
      msg.tool_calls[0]["name"] == "get_stats" and msg.tool_calls[0]["args"] == {"group_by": "zone"}, str(msg.tool_calls))
b7, _ = brain_with([rej, rej, rej])
msg, _ = b7.ask([], None, force_answer=True)
check("...when no tools are allowed, the same error gives an empty answer (the harness then writes one), not a crash",
      msg.content == "" and not msg.tool_calls)
fixed = LG.as_ai_message(AIMessage(content="", tool_calls=[{"name": "functions.get_pnl", "args": {}, "id": "a"}]))
check("...prefixed tool names ('functions.get_pnl') are cleaned", fixed.tool_calls[0]["name"] == "get_pnl")


class Stubborn(Fake):
    """Answers with empty text, then fails on the retry."""
    def ask(self, msgs, menu, force_answer=False):
        if force_answer:
            raise Exception("Error code: 400 - something odd")
        return AIMessage(content=""), 1


ans, steps = LG.run_turn("hello", [], T.Tools("ACME01", v1, copy.deepcopy(v1), meta), Stubborn([]), lambda x: None)
check("an empty answer whose retry fails still ends with a readable answer", bool(ans.strip()) and "Error code" not in ans, ans[:60])

print("\n5. REQUESTS STAY UNDER GROQ'S SIZE LIMIT")
from langchain_core.messages import HumanMessage, SystemMessage, ToolMessage
big = "x" * 9000
conv = ([SystemMessage(S.SYSTEM_PROMPT), SystemMessage("Earlier in this chat (ALREADY HANDLED): " + "y" * 2000),
         HumanMessage("current request")]
        + sum([[AIMessage(content="", tool_calls=[{"name": "get_stats", "args": {}, "id": f"t{i}"}]),
                ToolMessage(big, tool_call_id=f"t{i}")] for i in range(4)], []))
menu = H.build_menu()
small = H.fit(conv, menu, S.REQUEST_TOKEN_LIMIT)
check("a long conversation is trimmed under the limit", H.approx_tokens(small, menu) <= S.REQUEST_TOKEN_LIMIT,
      f"{H.approx_tokens(conv, menu)} -> {H.approx_tokens(small, menu)} tokens")
check("...the rules and the current request are kept", small[0].content == S.SYSTEM_PROMPT and any(m.content == "current request" for m in small))
check("...the newest tool result is kept (shortened only as much as needed)", small[-1].content.startswith(big[:5000]))
check("...tool calls and their results stay paired", [m.tool_call_id for m in small if isinstance(m, ToolMessage)]
      == [c["id"] for m in small if isinstance(m, AIMessage) for c in (m.tool_calls or [])])
b2, seen = brain_with(["Error code: 413 - Request too large for model on tokens per minute (TPM): Limit 8000, Requested 8040"])
msg, _ = b2.ask(conv, menu)
check("'request too large' error: trimmed and retried on the SAME model", msg.content == "ok" and b2.model == S.MODEL)
b3, _ = brain_with(["Error code: 413 - Request too large"] * 2)
try:
    b3.ask(conv, menu); ok = False
except H.RequestTooLarge:
    ok = b3.model == S.MODEL
check("still too large: a clear message, no switch to the smaller model", ok)

print(f"\nHARNESS TEST SUMMARY: {sum(results)} passed, {len(results) - sum(results)} failed")
