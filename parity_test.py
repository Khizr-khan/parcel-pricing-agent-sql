"""PARITY TEST: the LangGraph engine (harness_lg.py) must behave exactly like the original loop (harness.py).
No Groq calls: a scripted stand-in model plays the same conversation through both engines, then we compare
tool calls, tool results, budget, final draft and answer. Also checks ChatGroq retry rules and the message format.
Run:  python parity_test.py"""
import copy, json, os, time
from dotenv import load_dotenv
load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))
from openai.types.chat import ChatCompletionMessage
from openai.types.chat.chat_completion_message_tool_call import ChatCompletionMessageToolCall, Function
from langchain_core.messages import AIMessage
import engine as E, harness as H, harness_lg as LG, settings as S, tools as T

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
            return ChatCompletionMessage(role="assistant", content="", tool_calls=[ChatCompletionMessageToolCall(
                id=f"c{i}", type="function", function=Function(name=n, arguments=json.dumps(a)))
                for i, (n, a) in enumerate(calls)]), 10
        return ChatCompletionMessage(role="assistant", content="" if self.empty else self.answer), 10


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


def play(engine, spec):
    v1, meta = E.load_contract("ACME01", version=1)
    tools = T.Tools(None, None) if spec.get("start", "acme") is None else T.Tools("ACME01", v1, copy.deepcopy(v1), meta)
    brain = Fake(spec["script"], spec.get("stubborn", False), spec.get("empty", False))
    lines = []
    run = H.run_turn_sdk if engine == "sdk" else LG.run_turn
    answer, steps = run("test request", [{"role": "user", "content": "earlier"}, {"role": "assistant", "content": "ok"}],
                        tools, brain, lines.append)
    clean = [{k: s[k] for k in ("tool", "args", "result", "budget_left")} for s in steps]
    return answer, clean, tools.draft, tools.account


print("1. SAME CONVERSATION THROUGH BOTH ENGINES")
for name, spec in SCRIPTS.items():
    a = play("sdk", spec)
    b = play("langgraph", spec)
    same = a[1] == b[1] and a[2] == b[2] and a[3] == b[3] and a[0] == b[0]
    diff = "" if same else ("steps differ" if a[1] != b[1] else "draft differs" if a[2] != b[2] else
                            f"answers differ: {a[0][:60]!r} vs {b[0][:60]!r}")
    check(f"{name}: identical tool calls, results, budget, draft and answer", same,
          diff or f"{len(a[1])} tool calls, budget left {a[1][-1]['budget_left'] if a[1] else S.BUDGET}")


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
    b, seen, errs = LG.GroqBrain("not-a-real-key"), [], list(errors)
    b.log = lambda x: seen.append(("log", x))
    b._chat = lambda: FakeChat(errs, seen)
    return b, seen


real_sleep, LG.time.sleep = time.sleep, lambda s: None
try:
    b, seen = brain_with(["Error code: 429 - Rate limit reached ... Please try again in 1.5s"])
    msg, used = b.ask([], H.build_menu())
    check("per-minute rate limit: waits, retries on the SAME model", msg.content == "ok" and b.model == S.MODEL,
          next(x[1] for x in seen if x[0] == "log"))
    b, _ = brain_with(["Error code: 429 - Rate limit reached on tokens per day (TPD): Limit 200000"])
    try:
        b.ask([], None); ok = False
    except H.DailyLimit:
        ok = True
    check("daily limit: stops with a clear DailyLimit message (no endless waiting)", ok)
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
check("conversation order: system, user, assistant (2 tool calls), tool, tool", roles == ["system", "user", "assistant", "tool", "tool"], str(roles))
check("each tool result points to its tool call", tool_ids == [c["id"] for c in ai["tool_calls"]], str(tool_ids))
check("tool call inputs are sent as JSON text", json.loads(ai["tool_calls"][1]["function"]["arguments"]) == {"product": OB})
m = AIMessage(content="", tool_calls=[{"name": "get_pnl", "args": {}, "id": "a"}],
              invalid_tool_calls=[{"name": "get_stats", "args": "{bad json", "id": "b", "error": "x"}])
fixed = LG.as_ai_message(m)
check("a tool call with broken JSON is kept (inputs = {}) so the tool can refuse it", [c["name"] for c in fixed.tool_calls] == ["get_pnl", "get_stats"])

print(f"\nPARITY SUMMARY: {sum(results)} passed, {len(results) - sum(results)} failed")
