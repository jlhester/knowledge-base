"""Deciding what a link is: something to read, something to do, an organization or a source. Each decision can be undone."""
import json, re
from urllib.parse import urlsplit
from . import actions as A, links, sync, topics as T, tracked as P, works as W

TO = {"keep": ("to-read", "To be read"), "next": ("to-read", "Up next"), "read": ("read", "Finished"), "drop": ("dropped", "Dropped"), "inbox": ("inbox", "Triage"),
    "action": (None, "Actions"), "org": (None, "Organizations"), "source": (None, "Sources")}
KEPT = ("status", "kind", "position", "decided_at", "started", "finished", "problem")
SHARED = r"(^|\.)(youtube\.com|github\.com|medium\.com|x\.com|twitter\.com|huggingface\.co|facebook\.com|instagram\.com)$"
GENERIC = {"home", "home page", "homepage", "about", "about us", "blog", "news", "research", "notes", "updates", "youtube", "substack", "welcome", "careers", "jobs", "team", "contact"}

def home_of(url, what="org"):
    """The site's home page. On shared sites that's the account's page; a source can be one section, such as /blog."""
    s = urlsplit(url); seg = [x for x in s.path.split("/") if x]; h = s.hostname or ""; base = f"{s.scheme}://{s.netloc.lower()}"
    if re.search(r"(^|\.)(spotify\.com|podcasts\.apple\.com)$", h): return base + s.path.rstrip("/")
    if re.search(SHARED, h): n = 2 if seg and seg[0] in ("c", "channel", "user", "in", "company") else 1; return "/".join([base, *seg[:n]])
    return "/".join([base, *seg]) if what == "source" and len(seg) == 1 else base

def name_of(title, url, publisher=None):
    """A guess at whose site this is, from its page title."""
    host = (urlsplit(url).hostname or "").removeprefix("www."); home = not urlsplit(url).path.strip("/")
    parts = [p.strip() for p in re.split(r"\s+[|–—·:-]\s+|:\s+|\s*\|\s*", title or "") if p.strip() and p.strip().lower() not in GENERIC and not p.startswith("http")]
    if publisher and "." not in publisher and publisher.lower() not in GENERIC and not home: return publisher
    if not parts or (len(parts) == 1 and not home and parts[0] == (title or "").strip()): return publisher or (parts[0] if parts and re.search(SHARED, host) else host)
    return min(parts, key=len) if home else parts[-1]

def action_kind(title, url):
    t = f"{title} {url}".lower()
    if re.search(r"fellow|apply|applica|\bjobs?\b|career|grant|bootcamp|residen|intern(ship)?\b|greenhouse|lever\.co|programme?\b", t): return "apply"
    return "build" if re.search(r"project|proposal|challenge|hackathon|sprint|\bbuild", t) else "other"

def draft(c, what, w):
    """What the short form starts with, for an item or a link that isn't saved yet."""
    url, title = w.get("url") or "", w.get("title") or ""; d = dict(id=w.get("id"), title=title, url=url)
    if what == "action":
        host = links.key(url).split("/")[0]
        d |= dict(what=title if title != url else "", kind=action_kind(title, url), existing=w.get("id") and c.execute(f"SELECT * FROM actions a WHERE work_id = %s AND {A.OPEN} ORDER BY id LIMIT 1", (w["id"],)).fetchone(),
            org=next((o["id"] for o in c.execute("SELECT id, url FROM organizations WHERE url IS NOT NULL") if host and (host == (h := links.key(o["url"]).split("/")[0]) or host.endswith("." + h))), None))
    elif url:
        home = home_of(url, what); name = name_of(title, url, w.get("publisher")); i = links.find(c, what, home)
        d |= dict(name=name, home=home, kind=P.guess(home), existing=(i and P.get(c, what, i)) or P.named(c, what, name))
    return d

def fields(f, k):
    """One link's part of the short form. Its fields end in the item's number."""
    return {x.rpartition("-")[0]: f[x] for x in f if x.endswith(f"-{k}")}

