"""Background work: watch the vault, describe queued links, back up once a day."""
import gzip, json, logging, os, subprocess, threading, time
from datetime import date
import httpx, psycopg
from watchfiles import watch
from . import sync, vault as v, works
from .config import DATA
from .db import dsn, tx

log = logging.getLogger("kb.service"); stop = threading.Event()
DB = DATA / "backups/db"

_syncing = threading.Lock()

def run_sync(force=False):
    with _syncing:
        n, gone = sync.sync_all(tx, force); e = sync.embed_pending(tx)
    if n or gone or e: log.info("synced %d notes, %d gone, %d passages embedded", n, gone, e)
    return n, gone, e

def watcher():
    for ch in watch(v.lib(), recursive=True, stop_event=stop, debounce=3000, step=500, yield_on_timeout=True, rust_timeout=600_000):
        if ch and not any(sync.indexed(os.path.relpath(p, v.VAULT)) for _, p in ch): continue
        run_sync()  # unchanged notes are skipped by hash; also runs on the 10-minute timeout

def describer():
    while not stop.is_set():
        with tx() as c: again = works.next_for_topics(c); i = again or works.next_unprocessed(c)
        if i is None: stop.wait(5); continue
        if again:
            try: works.suggest_again(tx, i); continue
            except httpx.TransportError as e: log.warning("local model unavailable, retrying in a minute: %s", e); stop.wait(60); continue
            except Exception:
                log.exception("topics for item %d failed", i)
                with tx() as c: c.execute("UPDATE works SET scores = '{}' WHERE id = %s", (i,))
                continue
        try: t = time.time(); r = works.process(tx, i); log.info("item %d: %s (%.0fs)", i, r, time.time() - t); sync.embed_pending(tx)
        except httpx.TransportError as e: log.warning("local model unavailable, retrying in a minute: %s", e); stop.wait(60)
        except Exception as e:
            log.exception("item %d failed", i)
            with tx() as c: c.execute("UPDATE works SET problem = %s, processed_at = now() WHERE id = %s", (f"could not process: {type(e).__name__}", i))

def backup():
    """A full database dump, plus a plain-text copy of what only the database knows."""
    DB.mkdir(parents=True, exist_ok=True); d = date.today().isoformat()
    if "KB_DSN" in os.environ:  # in a container, or with your own Postgres. The password goes in the environment, not the command line.
        i = psycopg.conninfo.conninfo_to_dict(dsn()); pw = i.pop("password", ""); cmd = ["pg_dump", "-Fc", "-d", psycopg.conninfo.make_conninfo(**i)]; env = os.environ | {"PGPASSWORD": pw}
    else: cmd = ["docker", "exec", "knowledge-base-db", "pg_dump", "-U", "kb", "-Fc", "kb"]; env = None
    r = subprocess.run(cmd, capture_output=True, check=True, timeout=600, env=env)
    if len(r.stdout) < 1000: raise RuntimeError("database dump is suspiciously small")
    tmp = DB / f".{d}.tmp"; tmp.write_bytes(r.stdout); os.replace(tmp, DB / f"{d}.dump")
    with tx() as c:
        rows = c.execute("""SELECT w.*, (SELECT array_agg(name ORDER BY position) FROM work_creators JOIN creators ON id = creator_id WHERE work_id = w.id) authors,
            (SELECT array_agg(path || CASE state WHEN 'suggested' THEN ' (suggested)' ELSE '' END) FROM work_topics JOIN topics ON id = topic_id WHERE work_id = w.id) topics FROM works w ORDER BY id""").fetchall()
        notes = c.execute("SELECT n.id, n.path, n.status, array_agg(t.path) topics FROM notes n JOIN note_topics ON note_id = n.id JOIN topics t ON t.id = topic_id GROUP BY n.id").fetchall()
        orgs, srcs = (c.execute(f"SELECT p.*, (SELECT array_agg(path) FROM {w}_topics JOIN topics ON id = topic_id WHERE {w}_id = p.id) topics FROM {t} p ORDER BY id").fetchall() for w, t in (("org", "organizations"), ("source", "sources")))
        acts = c.execute("SELECT * FROM actions ORDER BY id").fetchall()
        tops = c.execute("SELECT path, definition FROM topics ORDER BY position").fetchall(); al = c.execute("SELECT name, alias FROM creator_aliases JOIN creators ON id = creator_id").fetchall()
    with gzip.open(DB / f"{d}.json.gz", "wt") as f: json.dump(dict(actions=acts, organizations=orgs, sources=srcs, works=rows, note_topics=notes, topics=tops, aliases=al), f, default=str, ensure_ascii=False, indent=1)
    for suf in (".dump", ".json.gz"):
        for old in sorted(DB.glob("*" + suf))[:-14]: old.unlink()
    return DB / f"{d}.dump"

def backups():
    while not stop.is_set():
        if not (DB / f"{date.today()}.dump").exists():
            try: log.info("backed up to %s", backup())
            except Exception: log.exception("backup failed")
        stop.wait(1800)

def forever(fn):
    while not stop.is_set():
        try: fn(); return
        except Exception: log.exception("%s stopped, restarting in 30s", fn.__name__); stop.wait(30)

def start():
    stop.clear(); ts = [threading.Thread(target=forever, args=(f,), name=f.__name__, daemon=True) for f in (watcher, describer, backups)]
    def first(): forever(run_sync)
    ts.append(threading.Thread(target=first, daemon=True)); [t.start() for t in ts]
