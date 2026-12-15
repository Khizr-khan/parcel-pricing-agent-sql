Pricing Agent - SQL edition (independent demo; public FedEx 2026 Ground list rates, made-up accounts/contracts/costs)

All pricing and P&L calculations run in SQL (PostgreSQL). Python only sends queries and chooses which scenario to try.

Files
  schema.sql     tables
  functions.sql  SQL calculations: derive_shipments, price_packages, pnl, revenue, dilution, cell_stats, stats
  setup_db.py    one-time: creates tables + functions, loads rates/surcharges/costs, 5 accounts, contract v1 (WIPES data)
  migrations.sql adds new columns/tables to an existing database (safe to re-run)
  update_db.py   runs migrations.sql + functions.sql; keeps all data and saved versions (use after code updates)
  engine.py      database layer: load/save contract versions, run the SQL calculations
  tools.py       the agent's tools (they change Proposed in memory; only the Save button writes to the database)
  harness.py     the loop around the LLM (budget, limits enforcement, retries, logs)
  settings.py    model, budget, tool descriptions/costs, guardrails, system prompt
  app.py         UI: Shipments / Discounts / Surcharges / P&L, agent chat on every screen
  run.py         test one prompt from Command Prompt
  e2e_test.py    END-TO-END test: data, storage, every calculation vs an independent reference, tools, harness, UI
  reference.py   independent plain-Python implementation of the pricing rules (used by e2e_test.py)
  test_suite.py  31 graded tests (python test_suite.py easy|medium|hard)

Each account has a CURRENT contract (live, stored, versioned) and a PROPOSED contract: a scratch pad that is never stored
and always opens empty (0 = default: 0% discount, 0% reduction, no minimum, dim divisor 139, fuel 25%).
"Save as Current" makes Proposed the next Current version; Discard (or a browser refresh) empties it.
The agent can compare options as scenarios (Viewing dropdown); "Use as Proposed" copies one into Proposed.

==================== THE AGENT: LANGGRAPH ====================
harness.py runs the agent as a LangGraph graph. The LLM is called with ChatGroq (langchain-groq).

    START -> llm --(tool asked)--------> tools -> back to llm      (the loop)
              |---(text answer)--------> check_answer -> END
              |                               '--(breaks user limits, 1st time) -> back to llm
              '---(budget / call limit)--> final_answer -> END

  State (TurnState): messages, budget, llm_calls, steps, limits bookkeeping, answer.
  Nodes:  llm (one LLM call), tools (runs tools + budget/duplicate/stuck rules),
          check_answer (user limits, empty answer), final_answer (forced answer, never crashes).
  Edges:  after_llm() and after_check() decide where to go; tools -> llm is the loop.
  Read it in this order: build_graph() -> the nodes -> run_turn().

Test without Groq:  python harness_test.py   (24 checks; expected results in harness_expected.json)
