import os, pytest, psycopg
from kb import authors as A, config, db, fetch, llm, sync, topics as T, vault as v, works as W

@pytest.fixture(scope="session")
def testdb():
    base = db.dsn()
    with psycopg.connect(base, autocommit=True) as c: c.execute("DROP DATABASE IF EXISTS kb_test WITH (FORCE)"); c.execute("CREATE DATABASE kb_test")
    os.environ["KB_DSN"] = base.replace("dbname=kb", "dbname=kb_test"); db.init(); yield; db.close()
    with psycopg.connect(base, autocommit=True) as c: c.execute("DROP DATABASE kb_test WITH (FORCE)")

@pytest.fixture
def vault(tmp_path, monkeypatch, testdb):
    monkeypatch.setattr(v, "VAULT", tmp_path)
    for d in ("library/articles", "library/books", "library/ideas", "library/blogs", "Private"): (tmp_path / d).mkdir(parents=True)
    with db.tx() as c:
        for t in ("old_urls", "merged", "undos", "actions", "sources", "organizations", "works", "notes", "creators", "topics"): c.execute(f"TRUNCATE {t} CASCADE")
        for p, d in (("ai", ""), ("ai/evals", "tests"), ("ai/control", ""), ("safety", ""), ("safety/evals", ""), ("search", "")): T.ensure(c, p, d)
    return tmp_path

def test_only_reads_library(vault):
    (vault / "Private/x.md").write_text("private"); (vault / "Home.md").write_text("private"); (vault / "library/ideas/a.md").write_text("ok")
    assert list(sync.paths()) == ["library/ideas/a.md"]

def test_sync_note_lifecycle(vault):
    with db.tx() as c: i, _ = W.add(c, "https://a.org/p/one?utm_source=x", "One", "to-read"); T.assign(c, "work", i, ["search"])
    p = vault / "library/articles/One.md"; text = f"---\nkb: {i}\n---\n# One\n\nzebra thoughts\n"; p.write_text(text)
    assert sync.sync_all(db.tx) == (1, 0) and sync.sync_all(db.tx) == (0, 0)
    p.rename(vault / "library/articles/Renamed.md"); sync.sync_all(db.tx)
    with db.tx() as c: assert [r["path"] for r in c.execute("SELECT path FROM notes WHERE work_id = %s AND deleted_at IS NULL", (i,))] == ["library/articles/Renamed.md"]
    assert (vault / "library/articles/Renamed.md").read_text() == text
    (vault / "library/articles/Renamed.md").unlink(); (vault / "library/ideas/k.md").write_text("k"); sync.sync_all(db.tx)
    with db.tx() as c:
        assert c.execute("SELECT status FROM works WHERE id = %s", (i,)).fetchone()["status"] == "to-read" and c.execute("SELECT count(*) n FROM work_topics WHERE work_id = %s", (i,)).fetchone()["n"] == 1
        assert not c.execute("SELECT 1 FROM chunks WHERE text LIKE '%%zebra%%'").fetchone()

def test_idea_keeps_topics_when_renamed(vault):
    p = vault / "library/ideas/A.md"; p.write_text("an idea"); sync.sync_all(db.tx)
    with db.tx() as c: T.assign(c, "note", c.execute("SELECT id FROM notes").fetchone()["id"], ["search"])
    p.rename(vault / "library/ideas/B.md"); sync.sync_all(db.tx)
    with db.tx() as c: assert c.execute("SELECT title FROM notes JOIN note_topics ON note_id = id WHERE deleted_at IS NULL").fetchone()["title"] == "B"

def test_empty_vault_is_not_deletion(vault):
    (vault / "library/blogs/a.md").write_text("x"); sync.sync_all(db.tx); (vault / "library/blogs/a.md").unlink()
    with pytest.raises(RuntimeError): sync.sync_all(db.tx)

def test_links_between_items(vault):
    with db.tx() as c: W.add(c, "https://arxiv.org/abs/2410.09114", "Paper")
    (vault / "library/ideas/i.md").write_text("# Evals\n- see [this](https://arxiv.org/pdf/2410.09114v2)\n\t- deeper\n- and https://unknown.org/x\n"); sync.sync_all(db.tx)
    with db.tx() as c:
        m = c.execute("SELECT * FROM mentions").fetchall(); assert len(m) == 1 and m[0]["heading"] == "Evals" and m[0]["passage"].endswith("- deeper")
        assert c.execute("SELECT count(*) n FROM works").fetchone()["n"] == 1

def test_hand_made_note_creates_item(vault):
    (vault / "library/articles/Mine.md").write_text("---\nurl: https://z.org/a\n---\nhi"); sync.sync_all(db.tx)
    with db.tx() as c: r = c.execute("SELECT * FROM works").fetchone(); assert (r["url"], r["status"], r["processed_at"]) == ("https://z.org/a", "reading", None)

def test_topics_merge_and_remove(vault):
    with db.tx() as c:
        i, _ = W.add(c, "https://a.org/1"); T.assign(c, "work", i, ["ai/evals"], "suggested"); T.assign(c, "work", i, ["safety/evals", "ai/control"])
        T.move(c, "ai", "safety"); got = {r["path"]: r["state"] for r in c.execute("SELECT path, state FROM work_topics JOIN topics ON id = topic_id")}
        assert got == {"safety/evals": "accepted", "safety/control": "accepted"} and T.definitions(c) == {"safety": "", "safety/evals": "tests", "safety/control": "", "search": ""}
        with pytest.raises(T.TopicError): T.remove(c, "safety")
        with pytest.raises(T.TopicError): T.move(c, "safety", "safety/x")
        T.remove(c, "safety", True); assert c.execute("SELECT count(*) n FROM works").fetchone()["n"] == 1

def test_status_dates_and_accepting(vault):
    with db.tx() as c:
        i, _ = W.add(c, "https://a.org/1"); T.assign(c, "work", i, ["search"], "suggested"); W.set_status(c, i, "to-read")
        assert c.execute("SELECT state FROM work_topics").fetchone()["state"] == "accepted"
        W.set_status(c, i, "reading"); W.set_status(c, i, "read"); r = c.execute("SELECT * FROM works").fetchone(); assert r["started"] and r["finished"]

def test_authors(vault):
    with db.tx() as c:
        i, _ = W.add(c, "https://a.org/1"); A.alias(c, "Paul Christiano", "paulfchristiano")
        A.set_for(c, i, ["Greenblatt, Ryan", "paulfchristiano", "Stuart J. Russell", "Stuart Russell", "Tom Conerly*"])
        names = lambda: [r["name"] for r in c.execute("SELECT name FROM work_creators JOIN creators ON id = creator_id ORDER BY position")]
        assert names() == ["Ryan Greenblatt", "Paul Christiano", "Stuart J. Russell", "Tom Conerly"]
        A.alias(c, "Thomas Conerly", "Tom Conerly"); assert "Thomas Conerly" in names() and len(names()) == 4
    assert A.key("Wei Li Wang") != A.key("Wei Wang") and A.clean("Sebastian Raschka, PhD") == "Sebastian Raschka"

