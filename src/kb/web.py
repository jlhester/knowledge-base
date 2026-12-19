import contextlib, os, re
from datetime import date
from pathlib import Path
from urllib.parse import quote, urlencode, urlsplit
import httpx
from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.middleware import Middleware
from starlette.responses import FileResponse, JSONResponse, PlainTextResponse, RedirectResponse
from starlette.routing import Route
from starlette.templating import Jinja2Templates
from markupsafe import Markup, escape
from . import actions as A, authors, config, fetch, links, merge as M, service, sorting as S, sync, topics as T, tracked as P, works as W
from .db import tx
from .search import search as run_search

tpl = Jinja2Templates(Path(__file__).parent / "templates")
tpl.env.filters["host"] = lambda u: (urlsplit(u or "").hostname or "").removeprefix("www.")
tpl.env.filters["safe_url"] = lambda u: u if (u or "").startswith(("http://", "https://")) else "#"
def day(d, precision=None): return str(d.year) if precision == "year" else f"{d:%b} {d.day}, {d.year}"
tpl.env.filters["day"] = day
SORTS = {"added-new": ("Newest added", "w.added DESC, w.id DESC"), "added-old": ("Oldest added", "w.added, w.id"),
    "published-new": ("Newest published", "w.published DESC NULLS LAST, w.id"), "published-old": ("Oldest published", "w.published NULLS LAST, w.id")}
def tree(topics):
    """Topics grouped for menus: (main topic, [(subtopic, its name under the main one)])."""
    out = {}
    for t in topics:
        p = t if isinstance(t, str) else t["path"]; top, _, rest = p.partition("/"); subs = out.setdefault(top, [])
        if rest: subs.append((p, rest.replace("/", " › ")))
    return list(out.items())
tpl.env.filters["tree"] = tree; tpl.env.filters["zip"] = zip
tpl.env.globals["kinds"] = W.KINDS; tpl.env.globals["reading_kinds"] = W.KINDS[:-1]; tpl.env.globals["sort_labels"] = dict(keep="To read", next="Up next", action="Action", org="Organization", source="Source", read="Already read", drop="Drop", inbox="Move to triage"); tpl.env.globals["action_kinds"] = A.KINDS; tpl.env.globals["action_states"] = A.STATUSES; tpl.env.globals["source_kinds"] = P.KINDS
tpl.env.globals["sorts"] = {k: n for k, (n, _) in SORTS.items()}
tpl.env.filters["q"] = lambda s: quote(s, safe="/")
def cite(text):
    """Escaped answer text with [n] linked to its source."""
    return Markup(re.sub(r"\[(\d+)\]", r'<a href="#s\1">[\1]</a>', str(escape(text))))
tpl.env.filters["cite"] = cite
PAGE = 40
CARD = """SELECT w.*, (SELECT json_agg(json_build_object('id', cr.id, 'name', cr.name) ORDER BY position) FROM work_creators JOIN creators cr ON cr.id = creator_id WHERE work_id = w.id) creators,
  (SELECT json_agg(json_build_object('path', t.path, 'state', state) ORDER BY t.path) FROM work_topics JOIN topics t ON t.id = topic_id WHERE work_id = w.id) topics,
  EXISTS (SELECT 1 FROM notes WHERE work_id = w.id AND deleted_at IS NULL) has_note FROM works w """
UNDER = "(t.path = %(topic)s OR starts_with(t.path, %(topic)s || '/'))"

class SameSite:
    """No logins here, so refuse unexpected hostnames and changes sent by other websites."""
    def __init__(self, app): self.app = app
    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            h = {k.decode(): x.decode("latin-1") for k, x in scope["headers"]}; host = h.get("host", ""); name = host.rsplit(":", 1)[0]
            ok = name in config.ALLOWED_HOSTS
            if ok and scope["method"] not in ("GET", "HEAD"): ok = urlsplit(h.get("origin", "")).netloc == host
            if not ok: return await PlainTextResponse("refused", 403)(scope, receive, send)
        await self.app(scope, receive, send)

