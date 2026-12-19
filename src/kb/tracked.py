"""Organizations you're interested in, and sources worth following: blogs, podcasts, channels. A source can belong to an organization."""
import re
from urllib.parse import urlsplit
from . import links, topics as T

KINDS = {"blog": "Blog or newsletter", "podcast": "Podcast", "youtube": "YouTube channel", "other": "Other"}
TABLE = {"org": "organizations", "source": "sources"}
NOUN = {"org": "organization", "source": "source"}

def guess(url):
    h = (urlsplit(url).hostname or "").removeprefix("www.")
    if h.endswith("youtube.com"): return "youtube"
    return "podcast" if re.search(r"podcast|spotify\.com$|overcast\.fm$", url.split("?")[0]) or h.startswith("podcasts.") else "blog"

def tidy_url(url):
    """Without tracking or a trailing slash, so the same page isn't added twice."""
    url = str(url or "").strip()
    if not url: return None
    s = urlsplit(url if "://" in url else "https://" + url)
    if s.scheme not in ("http", "https") or "." not in (s.hostname or ""): raise ValueError("that doesn't look like a web address")
    return f"{s.scheme}://{s.netloc.lower()}{s.path.rstrip('/')}"

def get(c, what, id_):
    r = c.execute(f"SELECT * FROM {TABLE[what]} WHERE id = %s", (id_,)).fetchone()
    if not r: raise ValueError(f"no such {NOUN[what]}")
    return r

def save(c, what, f, id_=None):
    """Add one, or change the fields given."""
    old = get(c, what, id_) if id_ else {}; new = {}
    if "name" in f or not id_: new["name"] = " ".join(str(f.get("name") or "").split())[:200]
    if "url" in f or not id_: new["url"] = tidy_url(f.get("url"))
    if "note" in f: new["note"] = str(f["note"] or "").strip()[:4000] or None
    if what == "source":
        if not id_ or "kind" in f: new["kind"] = f.get("kind") or guess(new.get("url") or "")
        if new.get("kind", "other") not in KINDS: raise ValueError("no such type of source")
        if "org" in f: new["org_id"] = get(c, "org", int(f["org"]))["id"] if f["org"] else None
        if "url" in new and not new["url"]: raise ValueError("a source needs a link")
    if "name" in new and not new["name"]: raise ValueError(f"give the {NOUN[what]} a name")
    if new.get("url") and (i := links.find(c, what, new["url"])) and i != id_: raise ValueError(f"that link is already saved as {get(c, what, i)['name']}")
    if id_ and "url" in new and new["url"] != old["url"]: links.moved(c, what, id_, old["url"], new["url"])
    if not id_: return c.execute(f"INSERT INTO {TABLE[what]}({', '.join(new)}) VALUES ({', '.join(['%s'] * len(new))}) RETURNING id", list(new.values())).fetchone()["id"]
    if new: c.execute(f"UPDATE {TABLE[what]} SET {', '.join(k + ' = %s' for k in new)} WHERE id = %s", (*new.values(), id_))
    return old["id"]

def delete(c, what, id_):
    """Linked sources, actions and saved items are kept."""
    get(c, what, id_); c.execute(f"DELETE FROM {TABLE[what]} WHERE id = %s", (id_,)); links.forget(c, what, id_)

def named(c, what, name): return c.execute(f"SELECT * FROM {TABLE[what]} WHERE lower(name) = lower(%s) ORDER BY id LIMIT 1", (str(name or "").strip(),)).fetchone()

def put(c, what, f):
    """(id, whether it's new). Uses the one already there with the same link or name."""
    i = links.find(c, what, f.get("url")) or ((n := named(c, what, f.get("name"))) and n["id"])
    return (i, False) if i else (save(c, what, f), True)

def listed(c, what, topic=None, kind=None, org=None):
    extra = ", o.name org" if what == "source" else ", (SELECT count(*) FROM sources WHERE org_id = p.id) sources"
    return c.execute(f"""SELECT p.*, (SELECT json_agg(json_build_object('path', t.path, 'state', state) ORDER BY t.path) FROM {what}_topics JOIN topics t ON t.id = topic_id WHERE {what}_id = p.id) topics{extra}
        FROM {TABLE[what]} p {"LEFT JOIN organizations o ON o.id = p.org_id" if what == "source" else ""}
        WHERE (%(t)s::text IS NULL OR EXISTS (SELECT 1 FROM {what}_topics x JOIN topics t ON t.id = x.topic_id WHERE x.{what}_id = p.id AND (t.path = %(t)s OR starts_with(t.path, %(t)s || '/'))))
        {"AND (%(k)s::text IS NULL OR p.kind = %(k)s) AND (%(o)s::int IS NULL OR p.org_id = %(o)s)" if what == "source" else ""} ORDER BY lower(p.name)""", dict(t=topic, k=kind, o=org)).fetchall()

def items(c, places):
    """Ids of saved items from these places: pages under their link, or by someone with the same name."""
    out = set()
    for p in places:
        s = urlsplit(p["url"] or ""); host = (s.hostname or "").removeprefix("www."); path = s.path.rstrip("/")
        out |= {r["id"] for r in c.execute("""SELECT w.id FROM works w, LATERAL (SELECT regexp_replace(substring(w.url from '://([^/:?#]+)'), '^www\\.', '') h, coalesce(substring(w.url from '://[^/]+([^?#]*)'), '') p) u
            WHERE w.status NOT IN ('dropped','set-aside') AND (%(h)s <> '' AND (u.h = %(h)s AND (%(p)s = '' OR u.p = %(p)s OR starts_with(u.p, %(p)s || '/')) OR %(p)s = '' AND right(u.h, length(%(h)s) + 1) = '.' || %(h)s)
              OR EXISTS (SELECT 1 FROM work_creators JOIN creators cr ON cr.id = creator_id WHERE work_id = w.id AND lower(cr.name) = lower(%(n)s)))""", dict(h=host, p=path, n=p["name"]))}
    return list(out)