def do_action(c, i, f, made):
    w = c.execute("SELECT title, url FROM works WHERE id = %s", (i,)).fetchone()
    if not c.execute(f"SELECT 1 FROM actions a WHERE work_id = %s AND {A.OPEN}", (i,)).fetchone():
        org = P.get(c, "org", int(f["org"]))["id"] if f.get("org") else None
        made["actions"].append(A.add(c, f.get("what") or w["title"], f.get("kind") or action_kind(w["title"], w["url"] or ""), f.get("due", ""), i, f.get("note", ""), org))
    W.to_action(c, i)

def do_place(c, what, i, f, made):
    w = c.execute("SELECT * FROM works WHERE id = %s", (i,)).fetchone()
    if not f: d = draft(c, what, w); f = dict(name=d.get("name"), url=d.get("home"))
    n, new = P.put(c, what, f)
    if new:
        made[what].append(n); T.assign(c, what, n, [r["path"] for r in c.execute("SELECT path FROM work_topics JOIN topics ON id = topic_id WHERE work_id = %s", (i,))])
    W.set_status(c, i, "dropped")  # the new entry replaces it

def snapshot(c, ids):
    rows = c.execute(f"SELECT id, title, {', '.join(KEPT)} FROM works WHERE id = ANY(%s) FOR UPDATE", (ids,)).fetchall()
    if len(rows) != len(set(ids)): raise ValueError("no such item")
    for r in rows: r["topics"] = [[t["topic_id"], t["state"]] for t in c.execute("SELECT topic_id, state FROM work_topics WHERE work_id = %s", (r["id"],))]
    return rows

def sort(c, ids, act, form=None):
    """Returns the number to undo it with."""
    ids = list(dict.fromkeys(ids))
    if act not in TO: raise ValueError("no such choice")
    if not ids: raise ValueError("select at least one item first")
    before = snapshot(c, ids); made = dict(actions=[], org=[], source=[]); status, label = TO[act]
    for i in ids:
        f = fields(form or {}, i)
        if act == "action": do_action(c, i, f, made)
        elif status: W.set_status(c, i, status)
        else: do_place(c, act, i, f, made)
    if act == "next": W.place(c, ids, end=True)
    after = {r["id"]: [r["status"], r["kind"]] for r in c.execute("SELECT id, status, kind FROM works WHERE id = ANY(%s)", (ids,))}
    t = before[0]["title"]; msg = (f"“{t[:60].rstrip()}{'…' if len(t) > 60 else ''}”" if len(ids) == 1 else f"{len(ids)} items") + (" dropped" if act == "drop" else f" moved to {label}")
    c.execute("DELETE FROM undos WHERE made < now() - interval '2 days'")
    return c.execute("INSERT INTO undos(message, state) VALUES (%s, %s) RETURNING id", (msg, json.dumps(dict(before=before, after=after, made=made), default=str))).fetchone()["id"]

def undo(c, n):
    r = c.execute("DELETE FROM undos WHERE id = %s RETURNING state", (n,)).fetchone()
    if not r: raise ValueError("that can't be undone any more")
    s = r["state"]; now = {str(x["id"]): [x["status"], x["kind"]] for x in c.execute("SELECT id, status, kind FROM works WHERE id = ANY(%s)", ([int(i) for i in s["after"]],))}
    if now != s["after"]: raise ValueError("it has changed since, so it can't be undone")
    c.execute("DELETE FROM actions WHERE id = ANY(%s)", (s["made"]["actions"],))
    for what in ("org", "source"):
        for i in s["made"][what]:
            if c.execute(f"SELECT 1 FROM {P.TABLE[what]} WHERE id = %s", (i,)).fetchone(): P.delete(c, what, i)
    for w in s["before"]:
        c.execute(f"UPDATE works SET {', '.join(k + ' = %s' for k in KEPT)} WHERE id = %s", (*(w[k] for k in KEPT), w["id"]))
        c.execute("DELETE FROM work_topics WHERE work_id = %s", (w["id"],))
        for t, st in w["topics"]: c.execute("INSERT INTO work_topics SELECT %s, id, %s FROM topics WHERE id = %s", (w["id"], st, t))
        sync.index_work(c, w["id"])