def page(fn):
    async def run(req):
        form = await req.form() if req.method == "POST" else None
        def go():
            with tx() as c: return fn(req, c, form)
        try: r = await run_in_threadpool(go)
        except (T.TopicError, ValueError) as e: return PlainTextResponse(str(e), 400)
        if isinstance(r, tuple):
            name, ctx = r
            def inbox():
                with tx() as c: return c.execute("SELECT count(*) FILTER (WHERE status = 'inbox') n, count(*) FILTER (WHERE status = 'to-read' AND position IS NULL) tbr, (SELECT count(*) FROM actions WHERE status IN ('todo','doing')) acts, count(*) FILTER (WHERE status IN ('inbox','to-read','reading') AND processed_at IS NULL AND kind <> 'book') waiting FROM works").fetchone()
            def org_names():
                with tx() as c: return c.execute("SELECT id, name FROM organizations ORDER BY lower(name)").fetchall()
            def flash():
                if (d := req.query_params.get("undone")): return dict(message="Marked as different" if d == "2" else "Undone", id=None)
                if not (n := req.query_params.get("undo", "")).isdigit(): return None
                with tx() as c: r = c.execute("SELECT id, message FROM undos WHERE id = %s", (int(n),)).fetchone()
                q = [(k, x) for k, x in req.query_params.multi_items() if k != "undo"]
                return r and r | {"back": req.url.path + ("?" + urlencode(q) if q else "")}
            r = tpl.TemplateResponse(req, name, ctx | {"counts": await run_in_threadpool(inbox), "orgs": await run_in_threadpool(org_names), "flash": await run_in_threadpool(flash), "here": req.url.path})
            r.headers["cache-control"] = "no-store"  # so the back button shows the current list
        return r
    return run

def local(u, default="/"): u = str(u or default); return u if u.startswith("/") and not u.startswith(("//", "/\\")) else default
def back(form, default="/", **extra):
    b = local(form.get("back"), default)
    return RedirectResponse(b.rstrip("?&") + ("&" if "?" in b.rstrip("?&") else "?") + urlencode(extra) if extra else b, 303)
def all_topics(c): return [t["path"] for t in T.ordered(c)]

async def icon(req): return FileResponse(Path(__file__).parent / "static" / req.url.path[1:], headers={"cache-control": "max-age=86400"})

@page
def home(req, c, form):
    topic = req.query_params.get("topic") or None; kind = req.query_params.get("kind") or None
    f = f" AND (%(topic)s::text IS NULL OR EXISTS (SELECT 1 FROM work_topics x JOIN topics t ON t.id = x.topic_id WHERE x.work_id = w.id AND {UNDER})) AND (%(kind)s::text IS NULL OR w.kind = %(kind)s)"
    a = dict(topic=topic, kind=kind); sort = req.query_params.get("sort"); order = SORTS.get(sort, ("", "w.position"))[1]; edit = bool(req.query_params.get("edit")) and sort not in SORTS
    return "home.html", dict(due=A.listed(c, within=14), reading=c.execute(CARD + "WHERE status = 'reading'" + f + " ORDER BY started DESC NULLS LAST", a).fetchall(), topics=all_topics(c), topic=topic, kind=kind, sort=sort,
        next=c.execute(CARD + "WHERE status = 'to-read' AND w.position IS NOT NULL" + f + f" ORDER BY {order} LIMIT {1000 if edit else 100}", a).fetchall(), edit=edit, here_url="/?" + urlencode({k: x for k, x in dict(topic=topic, kind=kind, edit=1).items() if x}), list_url="/?" + urlencode({k: x for k, x in dict(topic=topic, kind=kind).items() if x}),
        done=c.execute(CARD + "WHERE status = 'read'" + f + " ORDER BY finished DESC NULLS LAST LIMIT 10", a).fetchall())

