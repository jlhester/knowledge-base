"""Finding what's already saved by its link, including links it used to have and things merged into it."""
import re
from . import fetch

TABLE = {"item": "works", "org": "organizations", "source": "sources"}
KEY = r"rtrim(regexp_replace(url, '^https?://(www\.)?', ''), '/')"

def key(url): return re.sub(r"^https?://(www\.)?", "", url).rstrip("/")

def key_for(what, url):
    if what == "item": return key(fetch.canonical(url))
    from .tracked import tidy_url
    return key(tidy_url(url))

def find(c, what, url):
    """The id of the item, organization or source with this link, now or in the past."""
    if not url: return None
    k = key_for(what, url)
    r = c.execute(f"SELECT id FROM {TABLE[what]} WHERE {KEY} = %s ORDER BY id LIMIT 1", (k,)).fetchone() or c.execute("SELECT id FROM old_urls WHERE what = %s AND key = %s", (what, k)).fetchone()
    return r and r["id"]

def everywhere(c, url):
    """What this link is already saved as: [(what, row)]. A dropped item doesn't count if it's tracked as something else."""
    out = [(w, c.execute(f"SELECT * FROM {TABLE[w]} WHERE id = %s", (i,)).fetchone()) for w in ("org", "source", "item") if (i := find(c, w, url))]
    return [x for x in out if x[0] != "item" or x[1]["status"] != "dropped" or len(out) == 1]

def moved(c, what, id_, old, new):
    """Remember the old link, so adding it again finds the same thing."""
    if new: c.execute("DELETE FROM old_urls WHERE what = %s AND key = %s", (what, key(new)))
    if old and (not new or key(old) != key(new)): c.execute("INSERT INTO old_urls(what, key, id) VALUES (%s, %s, %s) ON CONFLICT (what, key) DO UPDATE SET id = excluded.id", (what, key(old), id_))

def current(c, what, id_):
    """The id to use now, if this one was merged into another."""
    r = c.execute("SELECT new_id FROM merged WHERE what = %s AND old_id = %s", (what, id_)).fetchone()
    return r["new_id"] if r else id_

def forget(c, what, id_):
    c.execute("DELETE FROM old_urls WHERE what = %s AND id = %s", (what, id_)); c.execute("DELETE FROM merged WHERE what = %s AND new_id = %s", (what, id_))

NORM = r"btrim(regexp_replace(lower({}), '[^[:alnum:]]+', ' ', 'g'))"
def lookalikes(c, ids):
    """{id: [items with the same title]}, apart from pairs you've said are different."""
    out = {}
    for r in c.execute(f"""SELECT a.id a, b.id, b.title, b.status, b.url FROM works a JOIN works b ON b.id <> a.id AND {NORM.format('a.title')} = {NORM.format('b.title')}
        WHERE a.id = ANY(%s) AND length({NORM.format('a.title')}) >= 8 AND a.status NOT IN ('dropped','set-aside') AND b.status NOT IN ('dropped','set-aside')
        AND NOT EXISTS (SELECT 1 FROM not_same n WHERE n.a = least(a.id, b.id) AND n.b = greatest(a.id, b.id)) ORDER BY b.id""", (list(ids),)): out.setdefault(r["a"], []).append(r)
    return out

def different(c, id_):
    """This item isn't the same as the ones it's currently matched with."""
    for r in lookalikes(c, [id_]).get(id_, []): c.execute("INSERT INTO not_same VALUES (%s, %s) ON CONFLICT DO NOTHING", (min(id_, r["id"]), max(id_, r["id"])))
