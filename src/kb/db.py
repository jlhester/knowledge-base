import os
from contextlib import contextmanager
from pathlib import Path
import psycopg
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool
from .config import DATA

_pool = None

def zone():
    """This machine's time zone, so the database's idea of "today" matches yours. Postgres containers run on UTC."""
    if z := os.environ.get("TZ"): return z
    return os.path.realpath("/etc/localtime").partition("zoneinfo/")[2] or "UTC"

def dsn():
    if d := os.environ.get("KB_DSN"): return d
    pw = next(l.split("=", 1)[1].strip() for l in (DATA / ".env").read_text().splitlines() if l.startswith("KB_DB_PASSWORD="))
    return f"host=127.0.0.1 port=5433 user=kb dbname=kb password={pw}"

@contextmanager
def tx():
    """One transaction: commits at the end, rolls back on error."""
    global _pool
    if _pool is None:
        _pool = ConnectionPool(dsn(), min_size=1, max_size=8, kwargs={"row_factory": dict_row, "options": f"-c timezone={zone()}"}, open=True)
    with _pool.connection() as c: yield c

def init():
    with tx() as c: c.execute((Path(__file__).parent / "schema.sql").read_text())

def close():
    global _pool
    if _pool: _pool.close(); _pool = None