@page
def inbox(req, c, form):
    g = req.query_params; topic, host = g.get("topic") or None, g.get("site") or None; kind = g.get("kind") or None; q = " ".join(g.get("q", "").split())[:200]; tbr = req.url.path == "/to-read"; st = "to-read" if tbr else "read" if req.url.path == "/finished" else "set-aside" if g.get("show") == "set-aside" else "inbox"; n = max(0, int(g.get("page") or 0)); sort = g.get("sort") if g.get("sort") in SORTS else None
    H = "regexp_replace(substring(w.url from '://([^/:]+)'), '^www\\.', '')"
    wh = f"WHERE w.status = %(st)s AND (w.status <> 'to-read' OR w.position IS NULL) AND NOT EXISTS (SELECT 1 FROM unnest(%(words)s::text[]) x WHERE strpos(lower(w.title), x) = 0) AND (%(kind)s::text IS NULL OR w.kind = %(kind)s) AND (%(host)s::text IS NULL OR {H} = %(host)s) AND (%(topic)s::text IS NULL OR EXISTS (SELECT 1 FROM work_topics x JOIN topics t ON t.id = x.topic_id WHERE x.work_id = w.id AND {UNDER}))"
    a = dict(st=st, words=q.lower().split(), kind=kind, host=host, topic=topic, off=n * PAGE)
    again = lambda: c.execute(CARD + wh + f" ORDER BY {SORTS[sort][1] if sort else 'w.decided_at DESC NULLS LAST, w.id DESC' if tbr else 'w.finished DESC NULLS LAST, w.id DESC' if st == 'read' else 'w.processed_at IS NULL, w.id'} LIMIT {PAGE} OFFSET %(off)s", a).fetchall()
    items = again(); total = c.execute("SELECT count(*) n FROM works w " + wh, a).fetchone()["n"]
    if n and not items: n = max(0, (total - 1) // PAGE); a["off"] = n * PAGE; items = again()
    link = lambda **k: (req.url.path + "?" + urlencode({x: y for x, y in (dict(q=q, topic=topic, kind=kind, site=host, show=st if st == "set-aside" else None, sort=sort, page=n or None) | k).items() if y})).rstrip("?")
    return "inbox.html", dict(items=items, same=links.lookalikes(c, [w["id"] for w in items]), choices=CHOICES[st], total=total, st=st, q=q, kind=kind, sort=sort, topic=topic, site=host, topics=all_topics(c), prev=link(page=n - 1) if n else None, next=link(page=n + 1) if (n + 1) * PAGE < total else None, url=link(),
        sites=c.execute(f"SELECT {H} site, count(*) n FROM works w WHERE status = %s AND (status <> 'to-read' OR position IS NULL) GROUP BY 1 ORDER BY 2 DESC, 1", (st,)).fetchall())

@page
def triage(req, c, form):
    """Sort links into where they belong: the ticked ones, or the one whose own button was used."""
    if form.get("one"): act, _, i = str(form["one"]).partition(":"); ids = [int(i)]
    else: act = str(form.get("act")); ids = [int(x) for x in form.getlist("id")]
    return back(form, "/inbox", undo=S.sort(c, ids, act, form))

@page
def undo(req, c, form): S.undo(c, int(form["id"])); return back(form, undone=1)

@page
def sort_form(req, c, form):
    """A short form for each link that's becoming an action, an organization or a source."""
    g = req.query_params; what = g.get("as"); ids = list(dict.fromkeys(int(x) for x in g.getlist("id")))
    if what not in ("action", "org", "source"): raise ValueError("no such choice")
    if not ids: raise ValueError("select at least one item first")
    return "sort.html", dict(what=what, rows=[S.draft(c, what, one(c, i)) for i in ids], back_url=local(g.get("back"), "/inbox"), post="/triage")

@page
def not_same(req, c, form): links.different(c, int(form["id"])); return back(form, undone=2)

@page
def queue(req, c, form):
    i = int(form["id"]); act = form.get("act"); num = lambda k: int(form[k]) if form.get(k) else None
    if act == "add":
        if one(c, i)["status"] != "to-read": W.set_status(c, i, "to-read")
        W.place(c, [i], end=True)
    elif act == "remove": c.execute("UPDATE works SET position = NULL WHERE id = %s", (i,))
    elif act == "top" or num("before") or num("after"): W.place(c, [i], num("before"), num("after"))
    else: raise ValueError("nothing to do")
    return back(form)

CHOICES = {"inbox": ("keep", "action", "org", "source", "read", "drop"), "set-aside": ("inbox", "action", "org", "source", "drop"), "to-read": ("next", "action", "read", "drop"), "read": ("keep",)}

def one(c, i):
    w = c.execute(CARD + "WHERE w.id = %s", (i,)).fetchone()
    if not w: raise ValueError("no such item")
    return w

@page
def work(req, c, form):
    i = req.path_params["id"]
    if (to := links.current(c, "item", i)) != i: return RedirectResponse(f"/item/{to}", 303)
    w = one(c, i); frm = local(req.query_params.get("from"), ""); here = f"/item/{i}" + ("?" + urlencode({"from": frm}) if frm else "")
    return "work.html", dict(w=w, here_url=here, frm=frm, same=links.lookalikes(c, [i]).get(i), more_notes=W.notes_for(c, i)[1:], choices=("keep", "next", *CHOICES["inbox"][1:]) if w["status"] in ("inbox", "set-aside", "dropped") else ("action", "read", "drop") if w["status"] == "to-read" else (), actions=A.listed(c, work_id=w["id"]), note=W.note_for(c, w["id"]), obsidian=W.obsidian(c, w), topics=T.ordered(c), statuses=[x for x in W.STATUSES if x != "saved"], chosen={t["path"] for t in w["topics"] or []},
        mentions=c.execute("SELECT m.*, n.title, n.id nid FROM mentions m JOIN notes n ON n.id = note_id WHERE m.work_id = %s ORDER BY n.title, m.position", (w["id"],)).fetchall())

def picked(c, form):
    """Ticked topics, plus a new one if its name was typed in."""
    new = T.tidy(str(form.get("newtopic") or ""))
    if new: T.ensure(c, new)
    return list(dict.fromkeys([str(x) for x in form.getlist("topic")] + ([new] if new else [])))

@page
def work_save(req, c, form):
    i = req.path_params["id"]; here = f"/item/{i}" + (f"?{req.url.query}" if req.url.query else "")
    if "only_status" in form: one(c, i); W.set_status(c, i, str(form["only_status"])); return back(form, here)
    new = {k: str(form[k]) for k in W.EDITABLE if k in form and k != "topics"}
    if "set_topics" in form: new["topics"] = picked(c, form)
    if "authors" in new: new["authors"] = new["authors"].splitlines()
    if "search_terms" in new: new["search_terms"] = new["search_terms"].split(",")
    W.edit(c, i, new); return back(form, here)

@page
def work_delete(req, c, form): W.delete(c, req.path_params["id"]); return RedirectResponse("/", 303)

def save_link(c, q, form):
    """From the Add page: say so if it's already saved, ask for details if it isn't something to read, or save it."""
    what = str(form.get("as") or "keep"); there = links.everywhere(c, q) if q else []
    if what not in ("keep", "next", "action", "org", "source"): raise ValueError("no such choice")
    if there and not (form.get("anyway") and what not in [w for w, _ in there] and (what in ("org", "source") or "item" not in [w for w, _ in there])):
        return "already.html", dict(there=there, url=q, what=what, can=what in ("org", "source") and what not in [w for w, _ in there] or what not in ("org", "source") and "item" not in [w for w, _ in there], labels=S.TO)
    if what in ("action", "org", "source") and "save" not in form:
        w = dict(url=q)
        if q:
            try: p = fetch.fetch(q, ""); w |= dict(title=p.title, publisher=p.publisher)
            except Exception: pass  # the form can be filled in by hand
        return "sort.html", dict(what=what, rows=[S.draft(c, what, w)], back_url=f"/{P.TABLE[what]}" if what in P.TABLE else "/actions", post="/add")
    f = S.fields(form, "new")
    if what in P.TABLE:
        i, new = P.put(c, what, f); return RedirectResponse(f"/{P.NOUN[what]}/{i}", 303)
    if what == "action" and not q:
        A.add(c, f.get("what", ""), f.get("kind", ""), f.get("due", ""), None, f.get("note", ""), P.get(c, "org", int(f["org"]))["id"] if f.get("org") else None); return RedirectResponse("/actions", 303)
    i, _ = W.add(c, q, title=str(form.get("title") or "")); one(c, i)
    n = S.sort(c, [i], what, {f"{k}-{i}": x for k, x in f.items()}); return RedirectResponse(f"/item/{i}?undo={n}", 303)

@page
def add_page(req, c, form): g = req.query_params; return "add.html", dict(what=g.get("as") if g.get("as") in S.TO else "keep", url=g.get("url", ""))

@page
def merge(req, c, form):
    """Pick the other one, look at what will be kept, then combine them."""
    g = form if form is not None else req.query_params; what = g.get("what") if g.get("what") in links.TABLE else "item"; path = lambda i: f"/{'item' if what == 'item' else P.NOUN[what]}/{i}"
    if form is not None:
        keep, gone = int(form["keep"]), next(int(x) for x in (form["a"], form["b"]) if int(x) != int(form["keep"]))
        M.pair(c, what, keep, gone); M.backup_first(); M.merge(c, what, keep, gone); return RedirectResponse(path(keep), 303)
    a = int(g["a"]); name = "title" if what == "item" else "name"
    if g.get("b"):
        x, y = M.pair(c, what, a, int(g["b"])); pair = []
        for r in (x, y):
            if what == "item":
                w = one(c, r["id"]); extra = dict(status=w["status"], kind=w["kind"], topics=[t["path"] for t in w["topics"] or []], notes=[n["path"] for n in W.notes_for(c, w["id"])], actions=[z["what"] for z in A.listed(c, work_id=w["id"])])
            else: extra = dict(topics=[t["path"] for t in c.execute(f"SELECT path FROM {what}_topics JOIN topics ON id = topic_id WHERE {what}_id = %s ORDER BY 1", (r["id"],))], note=r["note"], actions=[z["what"] for z in A.listed(c, org_id=r["id"])] if what == "org" else [])
            pair.append(dict(id=r["id"], name=r[name], url=r["url"], path=path(r["id"]), **extra))
        return "merge.html", dict(what=what, a=x, b=y, pair=pair, keep=M.better(x, y), title=x[name], name=name)
    x = c.execute(f"SELECT * FROM {links.TABLE[what]} WHERE id = %s", (a,)).fetchone()
    if not x: raise ValueError("no such item")
    q = " ".join(g.get("q", "").split()); hit = None
    if q.startswith("http"): hit = links.find(c, what, q)
    elif q.isdigit(): hit = int(q)
    rows = c.execute(f"SELECT * FROM {links.TABLE[what]} WHERE id = ANY(%s) AND id <> %s", ([hit], a)).fetchall() if hit else \
        c.execute(f"SELECT * FROM {links.TABLE[what]} WHERE id <> %s AND NOT EXISTS (SELECT 1 FROM unnest(%s::text[]) x WHERE strpos(lower({name}), x) = 0) ORDER BY lower({name}) LIMIT 40", (a, q.lower().split())).fetchall() if q or what != "item" else links.lookalikes(c, [a]).get(a, [])
    return "merge.html", dict(what=what, a=x, b=None, rows=rows, q=q, title=x[name], name=name, path=path)

@page
def add(req, c, form):
    q = str(form.get("url", "")).strip()
    if q and "://" not in q and re.match(r"[\w-]+(\.[\w-]+)+(/|$)", q): q = "https://" + q
    if not q and form.get("as") in ("action", "org"): return save_link(c, "", form)
    if not q.startswith(("http://", "https://")): raise ValueError("paste a full web address, starting with http")
    if "next" not in form: return save_link(c, q, form)
    i, new = W.add(c, q, status="to-read")
    if not new and one(c, i)["status"] in ("inbox", "dropped", "set-aside"): W.set_status(c, i, "to-read")
    if one(c, i)["status"] == "to-read": W.place(c, [i], end=True)
    return back(form, f"/item/{i}")

@page
def note(req, c, form):
    n = c.execute("SELECT * FROM notes WHERE id = %s", (req.path_params["id"],)).fetchone()
    if not n: raise ValueError("no such note")
    if form is not None and form.get("status"):
        if form["status"] not in W.NOTE_STATUSES: raise ValueError("no such status")
        c.execute("UPDATE notes SET status = %s WHERE id = %s", (form["status"], n["id"])); return back(form, f"/note/{n['id']}")
    if form is not None: T.replace(c, "note", n["id"], picked(c, form)); return back(form, f"/note/{n['id']}")
    return "note.html", dict(n=n, note_statuses=W.NOTE_STATUSES, topics=T.ordered(c), chosen={r["path"] for r in c.execute("SELECT path FROM note_topics JOIN topics ON id = topic_id WHERE note_id = %s", (n["id"],))},
        obsidian=f"obsidian://open?vault={quote(W.v.VAULT.name)}&file={quote(n['path'][:-3], safe='')}")

@page
def topic_list(req, c, form):
    n = {r["id"]: r["n"] for r in c.execute("SELECT p.id, count(DISTINCT x.k) n FROM topics p JOIN topics t ON t.path = p.path OR starts_with(t.path, p.path || '/') JOIN (SELECT topic_id, 'w' || work_id k FROM work_topics JOIN works ON works.id = work_id WHERE state = 'accepted' AND status <> 'dropped' UNION ALL SELECT topic_id, 'n' || note_id FROM note_topics WHERE state = 'accepted' UNION ALL SELECT topic_id, 'o' || org_id FROM org_topics UNION ALL SELECT topic_id, 's' || source_id FROM source_topics) x ON x.topic_id = t.id GROUP BY p.id")}
    return "topics.html", dict(topics=T.ordered(c), n=n)

@page
def tag(req, c, form):
    """Add a topic to items or a note, creating it if it's new."""
    p = T.tidy(str(form.get("newtopic") or form.get("picktopic") or "")); ids = [int(x) for x in form.getlist("id")]
    if not p: raise ValueError("type a topic name first")
    if not ids and not form.get("note"): raise ValueError("select at least one item first")
    T.ensure(c, p)
    for i in ids: one(c, i); T.assign(c, "work", i, [p]); sync.index_work(c, i)
    if form.get("note"): T.assign(c, "note", int(form["note"]), [p])
    return back(form)

@page
def action_list(req, c, form):
    if form is not None: A.add(c, form.get("what", ""), form.get("kind", ""), form.get("due", ""), int(form["work"]) if form.get("work") else None, form.get("note", ""), P.get(c, "org", int(form["org"]))["id"] if form.get("org") else None); return back(form, "/actions")
    g = req.query_params; kind = g.get("kind") if g.get("kind") in A.KINDS else None; closed = g.get("show") if g.get("show") in ("done", "dropped") else None
    return "actions.html", dict(rows=A.listed(c, kind, closed), kind=kind, closed=closed, url="/actions?" + urlencode({k: x for k, x in dict(kind=kind, show=closed).items() if x}))

@page
def action_save(req, c, form):
    i = req.path_params["id"]; act = form.get("act")
    if act == "delete": A.delete(c, i)
    elif act == "save":
        A.edit(c, i, form.get("what", ""), form.get("kind", ""), form.get("due", ""), form.get("note", "")); A.set_status(c, i, str(form.get("status")))
        if "org" in form: A.set_org(c, i, int(form["org"]) if form["org"] else None)
    else: A.set_status(c, i, str(act), form.get("note") if act == "dropped" else None)
    return back(form, "/actions")

def what_of(req): return "org" if req.url.path.startswith("/organization") else "source"

@page
def place_list(req, c, form):
    what = what_of(req); base = "/" + P.TABLE[what]
    if form is not None: return RedirectResponse(f"/{P.NOUN[what]}/{P.save(c, what, form)}", 303)
    g = req.query_params; topic, kind = g.get("topic") or None, g.get("kind") if g.get("kind") in P.KINDS else None
    return "places.html", dict(what=what, base=base, rows=P.listed(c, what, topic, kind), topic=topic, kind=kind, topics=all_topics(c))

@page
def place(req, c, form):
    what = what_of(req); i = req.path_params["id"]
    if (to := links.current(c, what, i)) != i: return RedirectResponse(f"/{P.NOUN[what]}/{to}", 303)
    p = P.get(c, what, i); here = f"/{P.NOUN[what]}/{i}"
    if form is not None:
        if form.get("act") == "delete": P.delete(c, what, i); return RedirectResponse("/" + P.TABLE[what], 303)
        if "set_topics" in form: T.replace(c, what, i, picked(c, form))
        else: P.save(c, what, form, i)
        return RedirectResponse(here, 303)
    subs = P.listed(c, "source", org=i) if what == "org" else []
    ws = c.execute(CARD + "WHERE w.id = ANY(%s) ORDER BY array_position(ARRAY['reading','to-read','inbox','saved','read'], w.status), w.published DESC NULLS LAST, w.id", (P.items(c, [p, *subs]),)).fetchall()
    tops = c.execute(f"SELECT path, state FROM {what}_topics JOIN topics ON id = topic_id WHERE {what}_id = %s ORDER BY path", (i,)).fetchall()
    return "place.html", dict(what=what, base="/" + P.TABLE[what], p=p | {"topics": tops}, subs=subs, works=ws, read=sum(w["status"] == "read" for w in ws), actions=A.listed(c, org_id=i) if what == "org" else [], back_url=here,
        owner=P.get(c, "org", p["org_id"]) if p.get("org_id") else None, topics=T.ordered(c), chosen={t["path"] for t in tops})

@page
def topic_edit(req, c, form):
    act, p = str(form.get("act")), str(form.get("topic", "")).strip(); new = str(form.get("new", "")).strip()
    if act == "add": T.ensure(c, T.tidy(p), str(form.get("definition", "")).strip())
    elif act == "define": c.execute("UPDATE topics SET definition = %s WHERE path = %s", (str(form.get("definition", "")).strip(), p))
    elif act == "rename":
        new = T.tidy(new)
        if new in T.definitions(c): raise T.TopicError(f"'{new}' already exists; use merge to combine them")
        T.move(c, p, new); return RedirectResponse("/topic/" + quote(new), 303)
    elif act == "merge":
        if new not in T.definitions(c): raise T.TopicError("pick a topic to merge into")
        T.move(c, p, new); return RedirectResponse("/topic/" + quote(new), 303)
    elif act == "remove": T.remove(c, p, bool(form.get("with_subtopics"))); return RedirectResponse("/topics", 303)
    return back(form, "/topics")

@page
def topic(req, c, form):
    p = req.path_params["path"]; t = c.execute("SELECT * FROM topics WHERE path = %s", (p,)).fetchone()
    if not t: raise T.TopicError(f"no topic '{p}'")
    a = dict(topic=p); fam = T.family(c, p)
    ws = c.execute(CARD + f"WHERE w.status NOT IN ('dropped','set-aside','inbox') AND EXISTS (SELECT 1 FROM work_topics x JOIN topics t ON t.id = x.topic_id WHERE x.work_id = w.id AND x.state = 'accepted' AND {UNDER}) ORDER BY array_position(ARRAY['reading','to-read','read'], w.status), priority NULLS LAST, title", a).fetchall()
    ns = c.execute(f"SELECT DISTINCT n.* FROM notes n JOIN note_topics x ON x.note_id = n.id JOIN topics t ON t.id = x.topic_id WHERE n.deleted_at IS NULL AND x.state = 'accepted' AND {UNDER} ORDER BY n.title", a).fetchall()
    return "topic.html", dict(t=t, fam=fam[1:], works=ws, notes=ns, places=[("Organizations", "organization", P.listed(c, "org", p)), ("Sources", "source", P.listed(c, "source", p))], others=[x for x in all_topics(c) if x != p and not x.startswith(p + "/")],
        waiting=c.execute(f"SELECT count(*) n FROM works w WHERE status = 'inbox' AND EXISTS (SELECT 1 FROM work_topics x JOIN topics t ON t.id = x.topic_id WHERE x.work_id = w.id AND {UNDER})", a).fetchone()["n"])

@page
def author_list(req, c, form):
    return "authors.html", dict(rows=c.execute("SELECT cr.*, count(*) n FROM creators cr JOIN work_creators ON creator_id = cr.id JOIN works w ON w.id = work_id WHERE w.status NOT IN ('dropped','set-aside','inbox') GROUP BY cr.id ORDER BY n DESC, name").fetchall())

@page
def author(req, c, form):
    i = req.path_params["id"]; a = c.execute("SELECT * FROM creators WHERE id = %s", (i,)).fetchone()
    if not a: raise ValueError("no such author")
    if form is not None:
        if o := str(form.get("other", "")).strip(): authors.alias(c, a["name"], o)
        if form.get("kind") in ("person", "organization"): c.execute("UPDATE creators SET kind = %s WHERE id = %s", (form["kind"], i))
        return RedirectResponse(f"/author/{i}", 303)
    ws = c.execute(CARD + "WHERE w.status NOT IN ('dropped','set-aside') AND EXISTS (SELECT 1 FROM work_creators WHERE work_id = w.id AND creator_id = %s) ORDER BY w.status = 'inbox', published DESC NULLS LAST", (i,)).fetchall()
    return "author.html", dict(a=a, works=ws, aliases=[r["alias"] for r in c.execute("SELECT alias FROM creator_aliases WHERE creator_id = %s", (i,))])

@page
def search(req, c, form):
    g = req.query_params; q = g.get("q", "").strip()
    return "search.html", dict(q=q, g=g, url="/search?" + urlencode(dict(g)), topics=all_topics(c), rows=run_search(c, q, g.get("topic"), g.get("status"), g.get("kind"), g.get("origin"), 30) if q else [])

async def ask_page(req):
    from .ask import ask
    q = req.query_params.get("q", "").strip(); topic = req.query_params.get("topic") or None; mine = bool(req.query_params.get("mine")); answer, src, problem = "", [], None
    def go():
        with tx() as c: n = c.execute("SELECT count(*) FILTER (WHERE status = 'inbox') n, count(*) FILTER (WHERE status = 'to-read' AND position IS NULL) tbr, (SELECT count(*) FROM actions WHERE status IN ('todo','doing')) acts, 0 waiting FROM works").fetchone(); tops = all_topics(c)
        return n, tops, ask(tx, q, topic, mine) if q else ("", [])
    try: n, tops, (answer, src) = await run_in_threadpool(go)
    except httpx.HTTPError: n, tops, problem = dict(n=0, tbr=0, acts=0), [], "The local model isn't responding. Check that Ollama is running, then try again."
    return tpl.TemplateResponse(req, "ask.html", dict(q=q, topic=topic, mine=mine, topics=tops, answer=answer, sources=src, problem=problem, counts=n, here="/ask"))

@contextlib.asynccontextmanager
async def life(app):
    if not os.environ.get("KB_NO_BACKGROUND"): service.start()
    yield
    service.stop.set()

R = Route
app = Starlette(lifespan=life, middleware=[Middleware(SameSite)], routes=[R("/", home), R("/inbox", inbox), R("/to-read", inbox), R("/finished", inbox), R("/triage", triage, methods=["POST"]), R("/undo", undo, methods=["POST"]), R("/sort", sort_form), R("/not-same", not_same, methods=["POST"]), R("/merge", merge, methods=["GET", "POST"]), R("/item/{id:int}", work), R("/item/{id:int}", work_save, methods=["POST"]),
    R("/item/{id:int}/delete", work_delete, methods=["POST"]), R("/add", add_page), R("/add", add, methods=["POST"]), R("/queue", queue, methods=["POST"]), R("/tag", tag, methods=["POST"]), R("/actions", action_list, methods=["GET", "POST"]), R("/action/{id:int}", action_save, methods=["POST"]), R("/organizations", place_list, methods=["GET", "POST"]), R("/sources", place_list, methods=["GET", "POST"]), R("/organization/{id:int}", place, methods=["GET", "POST"]), R("/source/{id:int}", place, methods=["GET", "POST"]), R("/favicon.svg", icon), R("/apple-touch-icon.png", icon), R("/note/{id:int}", note, methods=["GET", "POST"]), R("/topics", topic_list), R("/topics", topic_edit, methods=["POST"]), R("/topic/{path:path}", topic),
    R("/authors", author_list), R("/author/{id:int}", author, methods=["GET", "POST"]), R("/search", search), R("/ask", ask_page)])