def test_web(vault, monkeypatch):
    from starlette.testclient import TestClient
    from kb.web import app
    monkeypatch.setenv("KB_NO_BACKGROUND", "1"); monkeypatch.setattr(config, "ALLOWED_HOSTS", ("testserver",))
    monkeypatch.setattr(llm, "embed", lambda t, query=False: [[1.0, 0.0] for _ in t])
    with db.tx() as c: i, _ = W.add(c, "https://a.org/1", "<b>One</b>"); T.assign(c, "work", i, ["ai/evals"], "suggested"); A.set_for(c, i, ["Ann Lee"]); a = c.execute("SELECT id FROM creators").fetchone()["id"]
    (vault / "library/blogs/post.md").write_text("walrus"); sync.sync_all(db.tx); sync.embed_pending(db.tx)
    H = {"origin": "http://testserver"}
    with TestClient(app) as t:
        assert "&lt;b&gt;One" in t.get("/inbox").text and t.post("/triage", data={"id": i, "act": "keep"}).status_code == 403
        assert t.get("/", headers={"host": "evil.com"}).status_code == 403
        assert t.post("/triage", data={"id": i, "act": "keep"}, headers=H).status_code == 200
        for u in ("/", f"/item/{i}", "/topics", "/topic/ai", "/authors", f"/author/{a}", "/inbox?show=set-aside", "/search?q=walrus"): assert t.get(u).status_code == 200, u
        assert "One" in t.get("/topic/ai").text and "post" in t.get("/search?q=walrus").text and "obsidian://new?vault=" in t.get(f"/item/{i}").text
        r = t.post(f"/item/{i}", data=dict(title="Two", status="read", priority="1", rating="5", started="", finished="", authors="Ann Lee\nBo Li", topic="search"), headers=H); assert r.status_code == 200
    with db.tx() as c: w = c.execute("SELECT * FROM works").fetchone(); assert (w["title"], w["rating"]) == ("Two", 5) and w["finished"]

def test_write_guard(vault):
    with pytest.raises(PermissionError): v.write(vault / "Home.md", "x")

@pytest.mark.parametrize("a,b", [("https://arxiv.org/pdf/2410.09114v2.pdf", "https://arxiv.org/abs/2410.09114"), ("https://blog.bluedot.org/p/x?utm_source=b#frag", "https://blog.bluedot.org/p/x"),
    ("https://www.lesswrong.com/s/PC3/p/kcKr#A", "https://www.lesswrong.com/posts/kcKr"), ("https://www.alignmentforum.org/posts/abc/x", "https://www.lesswrong.com/posts/abc"),
    ("https://www.youtube.com/watch?v=abc&t=9s", "https://www.youtube.com/watch?v=abc"), ("https://t.pub/2024/s/index.html#x", "https://t.pub/2024/s")])
def test_canonical(a, b): assert fetch.canonical(a) == b

def test_private_blocked(): assert fetch.fetch("http://127.0.0.1:11434/").problem.startswith("could not read")
def test_choose(): assert llm.choose({"a": 10, "b": 7, "c": 9}) == ["a", "c"] and llm.choose({"a": 7, "b": 7}) == ["a"] and llm.choose({"a": 5}) == []
def test_not_article(monkeypatch):
    monkeypatch.setattr(config, "SET_ASIDE", {"shop": ("shop.example",)}); assert W.not_article("https://www.shop.example/a") == "shop" and not W.not_article("https://myshop.example/a")
    assert W.not_article("https://mail.google.com/x") and W.not_article("http://10.0.0.5/") and W.not_article("https://metr.org/") and not W.not_article("https://metr.org/blog/a") and W.not_article("https://job-boards.greenhouse.io/a/1")
def test_youtube_description_with_escapes():
    s = r'<title>T &amp; U - YouTube</title> "shortDescription":"Line one\n\nSays \"hi\"","lengthSeconds":"61"'
    assert fetch.yt(s, "shortDescription") == 'Line one\n\nSays "hi"' and fetch.yt(s, "title") == "T & U"
def test_video_speakers_not_credits():
    h = "Channel: C\nTitle: Big Talk | Neel Nanda\nDescription: In this lecture, Professor Ann Lee covers probes.\nThanks to Bo Diaz for supporting us.\nTranslated by Vi Tran"
    assert llm.speaks("Neel Nanda", h) and llm.speaks("Professor Ann Lee", h) and not llm.speaks("Bo Diaz", h) and not llm.speaks("Vi Tran", h)

def test_suggest_again_keeps_your_topics(vault, monkeypatch):
    with db.tx() as c:
        i, _ = W.add(c, "https://a.org/1", "One"); c.execute("UPDATE works SET summary = 's'"); T.assign(c, "work", i, ["search"]); T.assign(c, "work", i, ["ai/evals"], "suggested")
        assert W.next_for_topics(c) == i
    seen = {}
    def fake(system, user, schema, limit, temp): seen.update(schema["properties"]); return {"main_subject": "x", "ai/control": 10, "ai/evals": 3}
    monkeypatch.setattr(llm, "chat", fake); W.suggest_again(db.tx, i)
    with db.tx() as c: assert {r["path"]: r["state"] for r in c.execute("SELECT path, state FROM work_topics JOIN topics ON id = topic_id")} == {"search": "accepted", "ai/control": "suggested"} and W.next_for_topics(c) is None
    assert "ai" not in seen and "ai/evals" in seen

def test_ask_citations():
    from kb.ask import tidy
    a, s = tidy("One [3]. Two [1, 3]. Made up [9].", ["a", "b", "c"]); assert a == "One [1]. Two [2][1]. Made up ." and s == ["c", "a"]

def test_ask_searches_by_any_word(vault, monkeypatch):
    from kb import ask
    monkeypatch.setattr(llm, "embed", lambda t, query=False: 1 / 0); monkeypatch.setattr(llm, "say", lambda s, u, limit=700: "Yes [1]." if "walrus" in u.split("Question:")[0] else "no")
    (vault / "library/ideas/a.md").write_text("the walrus sleeps"); sync.sync_all(db.tx)
    answer, src = ask.ask(db.tx, "what does a walrus eat for breakfast"); assert answer == "Yes [1]." and src[0]["note_title"] == "a"
    assert ask.ask(db.tx, "quantum chromodynamics")[1] == []

def test_ask_page_escapes():
    from kb.web import cite
    assert cite("<b>x</b> [2]") == '&lt;b&gt;x&lt;/b&gt; <a href="#s2">[2]</a>'

