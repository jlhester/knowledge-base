"""Articles, videos and books: importing, describing, and everything you decide about them."""
import ipaddress, json, logging, re
from datetime import date
from urllib.parse import quote, urlsplit
import httpx
from . import authors, config, fetch, links, llm, sync, topics, vault as v

log = logging.getLogger("kb.works")
KINDS = ("article", "paper", "video", "book", "action")
STATUSES = ("inbox", "to-read", "reading", "read", "saved", "dropped", "set-aside")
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

def natural_kind(u): return "video" if "youtube.com/watch" in (u or "") else "paper" if fetch.PAPERS.match(u or "") else "article"

def add(c, url, title="", status="inbox", triage=False):
    """Returns (id, whether it's new)."""
    if i := links.find(c, "item", url): return i, False
    u = fetch.canonical(url)
    why = not_article(u) if triage else None
    r = c.execute("INSERT INTO works(kind, title, url, status, problem) VALUES (%s,%s,%s,%s,%s) RETURNING id",
        (natural_kind(u), title or u, u, "set-aside" if why else status, why)).fetchone()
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
        new = dict(title=title.replace("\0", ""), publisher=p.publisher or None, minutes=p.minutes or (max(1, round(p.words / 230)) if p.text else None), summary=d and d["summary"], summary_source=src,
            search_terms=d["search_terms"] if d else [], scores=json.dumps(d["scores"]) if d else None, proposed_topic=(d["new_topics"] or [None])[0] if d else None, problem=p.problem or None)
        if pub: new |= dict(published=pub, published_precision=prec)
        if p.paper and w["kind"] == "article": new["kind"] = "paper"
        kept = set(c.execute("SELECT edited FROM works WHERE id = %s FOR UPDATE", (wid,)).fetchone()["edited"])
        if "published" in kept: kept.add("published_precision")
        if "summary" in kept: kept.add("summary_source")
        new = {k: x for k, x in new.items() if k not in kept}
        c.execute(f"UPDATE works SET {', '.join(k + ' = %s' for k in new)}, processed_at = now() WHERE id = %s", (*new.values(), wid))
        names, org = ([], False) if "authors" in kept else who(c, p)
        if names:
            authors.set_for(c, wid, names)
            if org: c.execute("UPDATE creators SET kind = 'organization' FROM work_creators WHERE creator_id = id AND work_id = %s", (wid,))
        if d and "topics" not in kept:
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
    r = c.execute("SELECT id FROM works WHERE processed_at IS NULL AND url IS NOT NULL AND kind <> 'book' AND status IN ('inbox','to-read','reading','read','saved') ORDER BY status = 'inbox', id LIMIT 1").fetchone()
    return r and r["id"]

def place(c, ids, before=None, after=None, end=False):
    """Put to-read items in Up next, or move them: next to another one, at the top, or at the end. Then renumber the list."""
    rows = c.execute("SELECT id, position FROM works WHERE status = 'to-read' ORDER BY position NULLS LAST, id FOR UPDATE").fetchall()
    if not set(ids) <= {r["id"] for r in rows} or (before or after) in ids: raise ValueError("that item isn't on your reading list any more, so reload the page")
    q = [r["id"] for r in rows if r["position"] is not None and r["id"] not in ids]; near = before or after
    if near and near not in q: raise ValueError("the list has changed, so reload the page")
    at = q.index(near) + (not before) if near else len(q) if end else 0
    q[at:at] = ids
    c.execute("UPDATE works w SET position = x.n FROM unnest(%s::int[]) WITH ORDINALITY x(id, n) WHERE w.id = x.id", (q,))

def to_action(c, wid):
    """Something to do rather than read, so it leaves every reading list."""
    set_status(c, wid, "saved"); c.execute("UPDATE works SET kind = 'action' WHERE id = %s", (wid,))

def set_status(c, wid, status):
    """An action that gets any other status stops being an action."""
    if status not in STATUSES: raise ValueError(status)
    w = c.execute("SELECT status, kind, url FROM works WHERE id = %s", (wid,)).fetchone(); old = w["status"]
    if w["kind"] == "action" and status != "saved": c.execute("UPDATE works SET kind = %s WHERE id = %s", (natural_kind(w["url"]), wid))
    c.execute("""UPDATE works SET status = %(s)s, decided_at = now(),
        started = CASE WHEN %(s)s IN ('reading','read') THEN coalesce(started, current_date) ELSE started END,
        finished = CASE WHEN %(s)s = 'read' THEN coalesce(finished, current_date) WHEN %(s)s = 'reading' THEN NULL ELSE finished END WHERE id = %(i)s""", dict(s=status, i=wid))
    if status != "to-read": c.execute("UPDATE works SET position = NULL WHERE id = %s", (wid,))
    if status in ("to-read", "reading", "read", "saved") and old in ("inbox", "set-aside"):
        c.execute("UPDATE work_topics SET state = 'accepted' WHERE work_id = %s", (wid,))
    if status in ("to-read", "reading", "read", "saved", "inbox") and old == "set-aside": c.execute("UPDATE works SET problem = NULL WHERE id = %s", (wid,))
    sync.index_work(c, wid)

EDITABLE = ("title", "subtitle", "url", "kind", "status", "rating", "publisher", "isbn", "minutes", "published", "added", "started", "finished", "authors", "topics", "summary", "search_terms")

