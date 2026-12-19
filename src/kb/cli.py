import argparse, logging, sys
from . import authors, config, db, links, topics as T, works
from .db import tx

def topics_cmd(a):
    with tx() as c:
        if a.cmd == "list":
            for t in T.ordered(c):
                n = c.execute("""SELECT (SELECT count(DISTINCT work_id) FROM work_topics JOIN topics x ON x.id = topic_id WHERE state = 'accepted' AND (x.path = %(p)s OR starts_with(x.path, %(p)s || '/')))
                    + (SELECT count(DISTINCT note_id) FROM note_topics JOIN topics x ON x.id = topic_id WHERE x.path = %(p)s OR starts_with(x.path, %(p)s || '/')) n""", dict(p=t["path"])).fetchone()["n"]
                print(f"{'  ' * t['path'].count('/') + t['path'].split('/')[-1]:<28}{n:>4}  {t['definition']}")
        elif a.cmd == "add": T.ensure(c, a.topic, a.definition)
        elif a.cmd == "define": c.execute("UPDATE topics SET definition = %s WHERE path = %s", (a.definition, a.topic)).rowcount or sys.exit("kb: no such topic")
        elif a.cmd == "rename":
            if a.new in T.definitions(c): sys.exit(f"kb: '{a.new}' already exists; to combine them: kb topics merge {a.old} {a.new}")
            T.move(c, a.old, a.new)
        elif a.cmd == "merge":
            if a.into not in T.definitions(c): sys.exit(f"kb: no topic '{a.into}'")
            T.move(c, a.old, a.into)
        elif a.cmd == "resuggest": print(c.execute("UPDATE works SET scores = NULL WHERE status = 'inbox' AND summary IS NOT NULL").rowcount, "items queued")
        elif a.cmd == "remove": T.remove(c, a.topic, a.with_subtopics)

def find(c, q):
    if q.isdigit(): return c.execute("SELECT * FROM works WHERE id = %s", (int(q),)).fetchall()
    return c.execute("SELECT * FROM works WHERE lower(title) = lower(%s)", (q,)).fetchall() or c.execute("SELECT * FROM works WHERE strpos(lower(title), lower(%s)) > 0 ORDER BY status IN ('dropped','set-aside'), title LIMIT 10", (q,)).fetchall()

def pick(c, q):
    r = find(c, q)
    if len(r) != 1: print("\n".join(f"{w['id']:>5}  {w['status']:<10} {w['title']}" for w in r) or "nothing matches"); sys.exit("kb: give the number of the one you want" if r else 1)
    return r[0]

LISTS = {"authors": ";", "topics": ",", "search_terms": ","}; ALSO = {"link": "url", "type": "kind", "terms": "search_terms", "author": "authors", "topic": "topics", "tags": "topics"}

def details(c, i):
    w = dict(c.execute("SELECT * FROM works WHERE id = %s", (i,)).fetchone())
    w["authors"] = [r["name"] for r in c.execute("SELECT name FROM work_creators JOIN creators ON id = creator_id WHERE work_id = %s ORDER BY position", (i,))]
    w["topics"] = [r["path"] for r in c.execute("SELECT path FROM work_topics JOIN topics ON id = topic_id WHERE work_id = %s ORDER BY 1", (i,))]
    if w["published_precision"] == "year": w["published"] = w["published"].year
    return w

def show_cmd(a):
    with tx() as c:
        w = details(c, pick(c, " ".join(a.item))["id"]); print(f"{'number':<13} {w['id']}")
        for k in works.EDITABLE: print(f"{k:<13} {(LISTS[k] + ' ').join(w[k]) if k in LISTS else '' if w[k] is None else w[k]}")
        if w["position"]: print(f"{'up next':<13} {w['position']}")

def set_cmd(a):
    with tx() as c:
        w = details(c, pick(c, a.item)["id"]); new = {}
        for x in a.changes:
            k, eq, y = x.partition("="); more = k.endswith("+"); k = k.rstrip("+").strip().lower().replace("-", "_"); k = ALSO.get(k, k)
            if not eq: sys.exit(f"kb: write changes as field=value, not '{x}'")
            if more and k not in LISTS: sys.exit("kb: += only works for authors, topics and search_terms")
            new[k] = (new.get(k, w[k]) if more else []) + y.split(LISTS[k]) if k in LISTS else y
        works.edit(c, w["id"], new)
    a.item = [str(w["id"])]; show_cmd(a)

def todo_cmd(a):
    from . import actions as A
    with tx() as c:
        if a.what: A.add(c, " ".join(a.what), a.type, a.due, pick(c, a.item)["id"] if a.item else None, a.note)
        for r in A.listed(c): print(f"{str(r['due'] or ''):<11} {r['kind']:<6} {r['what']}{' (doing)' if r['status'] == 'doing' else ''}")

def merge_cmd(a):
    from . import merge
    with tx() as c:
        k, g = pick(c, a.keep), pick(c, a.other)
        if not a.yes: sys.exit(f"kb: this would merge {g['id']}, {g['title']}, into {k['id']}, {k['title']}. Add --yes to do it")
        merge.pair(c, "item", k["id"], g["id"]); merge.backup_first(); merge.merge(c, "item", k["id"], g["id"]); print("merged into", k["id"], k["title"])

def delete_cmd(a):
    with tx() as c:
        w = pick(c, " ".join(a.item))
        if not a.yes: sys.exit(f"kb: this would delete {w['id']}, {w['title']}, for good. Add --yes to do it")
        works.delete(c, w["id"]); print("deleted", w["title"])