def test_dates(vault, monkeypatch):
    from datetime import date, datetime
    from starlette.testclient import TestClient
    from kb import web
    monkeypatch.setenv("KB_NO_BACKGROUND", "1"); today = str(date.today())
    assert fetch.stated_date("2019/03/17", "2020-05-05") == "2019-03-17" and fetch.stated_date("2021-01-01", "") == "2021"
    assert fetch.stated_date("", "2019-01-01") == "" == fetch.stated_date("", today) and fetch.stated_date("", "2020-05-05") == "2020-05-05"
    with db.tx() as c:
        assert c.execute("SELECT now()::timestamp t").fetchone()["t"].hour in {datetime.now().hour, (datetime.now().hour - 1) % 24}
        a, b = (W.add(c, f"https://a.org/{x}", x)[0] for x in ("Aaa", "Bbb"))
        assert str(c.execute("SELECT added FROM works WHERE id = %s", (a,)).fetchone()["added"]) == today
        c.execute("UPDATE works SET published = '2020-02-03', published_precision = 'day', added = '2024-05-06' WHERE id = %s", (a,))
    t = TestClient(web.app, base_url="http://localhost"); edit = dict(title="Bbb", status="inbox", rating="", started="", finished="", authors="")
    post = lambda p: t.post(f"/item/{b}", data=edit | {"published": p}, headers={"origin": "http://localhost"}, follow_redirects=False).status_code
    assert post("2021") == 303 and post("last week") == 400 and post("2021-13-40") == 400
    assert "Published 2021 " in t.get(f"/item/{b}").text.replace("\n", " ")
    pos = lambda s: (lambda h: h.index(">Aaa<") < h.index(">Bbb<"))(t.get("/inbox?sort=" + s).text)
    assert pos("published-old") and not pos("published-new") and pos("added-old") and not pos("added-new") and t.get("/inbox?sort=x;drop").status_code == 200
    h = t.get("/inbox").text; assert "Published Feb 3, 2020" in h and "Added May 6, 2024" in h

def test_up_next(vault, monkeypatch):
    from starlette.testclient import TestClient
    from kb import web
    monkeypatch.setenv("KB_NO_BACKGROUND", "1"); t = TestClient(web.app, base_url="http://localhost")
    def names(where):
        with db.tx() as c: return "".join(r["title"] for r in c.execute(f"SELECT title FROM works WHERE {where}"))
    order = lambda: names("position IS NOT NULL ORDER BY position"); tbr = lambda: names("status = 'to-read' AND position IS NULL ORDER BY title")
    with db.tx() as c: ids = {x: W.add(c, f"https://a.org/{x}", x, "to-read" if x in "ABCD" else "inbox")[0] for x in "ABCDEFGH"}
    post = lambda u, **k: t.post(u, data={a: ids.get(v, v) if isinstance(v, str) else [ids[x] for x in v] for a, v in k.items()}, headers={"origin": "http://localhost"}, follow_redirects=False).status_code
    assert order() == "" and tbr() == "ABCD"
    assert post("/triage", id=["A", "B", "C"], act="next", back="/to-read") == 303 and order() == "ABC" and tbr() == "D"
    assert post("/queue", id="D", act="add") == 303 and order() == "ABCD" and post("/queue", id="D", before="B") == 303 and order() == "ADBC"
    assert post("/queue", id="A", after="C") == 303 and order() == "DBCA" and post("/queue", id="C", act="top") == 303 and order() == "CDBA"
    assert post("/queue", id="D", act="remove") == 303 and order() == "CBA" and tbr() == "D"
    assert post("/queue", id="E", before="A") == 400 and post("/queue", id="A", before="D") == 400 and post("/queue", id="A", before="A") == 400 and order() == "CBA"
    assert post("/triage", id=["E"], act="next") == 303 and order() == "CBAE" and post("/triage", id=["F", "G"], act="keep") == 303 and order() == "CBAE" and tbr() == "DFG"
    assert post("/item/%d" % ids["C"], only_status="reading") == 303 and order() == "BAE" and post("/queue", id="H", act="add") == 303 and order() == "BAEH"
    assert post("/triage", id=["F"], act="drop") == 303 and tbr() == "DG" and post("/add", url="https://a.org/F", back="/?edit=1", next="1") == 303 and order() == "BAEHF"
    assert post("/add", url="https://a.org/new") == 303 and order() == "BAEHF"
    db.init(); assert order() == "BAEHF"
    has = lambda u, x: f">{x}</a>" in t.get(u).text
    assert has("/to-read", "D") and not has("/to-read", "B") and has("/", "B") and not has("/", "D") and has("/?edit=1", "B") and not has("/inbox", "D")
    assert "To be read (3)" in t.get("/").text and t.get("/to-read?sort=added-old").status_code == 200

def test_icons():
    from starlette.testclient import TestClient
    from kb import web
    t = TestClient(web.app, base_url="http://localhost")
    for p in ("/favicon.svg", "/apple-touch-icon.png"): assert t.get(p).headers["content-type"].startswith("image/")

def test_triage_tab_hides_when_empty(vault, monkeypatch):
    from starlette.testclient import TestClient
    from kb import web
    monkeypatch.setenv("KB_NO_BACKGROUND", "1"); t = TestClient(web.app, base_url="http://localhost"); tab = lambda: 'href="/inbox"' in t.get("/").text.split("</nav>")[0]
    assert not tab() and "show=set-aside" in t.get("/to-read").text
    with db.tx() as c: W.add(c, "https://a.org/z", "Z")
    assert tab()

def test_add_topics(vault, monkeypatch):
    from starlette.testclient import TestClient
    from kb import web
    monkeypatch.setenv("KB_NO_BACKGROUND", "1"); t = TestClient(web.app, base_url="http://localhost")
    assert T.tidy(" AI Safety / What's next? ") == "ai-safety/whats-next" and T.tidy(" / ") == ""
    (vault / "library/ideas/n.md").write_text("n"); sync.sync_all(db.tx)
    with db.tx() as c: a, b = (W.add(c, f"https://a.org/{x}", x)[0] for x in "ab"); n = c.execute("SELECT id FROM notes").fetchone()["id"]; T.assign(c, "work", a, ["search"], "suggested")
    post = lambda **k: t.post("/tag", data=k, headers={"origin": "http://localhost"}, follow_redirects=False).status_code
    def has(i, what="work"):
        with db.tx() as c: return {r["path"]: r["state"] for r in c.execute(f"SELECT path, state FROM {what}_topics JOIN topics ON id = topic_id WHERE {what}_id = %s", (i,))}
    assert post(id=[a, b], newtopic="New Area/Sub topic", back="/inbox") == 303 and has(b) == {"new-area/sub-topic": "accepted"} and has(a) == {"new-area/sub-topic": "accepted", "search": "suggested"}
    assert post(id=[a], newtopic="Search") == 303 and has(a)["search"] == "accepted" and post(note=n, newtopic="ai") == 303 and has(n, "note") == {"ai": "accepted"}
    assert post(newtopic="x") == 400 and post(id=[a], newtopic="  ") == 400 and post(id=[a], newtopic="a//b") == 400 and post(id=[999999], newtopic="ghost") == 400
    with db.tx() as c: assert "ghost" not in T.definitions(c) and "x" not in T.definitions(c)
    for u in ("/inbox", f"/item/{a}", f"/note/{n}"): assert 'name="newtopic"' in t.get(u).text

