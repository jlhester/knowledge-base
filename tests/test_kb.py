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
        for t in ("works", "notes", "creators", "topics"): c.execute(f"TRUNCATE {t} CASCADE")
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
