"""Test the agent from Command Prompt, without the UI (nothing is saved to the database).
Usage:  python run.py "Pull the data for Acme and tell me which product has the lowest margin"
        python run.py --account ACME01 "Increase total revenue by 1% using OB/3P discounts"
"""
import os, sys
from dotenv import load_dotenv
import engine as E
import harness as H
from tools import Tools


def main():
    args = sys.argv[1:]
    account = None
    if len(args) >= 2 and args[0] == "--account":
        account, args = args[1], args[2:]
    if not args:
        print(__doc__); return
    load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))
    key = os.environ.get("GROQ_API_KEY")
    if not key:
        print("GROQ_API_KEY not found in .env"); return
    lines = []
    def log(s):
        print(s); lines.append(s)
    tools = Tools(None, None)
    if account:
        tools.load_account(account)
    answer, steps = H.run_turn(args[0], [], tools, H.Brain(key), log)
    log("\n=== ANSWER ===\n" + answer)
    if tools.account:
        p = tools.get_pnl()
        log(f"\n[check] {tools.account}: total revenue {p['Total revenue (total $)']['current']:,.2f} -> "
            f"{p['Total revenue (total $)']['proposed']:,.2f} ({p['total_revenue_change_pct']:+.2f}%)  (not saved)")
    print(f"log saved: {H.save_log(lines)}")


if __name__ == "__main__":
    main()