def test_papers(vault, monkeypatch):
    from starlette.testclient import TestClient
    from kb import web
    monkeypatch.setenv("KB_NO_BACKGROUND", "1"); t = TestClient(web.app, base_url="http://localhost")
    for u in ("https://arxiv.org/abs/2401.05566", "https://openreview.net/forum?id=a", "https://www.nature.com/articles/s42256-022-00465-9", "https://onlinelibrary.wiley.com/doi/10.1111/papa.12279", "https://link.springer.com/article/10.1007/x", "https://papers.ssrn.com/sol3/papers.cfm?abstract_id=5", "https://www.nber.org/papers/w32487", "https://dl.acm.org/doi/10.1145/1"): assert fetch.PAPERS.match(u), u
    for u in ("https://arxiv.org/list/cs.AI", "https://www.nature.com/articles/d41586-024-1", "https://openai.com/index/x", "https://blog.org/arxiv.org/abs/1", "https://notarxiv.org/abs/1"): assert not fetch.PAPERS.match(u), u
    with db.tx() as c:
        p, a = W.add(c, "https://arxiv.org/abs/2401.05566", "Sleeper")[0], W.add(c, "https://a.org/blog", "Blog")[0]
        assert [r["kind"] for r in c.execute("SELECT kind FROM works ORDER BY id")] == ["paper", "article"]
    h = t.get("/inbox?kind=paper").text; assert ">Sleeper</a>" in h and ">Blog</a>" not in h
    edit = dict(title="Blog", kind="paper", status="inbox", rating="", started="", finished="", authors="", published="")
    assert t.post(f"/item/{a}", data=edit, headers={"origin": "http://localhost"}, follow_redirects=False).status_code == 303 and ">Blog</a>" in t.get("/inbox?kind=paper").text
    with db.tx() as c: c.execute("ALTER TABLE works DROP CONSTRAINT works_kind_check"); c.execute("UPDATE works SET kind = 'article'"); c.execute("ALTER TABLE works ADD CONSTRAINT works_kind_check CHECK (kind IN ('article','video','book'))")
    db.init(); db.init()
    with db.tx() as c: c.execute("UPDATE works SET kind = 'paper'")

def test_edit_everything(vault, monkeypatch, capsys):
    import sys
    from starlette.testclient import TestClient
    from kb import cli, web
    monkeypatch.setenv("KB_NO_BACKGROUND", "1"); t = TestClient(web.app, base_url="http://localhost"); H = {"origin": "http://localhost"}
    with db.tx() as c: i, j = (W.add(c, f"https://a.org/{x}", x)[0] for x in ("One", "Two")); c.execute("UPDATE works SET summary = 'old', search_terms = '{x}', processed_at = now() WHERE id = %s", (i,))
    def row(k=None):
        with db.tx() as c: return cli.details(c, k or i)
    form = dict(title="One!", subtitle="Sub", url="https://a.org/One", kind="paper", status="read", rating="4", publisher="P", isbn="978-0-19", minutes="12", published="2020", added="2024-01-02", started="2024-01-03", finished="2024-01-04", authors="Ann A\nBob B", summary="new  words\r\nhere", search_terms="a, b ,", topic=["search"], set_topics="1")
    save = lambda **k: t.post(f"/item/{i}", data=form | k, headers=H, follow_redirects=False).status_code
    assert save() == 303; w = row()
    assert [str(w[k]) for k in ("title", "subtitle", "kind", "status", "rating", "publisher", "isbn", "minutes", "added", "started", "finished")] == ["One!", "Sub", "paper", "read", "4", "P", "978019", "12", "2024-01-02", "2024-01-03", "2024-01-04"]
    assert w["summary"] == "new  words\nhere" and w["search_terms"] == ["a", "b"] and w["authors"] == ["Ann A", "Bob B"] and w["topics"] == ["search"] and w["published"] == 2020 and "Edited by you" in t.get(f"/item/{i}").text
    for bad in (dict(rating="9"), dict(minutes="x"), dict(added=""), dict(title=" "), dict(url="https://a.org/Two"), dict(url="ftp://x"), dict(kind="zine"), dict(status="lost"), dict(started="soon")): assert save(**bad) == 400, bad
    assert row() == w
    P = fetch.Page("https://a.org/One", title="Fetched", text="words " * 300, words=300, date="2019-01-02", publisher="Other", authors=["Someone Else"])  # reading the page again keeps your edits
    monkeypatch.setattr(fetch, "fetch", lambda *a: P); monkeypatch.setattr(llm, "describe", lambda *a: dict(title="", summary="generated", search_terms=["g"], topics=["ai"], new_topics=[], scores={}, partial=False))
    W.process(db.tx, i); r = row(); assert {k: r[k] for k in W.EDITABLE} == {k: w[k] for k in W.EDITABLE}
    W.process(db.tx, j); r = row(j); assert (r["title"], r["summary"], r["publisher"], r["authors"], r["topics"]) == ("Fetched", "generated", "Other", ["Someone Else"], ["ai"])
    def kb(*a): monkeypatch.setattr(sys, "argv", ["kb", *a]); monkeypatch.setattr(db, "close", lambda: None); cli.main(); return capsys.readouterr().out
    out = kb("set", "fetched", "rating=5", "topics+=search", "authors=Cy C; Dee D", "type=video"); r = row(j); assert r["rating"] == 5 and r["topics"] == ["ai", "search"] and r["authors"] == ["Cy C", "Dee D"] and r["kind"] == "video" and "Cy C; Dee D" in out
    for bad in (("set", str(j), "rating"), ("set", str(j), "colour=red"), ("set", str(j), "topics+=nope"), ("delete", str(j))):
        with pytest.raises(SystemExit): kb(*bad)
    assert kb("show", str(j)).count("video") == 1 and "deleted" in kb("delete", str(j), "--yes")
    (vault / "library/articles/One.md").write_text(f"---\nkb: {i}\n---\nhi"); (vault / "library/blogs/B.md").write_text("b"); sync.sync_all(db.tx)
    assert t.post(f"/item/{i}/delete", headers=H).status_code == 400
    with db.tx() as c: n = c.execute("SELECT id FROM notes WHERE kind = 'blog'").fetchone()["id"]
    assert t.post(f"/note/{n}", data=dict(status="draft"), headers=H, follow_redirects=False).status_code == 303
    (vault / "library/blogs/B.md").write_text("b2"); sync.sync_all(db.tx)
    with db.tx() as c: assert c.execute("SELECT status FROM notes WHERE id = %s", (n,)).fetchone()["status"] == "draft"

def test_topic_menus_are_grouped(vault, monkeypatch):
    from starlette.testclient import TestClient
    from kb import web
    monkeypatch.setenv("KB_NO_BACKGROUND", "1"); t = TestClient(web.app, base_url="http://localhost")
    assert web.tree(["ai", "ai/evals", "ai/evals/x", "search"]) == [("ai", [("ai/evals", "evals"), ("ai/evals/x", "evals › x")]), ("search", [])]
    with db.tx() as c: i = W.add(c, "https://a.org/1", "One")[0]
    h = t.get("/inbox?topic=ai/evals").text; assert '<optgroup label="ai"><option value="ai" >All ai</option>' in h and '<option value="ai/evals" selected>evals</option>' in h
    assert t.post("/tag", data=dict(id=i, picktopic="ai/evals", newtopic=""), headers={"origin": "http://localhost"}, follow_redirects=False).status_code == 303
    assert 'value="ai/evals" checked' in t.get(f"/item/{i}").text