def note_cmd(a):
    with tx() as c:
        w = pick(c, " ".join(a.item))
        if w["status"] != "read": works.set_status(c, w["id"], "reading")
        print(works.create_note(c, w))

def search_cmd(a):
    from .search import search
    with tx() as c:
        for r in search(c, " ".join(a.query), a.topic, a.status, a.kind, "mine" if a.mine else None, a.limit):
            print(f"{r['work_title'] or r['note_title']}  [{r['kind']}{', ' + r['status'] if r['status'] else ''}]  {r['path'] or r['url'] or ''}\n    {' '.join(r['text'].split())[:200]}\n")

def ask_cmd(a):
    from .ask import ask
    answer, src = ask(tx, " ".join(a.question), a.topic, a.mine); print(answer + "\n")
    for i, r in enumerate(src, 1): print(f"[{i}] {r['work_title'] or r['note_title']} ({'your notes' if r['origin'] == 'mine' else 'summary'})  {r['path'] if r['origin'] == 'mine' else r['url'] or ''}")

def add_cmd(a):
    with tx() as c:
        for u in a.urls:
            if (f := links.everywhere(c, u)) and f[0][0] != "item": print(f"already there as {'an organization' if f[0][0] == 'org' else 'a source'}: {f[0][1]['name']}"); continue
            i, new = works.add(c, u, status="to-read"); print(i, "added" if new else "already there")

def serve(a):
    import uvicorn
    from .web import app
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s"); logging.getLogger("httpx").setLevel(logging.WARNING); logging.getLogger("watchfiles").setLevel(logging.WARNING); logging.getLogger("pypdf").setLevel(logging.ERROR)
    db.init(); uvicorn.run(app, host=a.host, port=a.port, access_log=False)

def main():
    ap = argparse.ArgumentParser(prog="kb"); sub = ap.add_subparsers(required=True)
    def cmd(n, f, h): s = sub.add_parser(n, help=h); s.set_defaults(f=f); return s
    cmd("add", add_cmd, "add links to your reading list").add_argument("urls", nargs="+")
    cmd("note", note_cmd, "create or find the note for an item").add_argument("item", nargs="+")
    cmd("show", show_cmd, "show an item's details").add_argument("item", nargs="+")
    s = cmd("set", set_cmd, "change an item's details"); s.add_argument("item", help="number, or part of the title in quotes"); s.add_argument("changes", nargs="+", metavar="field=value", help="fields: " + ", ".join(works.EDITABLE) + ". Use += to add to a list. Separate authors with ;")
    s = cmd("todo", todo_cmd, "list things to do, or add one"); s.add_argument("what", nargs="*"); s.add_argument("--type", default="other", help="apply, build or other"); s.add_argument("--due", default="", help="such as 2026-12-31"); s.add_argument("--item", help="the saved item it came from"); s.add_argument("--note", default="")
    s = cmd("merge", merge_cmd, "combine two items that are the same"); s.add_argument("keep", help="number or title of the one to keep"); s.add_argument("other"); s.add_argument("--yes", action="store_true")
    s = cmd("delete", delete_cmd, "delete an item for good"); s.add_argument("item", nargs="+"); s.add_argument("--yes", action="store_true")
    s = cmd("search", search_cmd, "search everything"); s.add_argument("query", nargs="+"); s.add_argument("--mine", action="store_true", help="only your own writing"); s.add_argument("--limit", type=int, default=10)
    for x in ("topic", "status", "kind"): s.add_argument("--" + x)
    s = cmd("ask", ask_cmd, "ask a question, answered from your library by the local model"); s.add_argument("question", nargs="+"); s.add_argument("--topic"); s.add_argument("--mine", action="store_true", help="only use your own writing")
    def mcp(a):
        from .mcp_server import server
        server.run()
    cmd("mcp", mcp, "let other agents search the library, read-only")
    def syn(a):
        from .service import run_sync; print("%d notes updated, %d gone, %d passages embedded" % run_sync(a.all))
    cmd("sync", syn, "copy vault changes into the database now").add_argument("--all", action="store_true", help="re-read every note")
    def bak(a):
        from .service import backup; print(backup())
    cmd("backup", bak, "back up the database now")
    def imp(a):
        db.init()
        with tx() as c: print(works.import_bookmarks(c, a.file))
    cmd("import", imp, "queue a Chrome bookmark folder for triage").add_argument("file")
    def ali(a):
        with tx() as c: authors.alias(c, a.name, a.other)
    s = cmd("alias", ali, "say that two author names are the same"); s.add_argument("name"); s.add_argument("other")
    s = cmd("serve", serve, "run the web page and background sync"); s.add_argument("--host", default=config.HOST); s.add_argument("--port", type=int, default=config.PORT)
    ts = cmd("topics", topics_cmd, "list and edit topics").add_subparsers(dest="cmd", required=True); ts.add_parser("list"); ts.add_parser("resuggest", help="redo suggestions for untriaged items after changing topics")
    for n in ("add", "define"): x = ts.add_parser(n); x.add_argument("topic"); x.add_argument("definition", nargs="?" if n == "add" else None, default="")
    for n, y in (("rename", "new"), ("merge", "into")): x = ts.add_parser(n); x.add_argument("old"); x.add_argument(y)
    x = ts.add_parser("remove"); x.add_argument("topic"); x.add_argument("--with-subtopics", action="store_true")
    a = ap.parse_args()
    try: a.f(a)
    except ValueError as e: sys.exit(f"kb: {e}")
    finally: db.close()
