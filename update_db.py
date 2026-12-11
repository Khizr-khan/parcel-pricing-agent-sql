"""Update the database to the latest code: new columns/tables (migrations.sql) + calculations (functions.sql).
Keeps all data and saved contract versions.
Usage:  python update_db.py
"""
import os, sys
import psycopg
from dotenv import load_dotenv

HERE = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(HERE, ".env"))
url = os.environ.get("DATABASE_URL")
if not url:
    sys.exit("DATABASE_URL not found in .env")
with psycopg.connect(url, autocommit=True) as con:
    con.execute(open(os.path.join(HERE, "migrations.sql"), encoding="utf-8").read())   # add new columns/tables, keep data
    con.execute(open(os.path.join(HERE, "functions.sql"), encoding="utf-8").read())
    n = con.execute("SELECT count(*) FROM pg_proc WHERE proname IN "
                    "('derive_shipments','price_packages','pnl','revenue','dilution','cell_stats','stats')").fetchone()[0]
    v = con.execute("SELECT count(*) FROM contracts").fetchone()[0]
print(f"functions updated ({n} in place); data untouched ({v} saved contract versions kept)")