def test_finished_page(vault, monkeypatch):
    from starlette.testclient import TestClient
    from kb import web
    monkeypatch.setenv("KB_NO_BACKGROUND", "1"); t = TestClient(web.app, base_url="http://localhost")
    with db.tx() as c: a, b, d = (W.add(c, f"https://a.org/{x}", x)[0] for x in ("Aa", "Bb", "Dd")); W.edit(c, a, dict(status="read", finished="2026-01-02", rating="4")); W.edit(c, b, dict(status="read", finished="2026-03-04"))
    h = t.get("/finished").text; assert h.index(">Bb<") < h.index(">Aa<") and ">Dd<" not in h and "Finished Jan 2, 2026" in h and "Rated 4/5" in h
    post = lambda i, act: t.post("/triage", data=dict(id=i, act=act, back="/finished"), headers={"origin": "http://localhost"}, follow_redirects=False).status_code
    assert post(d, "read") == 303 and ">Dd<" in t.get("/finished").text and ">Dd<" not in t.get("/inbox").text
    assert post(a, "keep") == 303 and ">Aa<" in t.get("/to-read").text and ">Aa<" not in t.get("/finished").text

def test_topics_have_their_own_form(vault, monkeypatch):
    from starlette.testclient import TestClient
    from kb import web
    monkeypatch.setenv("KB_NO_BACKGROUND", "1"); t = TestClient(web.app, base_url="http://localhost"); (vault / "library/ideas/n.md").write_text("n"); sync.sync_all(db.tx)
    with db.tx() as c: i = W.add(c, "https://a.org/1", "One")[0]; T.assign(c, "work", i, ["search"]); n = c.execute("SELECT id FROM notes").fetchone()["id"]
    def has(i, what="work"):
        with db.tx() as c: return {r["path"] for r in c.execute(f"SELECT path FROM {what}_topics JOIN topics ON id = topic_id WHERE {what}_id = %s", (i,))}
    post = lambda u, **k: t.post(u, data=k, headers={"origin": "http://localhost"}, follow_redirects=False).status_code
    assert post(f"/item/{i}", title="Renamed") == 303 and has(i) == {"search"}  # saving details leaves topics alone
    assert post(f"/item/{i}", set_topics="1", topic=["ai/evals"], newtopic="AI/Brand new") == 303 and has(i) == {"ai/evals", "ai/brand-new"}
    with db.tx() as c: assert c.execute("SELECT title FROM works WHERE id = %s", (i,)).fetchone()["title"] == "Renamed"
    assert post(f"/item/{i}", set_topics="1") == 303 and has(i) == set() and post(f"/item/{i}", set_topics="1", newtopic="a//b") == 400
    assert post(f"/note/{n}", set_topics="1", topic=["ai"], newtopic="fresh") == 303 and has(n, "note") == {"ai", "fresh"}
    h = t.get(f"/item/{i}").text; assert "picktopic" not in h and h.count('value="ai/evals"') == 1 and "picktopic" in t.get("/inbox").text

def test_filter_by_title(vault, monkeypatch):
    from starlette.testclient import TestClient
    from kb import web
    monkeypatch.setenv("KB_NO_BACKGROUND", "1"); t = TestClient(web.app, base_url="http://localhost")
    with db.tx() as c:
        for k, x in enumerate(("Scaling Laws for Models", "AI models that scale", "100% safe_AI")): W.add(c, f"https://a.org/{k}", x)
    hits = lambda q: [x for x in ("Scaling Laws for Models", "AI models that scale", "100% safe_AI") if f">{x}</a>" in t.get("/inbox", params=dict(q=q)).text]
    assert hits("") == hits(" ") and len(hits("")) == 3 and len(hits("MODELS")) == 2 and hits("models laws") == ["Scaling Laws for Models"]
    assert hits("%") == hits("_") == ["100% safe_AI"] and hits("zebra") == [] and "No titles match" in t.get("/inbox?q=zebra").text
    assert 'name="back" value="/inbox?q=ai+models"' in t.get("/inbox?q=ai+models").text

def test_actions(vault, monkeypatch, capsys):
    import sys
    from datetime import date, timedelta
    from starlette.testclient import TestClient
    from kb import actions as X, cli, web
    monkeypatch.setenv("KB_NO_BACKGROUND", "1"); t = TestClient(web.app, base_url="http://localhost")
    post = lambda u, **k: t.post(u, data=k, headers={"origin": "http://localhost"}, follow_redirects=False).status_code
    def status(i):
        with db.tx() as c: return c.execute("SELECT status FROM works WHERE id = %s", (i,)).fetchone()["status"]
    def acts(**k):
        with db.tx() as c: return [r["what"] for r in X.listed(c, **k)]
    with db.tx() as c: a, b, r = (W.add(c, f"https://a.org/{x}", x, s)[0] for x, s in (("Fellow", "inbox"), ("Sprint", "inbox"), ("Paper", "to-read"))); T.assign(c, "work", a, ["search"], "suggested")
    assert post("/triage", id=[a, r], act="action", back="/inbox") == 303 and (status(a), status(b), status(r)) == ("saved", "inbox", "saved") and acts() == ["Fellow", "Paper"]
    assert post("/triage", id=[a], act="action") == 303 and len(acts()) == 2 and post("/triage", id=[a], act="nap") == 400 and post("/triage", act="action") == 400
    h = t.get("/inbox").text; assert ">Fellow</a>" not in h and ">Sprint</a>" in h and "Actions (2)" in h and ">Fellow</a>" in t.get("/topic/search").text
    soon, late, far = (str(date.today() + timedelta(days=d)) for d in (3, -2, 40))
    assert post("/actions", what=" Build  it ", kind="build", due=soon, work=b) == 303 and post("/actions", what="Old", kind="other", due=late) == 303 and post("/actions", what="Far", kind="other", due=far) == 303
    assert acts() == ["Old", "Build it", "Far", "Fellow", "Paper"] and acts(kind="build") == ["Build it"] and acts(within=14) == ["Old", "Build it"]
    for bad in (dict(what=" ", kind="build"), dict(what="x", kind="nap"), dict(what="x", kind="build", due="soon"), dict(what="x", kind="build", work=99999)): assert post("/actions", **bad) == 400, bad
    h = t.get("/").text; assert "Due soon" in h and "Overdue" in h and "<b>Far</b>" not in h
    with db.tx() as c: one = {r["what"]: r["id"] for r in c.execute("SELECT id, what FROM actions")}
    assert post(f"/action/{one['Old']}", act="done") == 303 and "Old" not in acts() and acts(closed=True) == ["Old"] and "<b>Old</b>" in t.get("/actions?show=done").text
    assert post(f"/action/{one['Old']}", act="todo") == 303 and "Old" in acts() and post(f"/action/{one['Old']}", act="nap") == 400 and post("/action/99999", act="done") == 400
    assert post(f"/action/{one['Far']}", act="save", what="Near", kind="apply", due="", status="doing") == 303 and "Near" in acts(kind="apply")
    assert "<b>Build it</b>" in t.get(f"/item/{b}").text and post(f"/action/{one['Build it']}", act="delete") == 303 and status(b) == "inbox"
    assert post(f"/action/{one['Paper']}", act="delete") == 303 and status(r) == "inbox"
    with db.tx() as c: W.delete(c, a)
    assert "Fellow" in acts()
    monkeypatch.setattr(sys, "argv", ["kb", "todo", "Call", "Sam", "--due", soon]); monkeypatch.setattr(db, "close", lambda: None); cli.main(); assert f"{soon}  other  Call Sam" in capsys.readouterr().out

