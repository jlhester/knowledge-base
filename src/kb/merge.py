"""Combining two things that turn out to be the same. The one you keep wins; blanks are filled from the other."""
import shutil
from datetime import datetime
from . import links, sync

FILL = ("url", "subtitle", "isbn", "publisher", "published", "minutes", "rating", "summary")
ORDER = ("read", "reading", "to-read", "saved", "inbox", "set-aside", "dropped")

def backup_first():
    from . import service
    try:
        p = service.backup(); d = p.parent.parent / "merges"; d.mkdir(exist_ok=True); shutil.copy(p, d / f"{datetime.now():%Y-%m-%d-%H%M%S}.dump")
        for old in sorted(d.glob("*.dump"))[:-20]: old.unlink()
    except Exception as e: raise ValueError(f"the backup didn't work ({type(e).__name__}), so nothing was merged") from e

def pair(c, what, keep, gone, lock=""):
    if what not in links.TABLE or keep == gone: raise ValueError("pick two different things of the same sort")
    r = {x["id"]: x for x in c.execute(f"SELECT * FROM {links.TABLE[what]} WHERE id = ANY(%s) ORDER BY id {lock}", ([keep, gone],))}
    if len(r) != 2: raise ValueError("one of those no longer exists")
    return r[keep], r[gone]

def better(a, b):
    """Which of two items to suggest keeping: the one you've done more with, then the older one."""
    return min((a, b), key=lambda w: (ORDER.index(w["status"]) if "status" in w else 0, w["id"]))["id"]

def merge(c, what, keep, gone):
    k, g = pair(c, what, keep, gone, "FOR UPDATE")
    if what == "item": _items(c, k, g)
    else: _places(c, what, k, g)
    c.execute("UPDATE old_urls SET id = %s WHERE what = %s AND id = %s", (keep, what, gone)); c.execute("UPDATE merged SET new_id = %s WHERE what = %s AND new_id = %s", (keep, what, gone))
    c.execute(f"DELETE FROM {links.TABLE[what]} WHERE id = %s", (gone,)); c.execute("INSERT INTO merged VALUES (%s, %s, %s)", (what, gone, keep))
    if g["url"] and k["url"]: links.moved(c, what, keep, g["url"], None)
    if what == "item": sync.index_work(c, keep)

def _topics(c, what, k, g):
    c.execute(f"INSERT INTO {what}_topics SELECT %s, topic_id, state FROM {what}_topics WHERE {what}_id = %s ON CONFLICT ({what}_id, topic_id) DO UPDATE SET state = least({what}_topics.state, excluded.state)", (k["id"], g["id"]))

def _items(c, k, g):
    put = {f: g[f] for f in FILL if k[f] in (None, "") and g[f] not in (None, "")}
    if "published" in put: put["published_precision"] = g["published_precision"]
    if "summary" in put: put |= dict(summary_source=g["summary_source"], search_terms=k["search_terms"] or g["search_terms"], processed_at=g["processed_at"], problem=None)
    if k["status"] in ("reading", "read") and not k["started"]: put["started"] = g["started"]
    if k["status"] == "read" and not k["finished"]: put["finished"] = g["finished"]
    put["added"] = min(k["added"], g["added"]); put["edited"] = sorted(set(k["edited"]) | {f for f in g["edited"] if f in put}); i, j = k["id"], g["id"]
    c.execute("UPDATE works SET url = NULL, isbn = NULL WHERE id = %s", (j,))  # both must be unique
    c.execute(f"UPDATE works SET {', '.join(f + ' = %s' for f in put)} WHERE id = %s", (*put.values(), i))
    _topics(c, "work", k, g)
    if not c.execute("SELECT 1 FROM work_creators WHERE work_id = %s", (i,)).fetchone(): c.execute("UPDATE work_creators SET work_id = %s WHERE work_id = %s", (i, j))
    c.execute("UPDATE actions SET work_id = %s WHERE work_id = %s", (i, j)); c.execute("UPDATE notes SET work_id = %s WHERE work_id = %s", (i, j))
    c.execute("INSERT INTO mentions SELECT %s, note_id, position, heading, passage FROM mentions WHERE work_id = %s ON CONFLICT DO NOTHING", (i, j))
    c.execute("DELETE FROM mentions m USING notes n WHERE n.id = m.note_id AND m.work_id = %s AND n.work_id = %s", (i, i))  # its own notes don't count

def _places(c, what, k, g):
    put = {f: g[f] for f in ("url", "note", *(("org_id",) if what == "source" else ())) if not k[f] and g[f]}; put["added"] = min(k["added"], g["added"])
    c.execute(f"UPDATE {links.TABLE[what]} SET {', '.join(f + ' = %s' for f in put)} WHERE id = %s", (*put.values(), k["id"])); _topics(c, what, k, g)
    if what == "org":
        for t in ("sources", "actions"): c.execute(f"UPDATE {t} SET org_id = %s WHERE org_id = %s", (k["id"], g["id"]))
