"""Articles, videos and books: importing, describing, and everything you decide about them."""
import ipaddress, json, logging, re
from datetime import date
from urllib.parse import quote, urlsplit
import httpx
from . import authors, config, fetch, llm, sync, topics, vault as v

log = logging.getLogger("kb.works")
STATUSES = ("inbox", "to-read", "reading", "read", "dropped", "set-aside")
NOT_ARTICLES = [(r"(^|\.)(mail|calendar|meet|photos|accounts?)\.google\.com$|(^|\.)proton\.(me|com)$", "mail, calendar or photos"),
    (r"^docs\.google\.com$|airtable\.com$|^forms\.", "private document or form"), (r"^(www\.)?google\.com$", "search"),
    (r"doordash\.com$|amazon\.com$", "shopping or events"), (r"seriouseats|^cooking\.", "recipe"),
    (r"greenhouse\.io$|lever\.co$|jobs\.|gem\.com$", "job posting"), (r"linkedin\.com$|^x\.com$|^cal\.com$|admonymous|^dash\.", "account or social page")]

def not_article(url):
    s = urlsplit(url); h = s.hostname or ""
    if s.scheme not in ("http", "https") or "." not in h: return "not a web page"
    try: ipaddress.ip_address(h); return "home service"
    except ValueError: pass
    for why, sites in config.SET_ASIDE.items():
        if any(h == x or h.endswith("." + x) for x in sites): return why
    for pat, why in NOT_ARTICLES:
        if re.search(pat, h): return why
    if h.endswith("youtube.com") and s.path != "/watch": return "YouTube page, not a video"
    if re.search(r"/(dashboard|billing|login|signin|account|careers|jobs|apply)(/|$)", s.path): return "account or application page"
    if s.path in ("", "/") and not s.query: return "home page"
    return None

def slug(t):
    t = re.sub(r'[\\/:*?"<>|#^\[\]%]+', " ", t); return re.sub(r"\s+", " ", t).strip(" .")[:110].strip() or "Untitled"

def add(c, url, title="", status="inbox", triage=False):
    """Returns (id, whether it's new)."""
    u = fetch.canonical(url); r = c.execute("SELECT id, status FROM works WHERE url = %s", (u,)).fetchone()
    if r: return r["id"], False
    why = not_article(u) if triage else None
    r = c.execute("INSERT INTO works(kind, title, url, status, problem, position) VALUES (%s,%s,%s,%s,%s, CASE WHEN %s THEN (SELECT coalesce(max(position), 0) + 1 FROM works) END) RETURNING id",
        ("video" if "youtube.com/watch" in u else "article", title or u, u, "set-aside" if why else status, why, status == "to-read" and not why)).fetchone()
    return r["id"], True

def import_bookmarks(c, path):
    from collections import Counter
    out = Counter()
    def walk(n):
        for x in n.get("children", []):
            if x["type"] == "folder": walk(x); continue
            i, new = add(c, x["url"], re.sub(r"^\(\d+\)\s*", "", x["name"]), triage=True)
            out[c.execute("SELECT status FROM works WHERE id = %s", (i,)).fetchone()["status"] if new else "duplicate or already there"] += 1
    walk(json.loads(open(path).read())); return dict(out)

def who(c, p):
    """(names, whether the name is an organization standing in for an unnamed author)"""
    names = list(p.authors)
    if not names and p.head:
        names = llm.people(p.head, p.video)
    host = (urlsplit(p.url).hostname or "").removeprefix("www.")
    if not names and (o := authors.site_owner(c, host)): names = [o]
    org = not names and not p.video
    if p.video or not names: names = names + [p.publisher or ""]
    return [n for n in names if n and n != host], org

def process(tx, wid):
    """Fetch a page, describe it with the local model and store the result. The text itself is not kept."""
    with tx() as c: w = c.execute("SELECT * FROM works WHERE id = %s", (wid,)).fetchone(); allowed = topics.definitions(c)
    p = fetch.fetch(w["url"], w["title"] if w["title"] != w["url"] else ""); d = None
    if p.text:
        try: d = llm.describe("" if p.untitled else p.title, p.text, allowed)
        except httpx.TransportError: raise  # model unavailable: leave the item queued
        except Exception as e: p.problem = f"summary failed: {type(e).__name__}"
    title = d["title"] if d and p.untitled and d["title"] else p.title
    if " " in w["title"].strip() and not p.text: title = w["title"]  # a blocked page's title is often a placeholder
    pub = prec = None
    try: pub, prec = date.fromisoformat(p.date), "day"
    except ValueError:
        if re.fullmatch(r"(19|20)\d\d", p.date): pub, prec = date(int(p.date), 1, 1), "year"
    with tx() as c:
        src = None if not d else "the video's description" if p.video else "the start and end of a long text" if d["partial"] else "the full text"
        c.execute("""UPDATE works SET title=%s, publisher=%s, published=coalesce(%s, published), published_precision=coalesce(%s, published_precision), minutes=%s, summary=%s, summary_source=%s,
            search_terms=%s, scores=%s, proposed_topic=%s, problem=%s, processed_at=now() WHERE id=%s""",
            (title.replace("\0", ""), p.publisher or None, pub, prec, p.minutes or (max(1, round(p.words / 230)) if p.text else None), d and d["summary"], src, d["search_terms"] if d else [],
             json.dumps(d["scores"]) if d else None, (d["new_topics"] or [None])[0] if d else None, p.problem or None, wid))
        names, org = who(c, p)
        if names:
            authors.set_for(c, wid, names)
            if org: c.execute("UPDATE creators SET kind = 'organization' FROM work_creators WHERE creator_id = id AND work_id = %s", (wid,))
        if d:
            c.execute("DELETE FROM work_topics WHERE work_id = %s AND state = 'suggested'", (wid,)); state = c.execute("SELECT CASE WHEN status = 'inbox' THEN 'suggested' ELSE 'accepted' END s FROM works WHERE id = %s", (wid,)).fetchone()["s"]
            topics.assign(c, "work", wid, d["topics"], state)
        sync.index_work(c, wid)
    return p.problem or "ok"