def test_action_notes_and_deciding_against(vault, monkeypatch):
    from starlette.testclient import TestClient
    from kb import actions as X, web
    monkeypatch.setenv("KB_NO_BACKGROUND", "1"); t = TestClient(web.app, base_url="http://localhost")
    post = lambda u, **k: t.post(u, data=k, headers={"origin": "http://localhost"}, follow_redirects=False).status_code
    def row(i):
        with db.tx() as c: return X.get(c, i)
    with db.tx() as c: a, b = X.add(c, "Residency", "apply"), X.add(c, "Essay", "other", note=" draft <b> ")
    assert row(a)["note"] is None and row(b)["note"] == "draft <b>" and "draft &lt;b&gt;" in t.get("/actions").text
    assert post(f"/action/{a}", act="dropped", note="Can't relocate") == 303 and post(f"/action/{b}", act="done", note="ignored") == 303 and row(b)["note"] == "draft <b>"
    no, yes = t.get("/actions?show=dropped").text, t.get("/actions?show=done").text
    assert "<b>Residency</b>" in no and "Can&#39;t relocate" in no and "<b>Essay</b>" not in no and "<b>Essay</b>" in yes and "<b>Residency</b>" not in yes
    with db.tx() as c: assert len(X.listed(c, closed=True)) == 2 and X.listed(c) == []
    assert post(f"/action/{a}", act="todo") == 303 and row(a)["note"] == "Can't relocate" and row(a)["closed"] is None
    assert post(f"/action/{a}", act="save", what="Residency", kind="apply", due="", status="todo", note="") == 303 and row(a)["note"] is None

def test_organizations_and_sources(vault, monkeypatch):
    from starlette.testclient import TestClient
    from kb import actions as X, tracked as P, web
    monkeypatch.setenv("KB_NO_BACKGROUND", "1"); t = TestClient(web.app, base_url="http://localhost")
    def post(u, **k): r = t.post(u, data=k, headers={"origin": "http://localhost"}, follow_redirects=False); return r.headers["location"] if r.status_code == 303 else r.status_code
    def q(s, *a):
        with db.tx() as c: return c.execute(s, a).fetchall()
    o = post("/organizations", name=" Lab  One ", url="https://www.lab.org/?utm_source=x", note="small team"); assert o.startswith("/organization/"); oid = int(o.split("/")[-1])
    assert post("/organizations", name="No site") != 400 and post("/organizations", name=" ") == 400 and post("/organizations", name="Again", url="http://lab.org") == 400 and post("/organizations", name="x", url="javascript:alert(1)") == 400
    s = post("/sources", name="Lab blog", url="https://blog.other.com/lab/", kind="", org=oid); solo = post("/sources", name="Some Channel", url="https://www.youtube.com/c/Some"); assert s.startswith("/source/") and solo.startswith("/source/")
    assert [(r["kind"], r["org_id"]) for r in q("SELECT kind, org_id FROM sources ORDER BY id")] == [("blog", oid), ("youtube", None)] and post("/sources", name="No link") == 400 and post("/sources", name="x", url="https://x.org", org=99999) == 400
    with db.tx() as c:
        ids = [W.add(c, u, n, st)[0] for u, n, st in (("https://lab.org/a", "On site", "read"), ("https://sub.lab.org/b", "On subdomain", "to-read"), ("https://blog.other.com/lab/post", "On blog", "inbox"), ("https://blog.other.com/label", "Elsewhere", "inbox"), ("https://notlab.org/c", "Lookalike", "inbox"), ("https://lab.org/z", "Dropped one", "dropped"), ("https://www.youtube.com/watch?v=abc", "By the channel", "to-read"))]
        cr = c.execute("INSERT INTO creators(name) VALUES ('some channel') RETURNING id").fetchone()["id"]; c.execute("INSERT INTO work_creators VALUES (%s, %s, 0)", (ids[-1], cr))
    h = t.get(o).text; assert all(f">{x}</a>" in h for x in ("On site", "On subdomain", "On blog", "Lab blog")) and not any(f">{x}</a>" in h for x in ("Elsewhere", "Lookalike", "Dropped one", "By the channel")) and "3 saved, 1 read" in h
    h = t.get(s).text; assert ">On blog</a>" in h and ">On site</a>" not in h and ">Lab One</a>" in h and ">By the channel</a>" in t.get(solo).text
    assert post(s, set_topics="1", topic=["ai/evals"]) == s and post(o, set_topics="1", topic=["search"], newtopic="labs") == o
    assert ">Lab blog</a>" in t.get("/sources?topic=ai").text and ">Some Channel</a>" not in t.get("/sources?topic=ai").text and ">Some Channel</a>" in t.get("/sources?kind=youtube").text and ">Lab One</a>" in t.get("/topic/labs").text
    with db.tx() as c: T.move(c, "ai/evals", "safety/evals")
    assert ">Lab blog</a>" in t.get("/topic/safety/evals").text
    assert post(o, name="Lab Two", url="https://lab.org", note="") == o and q("SELECT note FROM organizations WHERE id = %s", oid)[0]["note"] is None and ">search</a>" in t.get(o).text
    assert post("/actions", what="Apply there", kind="apply", org=oid, back=o) == o and "<b>Apply there</b>" in t.get(o).text and ">Lab Two</a>" in t.get("/actions").text and post("/actions", what="x", kind="apply", org=99999) == 400
    a = q("SELECT id FROM actions")[0]["id"]; save = dict(act="save", what="Apply there", kind="apply", due="", status="todo")
    assert post(f"/action/{a}", **save) == "/actions" and q("SELECT org_id FROM actions")[0]["org_id"] == oid and post(f"/action/{a}", org="", **save) == "/actions" and q("SELECT org_id FROM actions")[0]["org_id"] is None and post(f"/action/{a}", org=oid, **save) == "/actions"
    with db.tx() as c: home, art = W.add(c, "https://npo.org/", "Home | The NPO", triage=True)[0], W.add(c, "https://npo.org/p/a-post", "A post")[0]
    st = lambda i: q("SELECT status FROM works WHERE id = %s", i)[0]["status"]
    assert st(home) == "set-aside" and post("/triage", id=[home], act="org", back="/inbox").startswith("/inbox?undo=") and st(home) == "dropped" and ">The NPO</a>" in t.get("/organizations").text
    assert post("/triage", id=[art], act="org").startswith("/inbox?undo=") and st(art) == "dropped" and len(q("SELECT 1 FROM organizations WHERE url LIKE '%%npo.org'")) == 1
    assert post(o, act="delete") == "/organizations" and t.get(o).status_code == 400 and q("SELECT org_id FROM sources WHERE name = 'Lab blog'")[0]["org_id"] is None and q("SELECT org_id FROM actions")[0]["org_id"] is None and st(ids[0]) == "read"