def _day(k, x):
    try: return date.fromisoformat(x)
    except ValueError: raise ValueError(f"write the {k} date as 2026-12-18") from None

def _number(k, x, lo, hi):
    if not x.isdigit() or not lo <= int(x) <= hi: raise ValueError(f"{k} must be a number from {lo} to {hi}")
    return int(x)

def edit(c, wid, new):
    """Change any of an item's details. Values are text, or lists for authors, topics and search terms. Empty clears a field."""
    w = c.execute("SELECT * FROM works WHERE id = %s FOR UPDATE", (wid,)).fetchone()
    if not w: raise ValueError("no such item")
    if bad := set(new) - set(EDITABLE): raise ValueError(f"can't set {', '.join(sorted(bad))}; the fields are {', '.join(EDITABLE)}")
    new = {k: [y.strip() for y in x if y.strip()] if isinstance(x, (list, tuple)) else re.sub(r"\r\n?", "\n", x).strip() for k, x in new.items()}; put, done = {}, []
    if new.get("status") == "saved" and w["kind"] != "action": raise ValueError("to make it something to do, set its kind to action")
    if new.get("kind") == "action" and w["kind"] != "action":
        from . import actions
        new.pop("status", None); new.pop("kind"); done.append("kind"); to_action(c, wid)
        if not actions.listed(c, work_id=wid): actions.add(c, new.get("title") or w["title"], "other", "", wid)
    elif w["kind"] == "action" and new.get("kind", "action") != "action" and new.get("status", "saved") == "saved": new["status"] = "to-read"
    if new.get("status", w["status"]) != w["status"]: set_status(c, wid, new["status"])  # first, so dates given here win over the ones it sets
    for k, x in new.items():
        if k == "status": continue
        if k == "authors":
            if x != [r["name"] for r in c.execute("SELECT name FROM work_creators JOIN creators ON id = creator_id WHERE work_id = %s ORDER BY position", (wid,))]: authors.set_for(c, wid, x); done.append(k)
            continue
        if k == "topics":
            if set(x) != {r["path"] for r in c.execute("SELECT path FROM work_topics JOIN topics ON id = topic_id WHERE work_id = %s", (wid,))}: done.append(k)
            topics.replace(c, "work", wid, x); continue
        if k == "published":
            if x == (str(w[k])[:4 if w["published_precision"] == "year" else 10] if w[k] else ""): continue
            year = re.fullmatch(r"\d{4}", x)
            if x and not year and not re.fullmatch(r"\d{4}-\d\d-\d\d", x): raise ValueError("write the published date as 2026-12-18, or just 2026")
            put |= dict(published=_day(k, x + "-01-01" if year else x) if x else None, published_precision=("year" if year else "day") if x else None); done.append(k); continue
        if k in ("title", "kind", "added") and not x: raise ValueError(f"{k} can't be empty")
        if k == "kind" and x not in KINDS: raise ValueError(f"kind must be one of {', '.join(KINDS)}")
        if k in ("added", "started", "finished"): x = _day(k, x) if x else None
        elif k == "rating": x = _number(k, x, 1, 5) if x else None
        elif k == "minutes": x = _number(k, x, 1, 100000) if x else None
        elif k == "url":
            if x and not x.startswith(("http://", "https://")): raise ValueError("the link must start with http")
            if not x and w["kind"] != "book": raise ValueError("the link can't be empty")
            x = fetch.canonical(x) if x and x != w["url"] else x or None
            if x and x != w["url"]:
                if (n := links.find(c, "item", x)) and n != wid: r = c.execute("SELECT id, title FROM works WHERE id = %s", (n,)).fetchone(); raise ValueError(f"that link is already item {r['id']}, {r['title']}")
                if not w["summary"] and new.get("kind", w["kind"]) != "book": put |= dict(processed_at=None, problem=None)  # nothing read yet, so try the new page
        elif k == "isbn":
            x = re.sub(r"[\s-]", "", x) or None
            if x and (r := c.execute("SELECT id, title FROM works WHERE isbn = %s AND id <> %s", (x, wid)).fetchone()): raise ValueError(f"that ISBN is already item {r['id']}, {r['title']}")
        elif k != "search_terms": x = x or None
        if x != w[k]: put[k] = x; done.append(k)
    if "url" in put: links.moved(c, "item", wid, w["url"], put["url"])
    c.execute(f"UPDATE works SET {''.join(k + ' = %s, ' for k in put)} edited = ARRAY(SELECT DISTINCT unnest(edited || %s::text[])) WHERE id = %s", (*put.values(), done, wid))
    sync.index_work(c, wid)

def delete(c, wid):
    if n := note_for(c, wid): raise ValueError(f"it has a note ({n['path']}). Delete or move that in Obsidian first, or drop the item instead")
    if not c.execute("DELETE FROM works WHERE id = %s", (wid,)).rowcount: raise ValueError("no such item")
    links.forget(c, "item", wid)

NOTE_STATUSES = ("idea", "draft", "published")

def notes_for(c, wid): return c.execute("SELECT * FROM notes WHERE work_id = %s AND deleted_at IS NULL ORDER BY id", (wid,)).fetchall()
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