def suggest_again(tx, wid):
    """Redo an item's topics from its saved summary, after the topics have changed."""
    with tx() as c: w = c.execute("SELECT * FROM works WHERE id = %s", (wid,)).fetchone(); allowed = topics.definitions(c)
    got, proposed, scores = llm.pick_topics(w["title"], w, allowed)
    with tx() as c:
        now = c.execute("SELECT status FROM works WHERE id = %s FOR UPDATE", (wid,)).fetchone()["status"]
        c.execute("UPDATE works SET scores = %s, proposed_topic = %s WHERE id = %s", (json.dumps(scores), (proposed or [None])[0], wid))
        if now != "inbox" and w["status"] == "inbox": return  # triaged in the meantime
        c.execute("DELETE FROM work_topics WHERE work_id = %s AND (state = 'suggested' OR %s)", (wid, now != "inbox"))
        topics.assign(c, "work", wid, got, "suggested" if now == "inbox" else "accepted")

def next_for_topics(c):
    r = c.execute("SELECT id FROM works WHERE scores IS NULL AND summary IS NOT NULL AND kind <> 'book' AND status IN ('inbox','read') ORDER BY status = 'inbox', id LIMIT 1").fetchone()
    return r and r["id"]

def next_unprocessed(c):
    r = c.execute("SELECT id FROM works WHERE processed_at IS NULL AND url IS NOT NULL AND kind <> 'book' AND status IN ('inbox','to-read','reading','read') ORDER BY status = 'inbox', id LIMIT 1").fetchone()
    return r and r["id"]

def place(c, ids, before=None, after=None):
    """Move to-read items next to another one, or to the top, and renumber the list."""
    q = [r["id"] for r in c.execute("SELECT id FROM works WHERE status = 'to-read' ORDER BY position NULLS LAST, id FOR UPDATE")]
    if not set(ids) <= set(q) or (before or after) in ids: raise ValueError("that item isn't in Up next any more, so reload the page")
    q = [i for i in q if i not in ids]; near = before or after
    if near and near not in q: raise ValueError("the list has changed, so reload the page")
    at = q.index(near) + (not before) if near else 0
    q[at:at] = ids
    c.execute("UPDATE works w SET position = x.n FROM unnest(%s::int[]) WITH ORDINALITY x(id, n) WHERE w.id = x.id", (q,))

def set_status(c, wid, status):
    if status not in STATUSES: raise ValueError(status)
    old = c.execute("SELECT status FROM works WHERE id = %s", (wid,)).fetchone()["status"]
    c.execute("""UPDATE works SET status = %(s)s, decided_at = now(),
        started = CASE WHEN %(s)s IN ('reading','read') THEN coalesce(started, current_date) ELSE started END,
        finished = CASE WHEN %(s)s = 'read' THEN coalesce(finished, current_date) WHEN %(s)s = 'reading' THEN NULL ELSE finished END WHERE id = %(i)s""", dict(s=status, i=wid))
    if status != "to-read": c.execute("UPDATE works SET position = NULL WHERE id = %s", (wid,))
    elif old != "to-read": c.execute("UPDATE works SET position = (SELECT coalesce(max(position), 0) + 1 FROM works) WHERE id = %s", (wid,))
    if status in ("to-read", "reading", "read") and old in ("inbox", "set-aside"):
        c.execute("UPDATE work_topics SET state = 'accepted' WHERE work_id = %s", (wid,))
    if status in ("to-read", "reading", "read", "inbox") and old == "set-aside": c.execute("UPDATE works SET problem = NULL WHERE id = %s", (wid,))
    sync.index_work(c, wid)

def note_for(c, wid): return c.execute("SELECT * FROM notes WHERE work_id = %s AND deleted_at IS NULL ORDER BY id LIMIT 1", (wid,)).fetchone()

def new_note(w):
    """(path without extension, starting text) for a library note."""
    body = f"---\nkb: {w['id']}\n" + (f"url: {w['url']}\n" if w["url"] else "") + f"---\n# {w['title']}\n\n"
    return f"library/{'books' if w['kind'] == 'book' else 'articles'}/{slug(w['title'])}", body

def obsidian(c, w):
    """Opens the note on whichever device you're using, creating it there if needed."""
    name = quote(v.VAULT.name)
    if n := note_for(c, w["id"]): return f"obsidian://open?vault={name}&file={quote(n['path'][:-3], safe='')}"
    path, body = new_note(w); return f"obsidian://new?vault={name}&file={quote(path, safe='')}&content={quote(body, safe='')}"

def create_note(c, w):
    if n := note_for(c, w["id"]): return v.VAULT / n["path"]
    path, body = new_note(w); p = v.VAULT / (path + ".md"); k = 2
    while p.exists(): p = v.VAULT / f"{path} ({k}).md"; k += 1
    v.write(p, body); sync.sync_note(c, p.relative_to(v.VAULT).as_posix()); return p