def client(monkeypatch):
    from starlette.testclient import TestClient
    from kb import web
    monkeypatch.setenv("KB_NO_BACKGROUND", "1"); t = TestClient(web.app, base_url="http://localhost")
    def post(u, **k): r = t.post(u, data=k, headers={"origin": "http://localhost"}, follow_redirects=False); return r.headers["location"] if r.status_code == 303 else r.text if r.status_code == 200 else r.status_code
    def q(s, *a):
        with db.tx() as c: return c.execute(s, a or None).fetchall()
    return t, post, q

def test_same_link_is_found_again(vault, monkeypatch):
    from kb import tracked as P
    t, post, q = client(monkeypatch)
    with db.tx() as c:
        i, _ = W.add(c, "https://www.a.org/p?utm_source=x", "One", "to-read"); assert W.add(c, "http://a.org/p/")[0] == i
        W.edit(c, i, dict(url="https://new.org/p")); assert W.add(c, "https://a.org/p") == (i, False) and W.add(c, "https://www.new.org/p") == (i, False)
        j, _ = W.add(c, "https://b.org/x", "Two")
        for taken in ("https://a.org/p", "http://www.new.org/p"):
            with pytest.raises(ValueError): W.edit(c, j, dict(url=taken))
        W.edit(c, i, dict(url="https://a.org/p")); assert W.add(c, "https://new.org/p") == (i, False)
        o = P.save(c, "org", dict(name="Lab", url="https://www.lab.org")); P.save(c, "org", dict(url="https://lab.ai"), o); assert P.put(c, "org", dict(name="Other", url="http://lab.org/")) == (o, False) and P.put(c, "org", dict(name="lab", url="https://x.org")) == (o, False)
    (vault / "library/ideas/n.md").write_text("see https://new.org/p ok"); sync.sync_all(db.tx); assert [r["work_id"] for r in q("SELECT work_id FROM mentions")] == [i]
    with db.tx() as c: W.delete(c, j); assert W.add(c, "https://b.org/x")[1]

def test_add_page(vault, monkeypatch):
    t, post, q = client(monkeypatch); monkeypatch.setattr(fetch, "fetch", lambda u, x: fetch.Page(url=u, title="Blog - Big Lab"))
    assert "What is it?" in t.get("/add?as=org").text and "+ Add" in t.get("/topics").text
    at = post("/add", url="https://a.org/1", **{"as": "keep"}); assert at.startswith("/item/") and q("SELECT status FROM works")[0]["status"] == "to-read"
    h = post("/add", url="www.a.org/1/", **{"as": "next"}); assert "Already saved" in h and "To be read" in h and q("SELECT position FROM works")[0]["position"] is None
    h = post("/add", url="https://biglab.org/blog", **{"as": "org"}); assert 'value="Big Lab"' in h and 'value="https://biglab.org"' in h and not q("SELECT 1 FROM organizations")
    o = post("/add", url="https://biglab.org/blog", save="1", **{"as": "org", "name-new": "Big Lab", "url-new": "https://biglab.org", "note-new": "hm"}); assert o.startswith("/organization/") and q("SELECT note FROM organizations")[0]["note"] == "hm"
    h = post("/add", url="https://www.biglab.org/", **{"as": "org"}); assert "Already saved" in h and "Also add" not in h
    h = post("/add", url="https://biglab.org/", **{"as": "source"}); assert "Already saved" in h and "Also add it as a source" in h
    assert 'name="url-new"' in post("/add", url="https://biglab.org/", anyway="1", **{"as": "source"}) and post("/add", url="https://biglab.org/", anyway="1", save="1", **{"as": "source", "name-new": "Big Lab blog", "url-new": "https://biglab.org"}).startswith("/source/")
    at = post("/add", url="https://jobs.org/9", title="A job", save="1", **{"as": "action", "what-new": "Apply", "kind-new": "apply", "org-new": o.split("/")[-1]}); assert at.startswith("/item/")
    assert [(r["kind"], r["status"], r["title"]) for r in q("SELECT * FROM works WHERE url LIKE '%%jobs%%'")] == [("action", "saved", "A job")] and [(r["what"], r["org_id"]) for r in q("SELECT * FROM actions")] == [("Apply", int(o.split("/")[-1]))]
    assert 'name="what-new"' in post("/add", url="", **{"as": "action"}) and post("/add", url="", save="1", **{"as": "action", "what-new": "Call Sam", "kind-new": "other"}) == "/actions" and post("/add", url="", **{"as": "keep"}) == 400 and post("/add", url="nope", **{"as": "org"}) == 400

def test_sorting_and_undo(vault, monkeypatch):
    t, post, q = client(monkeypatch)
    with db.tx() as c:
        a, b, d = (W.add(c, f"https://{h}/blog", f"Blog – {n}")[0] for h, n in (("www.apollo.ai", "Apollo Research"), ("b.org", "Bee"), ("d.org", "Dee"))); T.assign(c, "work", a, ["ai/evals"], "suggested"); W.set_status(c, d, "to-read"); W.place(c, [d], end=True)
    row = lambda i: q("SELECT status, kind, position FROM works WHERE id = %s", i)[0]; state = lambda i: tuple(row(i).values())
    h = t.get("/inbox?q=apollo").text; assert f'value="keep:{a}"' in h and f"/item/{a}?from=/inbox%3Fq%3Dapollo" in h and f"as=org&amp;id={a}&amp;back=/inbox%3Fq%3Dapollo" in h
    h = t.get(f"/sort?as=org&id={a}&back=/inbox").text; assert 'value="Apollo Research"' in h and 'value="https://www.apollo.ai"' in h and t.get("/sort?as=org").status_code == 400
    at = post("/triage", id=a, act="org", back="/inbox?q=blog", **{f"name-{a}": "Apollo", f"url-{a}": "https://apollo.ai"}); n = at.split("undo=")[1]; assert at == f"/inbox?q=blog&undo={n}" and state(a)[0] == "dropped"
    assert q("SELECT name, path FROM organizations JOIN org_topics ON org_id = organizations.id JOIN topics t ON t.id = topic_id")[0] == {"name": "Apollo", "path": "ai/evals"}
    r = t.get(at); assert "moved to Organizations" in r.text and f'name="id" value="{n}"' in r.text and r.headers["cache-control"] == "no-store"
    assert post("/undo", id=n, back="/inbox?q=blog") == "/inbox?q=blog&undone=1" and state(a) == ("inbox", "article", None) and not q("SELECT 1 FROM organizations") and q("SELECT state FROM work_topics")[0]["state"] == "suggested" and post("/undo", id=n) == 400
    n = post("/triage", id=[b, d], act="action", back="/to-read", **{f"what-{b}": "Do b", f"kind-{b}": "build", f"due-{b}": "2030-01-02"}).split("undo=")[1]
    assert state(b) == state(d) == ("saved", "action", None) and {(r["what"], r["kind"]) for r in q("SELECT * FROM actions")} == {("Do b", "build"), ("Blog – Dee", "other")} and "Already in Actions" in t.get(f"/sort?as=action&id={b}").text
    h = t.get(f"/item/{b}").text; assert "<b>Do b</b>" in h and "Add another action" in h and "Start reading" not in h and "Start notes" not in h and 'name="finished"' not in h and ">Blog – Bee</a>" not in t.get("/to-read").text + t.get("/inbox").text
    post("/undo", id=n); assert state(d) == ("to-read", "article", 1) and state(b)[0] == "inbox" and not q("SELECT 1 FROM actions")
    n = post("/triage", one=f"keep:{b}", id=[a, d], back="/inbox").split("undo=")[1]; assert state(b)[0] == "to-read" and state(a)[0] == "inbox"; post(f"/item/{b}", only_status="reading"); assert post("/undo", id=n) == 400 and state(b)[0] == "reading"
    assert post(f"/item/{b}", title="Bee", kind="action") == f"/item/{b}" and state(b) == ("saved", "action", None) and [r["what"] for r in q("SELECT what FROM actions")] == ["Bee"]
    assert post("/triage", id=b, act="keep").startswith("/inbox?undo") and state(b) == ("to-read", "article", None) and post(f"/item/{b}", status="saved") == 400
    assert post(f"/item/{a}?from=/inbox", title="Apollo blog") == f"/item/{a}?from=/inbox" and "Back to the list" in t.get(f"/item/{a}?from=/inbox").text and "evil" not in t.get(f"/item/{a}?from=//evil.org").text and 'target="_blank"' in t.get(f"/item/{a}").text

def test_merging(vault, monkeypatch):
    from kb import actions as X, merge, tracked as P
    t, post, q = client(monkeypatch); backed = []; monkeypatch.setattr(merge, "backup_first", lambda: backed.append(1))
    with db.tx() as c:
        a, b, z = W.add(c, "https://a.org/same", "Same long title", "read")[0], W.add(c, "https://b.org/same", "Same Long Title!")[0], W.add(c, "https://z.org", "Something else")[0]
        W.edit(c, a, dict(rating="4")); W.edit(c, b, dict(rating="2", minutes="9", summary="About bees", authors=["Ann"])); T.assign(c, "work", a, ["search"], "suggested"); T.assign(c, "work", b, ["search", "ai/evals"]); X.add(c, "Do it", "build", "", b); W.edit(c, b, dict(url="https://b.org/moved"))
    for n, i in (("A", a), ("B", b)): (vault / f"library/articles/{n}.md").write_text(f"---\nkb: {i}\n---\nnote {n}")
    (vault / "library/ideas/i.md").write_text("https://b.org/moved and https://a.org/same"); sync.sync_all(db.tx)
    assert "Might be the same as" in t.get("/inbox").text and "Same long title" in t.get(f"/merge?a={b}").text and "Something else" in t.get(f"/merge?a={b}&q=ELSE").text and ">Same long title<" in t.get(f"/merge?a={z}&q=https://a.org/same").text
    h = t.get(f"/merge?what=item&a={b}&b={a}").text; assert f'value="{a}" checked' in h and "Do it" in h and "library/articles/B.md" in h and not backed
    assert post("/merge", what="item", a=b, b=99999, keep=b) == 400 and not backed
    assert post("/merge", what="item", a=b, b=a, keep=a) == f"/item/{a}" and backed
    w = q("SELECT * FROM works WHERE id = %s", a)[0]; assert (w["rating"], w["minutes"], w["summary"], w["status"], w["url"]) == (4, 9, "About bees", "read", "https://a.org/same") and not q("SELECT 1 FROM works WHERE id = %s", b)
    assert {(r["path"], r["state"]) for r in q("SELECT path, state FROM work_topics JOIN topics ON id = topic_id")} == {("search", "accepted"), ("ai/evals", "accepted")} and q("SELECT work_id FROM actions")[0]["work_id"] == a and {r["work_id"] for r in q("SELECT work_id FROM notes WHERE kind = 'article'")} == {a} and {r["work_id"] for r in q("SELECT work_id FROM mentions")} == {a}
    h = t.get(f"/item/{b}"); assert h.status_code == 200 and str(h.url).endswith(f"/item/{a}") and "note A" in h.text and "note B" in h.text
    with db.tx() as c: assert {W.add(c, u)[0] for u in ("https://a.org/same", "https://b.org/same", "https://b.org/moved")} == {a}
    (vault / "library/articles/B.md").write_text(f"---\nkb: {b}\n---\nnote B changed"); sync.sync_all(db.tx); assert len(q("SELECT 1 FROM works")) == 2 and q("SELECT work_id FROM notes WHERE title = 'B'")[0]["work_id"] == a
    with db.tx() as c: e = W.add(c, "https://e.org", "Same long title")[0]
    assert post("/not-same", id=e, back="/inbox") == "/inbox?undone=2" and "Might be the same" not in t.get("/inbox").text + t.get(f"/item/{a}").text
    with db.tx() as c:
        merge.merge(c, "item", e, a); assert W.add(c, "https://b.org/same")[0] == e and {r["new_id"] for r in c.execute("SELECT new_id FROM merged")} == {e}
        o, p = P.save(c, "org", dict(name="Lab", url="https://lab.org")), P.save(c, "org", dict(name="The Lab", url="https://lab.ai", note="n")); s = P.save(c, "source", dict(name="S", url="https://s.org", org=p)); X.add(c, "Join", "apply", org_id=p)
    assert "The Lab" in t.get(f"/merge?what=org&a={o}").text and post("/merge", what="org", a=o, b=p, keep=o) == f"/organization/{o}" and q("SELECT note FROM organizations") == [{"note": "n"}] and q("SELECT org_id FROM sources")[0]["org_id"] == o and q("SELECT org_id FROM actions WHERE what = 'Join'")[0]["org_id"] == o and str(t.get(f"/organization/{p}").url).endswith(f"/organization/{o}")

def test_old_databases_get_the_action_kind(vault):
    with db.tx() as c: i = W.add(c, "https://a.org/1", "One")[0]; c.execute("ALTER TABLE works DROP CONSTRAINT works_kind_check, ADD CONSTRAINT works_kind_check CHECK (kind IN ('article','paper','video','book'))"); c.execute("UPDATE works SET status = 'saved'")
    db.init(); db.init()
    with db.tx() as c: assert c.execute("SELECT kind FROM works WHERE id = %s", (i,)).fetchone()["kind"] == "action"
