"""One-way copy of the vault into Postgres. Nothing here ever writes to the vault."""
import hashlib, logging, re
from . import config, fetch, llm, vault as v

log = logging.getLogger("kb.sync")
DIRS, FILES = config.FOLDERS, config.FILES
SKIP = ("library/templates/", "library/topics/", "library/authors/")
URL = re.compile(r"https?://[^\s)>\]\"']+")

def indexed(rel): return rel.endswith(".md") and not any(x.startswith(".") for x in rel.split("/")) and (rel in FILES or rel.split("/")[0] in DIRS and not rel.startswith(SKIP))

def paths():
    for d in DIRS:
        for p in (v.VAULT / d).rglob("*.md"):
            if p.is_file() and not p.is_symlink() and indexed(r := p.relative_to(v.VAULT).as_posix()): yield r
    for f in FILES:
        if (v.VAULT / f).is_file(): yield f

def kind_of(rel):
    for pre, k in (("library/articles/", "article"), ("library/books/", "book"), ("library/ideas/", "idea"), ("library/projects/", "project"), ("blogs/", "blog"), ("classes/", "class")):
        if rel.startswith(pre): return k
    return "note"

def sections(body):
    """(heading, text) pieces of up to about 1500 characters, split between lines."""
    head, buf, out = "", [], []
    def flush():
        t = "\n".join(buf).strip()
        if re.search(r"\w", t): out.append((head, t))
        buf.clear()
    for line in re.sub(r"data:[\w/+.-]+;base64,[A-Za-z0-9+/=]+", "", body).splitlines():
        if m := re.match(r"#{1,6} (.+)", line): flush(); head = m[1].strip(); continue
        if sum(map(len, buf)) > 1200 and not line.startswith(("\t", "  ")) or sum(map(len, buf)) > 1800: flush()
        for i in range(0, max(1, len(line)), 3000): buf.append(line[i:i + 3000])
    flush(); return out

def find_mentions(body):
    """(url, link text, heading, passage). A link on a line of its own owns the notes beneath it."""
    head, lines, out = "", body.splitlines(), []
    solo = lambda l: re.match(r"(\*\*)?(\[[^\]]+\]\(https?://|https?://\S+\s*$)", l)
    for i, l in enumerate(lines):
        if m := re.match(r"#{1,6} (.+)", l): head = m[1].strip()
        for m in URL.finditer(l):
            url = m[0].rstrip(".,;"); label = re.search(r"\[([^\]]+)\]\($", l[:m.start()]); j = i + 1
            if solo(l):
                while j < len(lines) and not re.match(r"#{1,6} ", lines[j]) and not solo(lines[j]): j += 1
            out.append((url, label[1] if label else "", head, "\n".join(lines[i:j]).strip()[:4000]))
    return out

def work_for(c, rel, pr, title):
    """The item a library note belongs to: by kb number, then URL, then title; otherwise a new one."""
    m = re.fullmatch(r"\d+", str(pr.get("kb") or ""))
    if m and (r := c.execute("SELECT id FROM works WHERE id = %s", (int(m[0]),)).fetchone()): return r["id"]
    url = fetch.canonical(str(pr["url"])) if str(pr.get("url") or "").startswith("http") else None
    if url and (r := c.execute("SELECT id FROM works WHERE url = %s", (url,)).fetchone()): return r["id"]
    k = kind_of(rel)
    if r := c.execute("SELECT id FROM works WHERE lower(title) = lower(%s) AND (kind = 'book') = (%s = 'book')", (title, k)).fetchone(): return r["id"]
    return c.execute("INSERT INTO works(kind, title, url, status, started, processed_at) VALUES (%s, %s, %s, 'reading', current_date, CASE WHEN %s::text IS NULL THEN now() END) RETURNING id", (k, title, url, url)).fetchone()["id"]

def sync_note(c, rel, force=False):
    text = (v.VAULT / rel).read_text(errors="replace").replace("\0", ""); h = hashlib.sha256(text.encode()).hexdigest()
    row = c.execute("SELECT * FROM notes WHERE path = %s", (rel,)).fetchone()
    if row and row["content_hash"] == h and not row["deleted_at"] and not force: return False
    try: pr = v.props(text)
    except Exception: pr = {}
    body = v.split(text)[1]; title = rel.rsplit("/", 1)[-1][:-3]; kind = kind_of(rel)
    nid = row and row["id"]
    if not nid and (m := re.fullmatch(r"note-(\d+)", str(pr.get("kb") or ""))):  # renamed or moved, by its id
        r = c.execute("SELECT id, path FROM notes WHERE id = %s", (int(m[1]),)).fetchone()
        if r and not (v.VAULT / r["path"]).exists(): nid = r["id"]
    if not nid and body.strip():  # renamed or moved, recognized by identical text
        for r in c.execute("SELECT id, path FROM notes WHERE content_hash = %s", (h,)):
            if not (v.VAULT / r["path"]).exists(): nid = r["id"]; break
    wid = work_for(c, rel, pr, title) if kind in ("article", "book") else None
    if nid: c.execute("UPDATE notes SET path=%s, kind=%s, title=%s, work_id=%s, body=%s, content_hash=%s, indexed_at=now(), deleted_at=NULL WHERE id=%s", (rel, kind, title, wid, body, h, nid))
    else: nid = c.execute("INSERT INTO notes(path, kind, title, work_id, body, content_hash) VALUES (%s,%s,%s,%s,%s,%s) RETURNING id", (rel, kind, title, wid, body, h)).fetchone()["id"]
    c.execute("DELETE FROM chunks WHERE note_id = %s", (nid,)); c.execute("DELETE FROM mentions WHERE note_id = %s", (nid,)); c.execute("DELETE FROM links WHERE from_note = %s AND origin = 'wikilink'", (nid,))
    for i, (hd, t) in enumerate(sections(body)): c.execute("INSERT INTO chunks(note_id, position, heading, text, origin) VALUES (%s,%s,%s,%s,'mine')", (nid, i, hd, t))
    if kind != "note":
        for i, (url, label, hd, passage) in enumerate(find_mentions(body)):
            u = fetch.canonical(url)
            r = c.execute("SELECT id FROM works WHERE url = %s", (u,)).fetchone()
            if not r:
                name = label if len(label) > 6 else u
                r = c.execute("INSERT INTO works(title, url, status, processed_at) VALUES (%s, %s, 'mentioned', now()) RETURNING id", (name, u)).fetchone()
            if r["id"] != wid: c.execute("INSERT INTO mentions VALUES (%s,%s,%s,%s,%s)", (r["id"], nid, i, hd, passage))
    for t in {m.split("/")[-1].strip() for m in re.findall(r"\[\[([^\]|#]+)", body)}:
        c.execute("INSERT INTO links(from_note, to_note, origin) SELECT %s, id, 'wikilink' FROM notes WHERE title = %s AND id <> %s LIMIT 1 ON CONFLICT DO NOTHING", (nid, t, nid))
    return True

def index_work(c, wid):
    """One generated passage per item, so it can be found before you've written anything."""
    w = c.execute("SELECT * FROM works WHERE id = %s", (wid,)).fetchone(); c.execute("DELETE FROM chunks WHERE work_id = %s", (wid,))
    if w["status"] in ("dropped", "set-aside"): return
    names = [r["name"] for r in c.execute("SELECT name FROM work_creators JOIN creators ON id = creator_id WHERE work_id = %s ORDER BY position", (wid,))]
    text = "\n".join(x for x in (w["subtitle"], ", ".join(names[:30]), w["summary"], ", ".join(w["search_terms"])) if x) or w["title"]
    c.execute("INSERT INTO chunks(work_id, heading, text, origin) VALUES (%s,%s,%s,'generated')", (wid, w["title"], text))

def sync_all(tx, force=False):
    seen, n = set(), 0
    for rel in sorted(paths()):
        seen.add(rel)
        with tx() as c: n += sync_note(c, rel, force)
    if not seen: raise RuntimeError(f"no notes found under {v.VAULT}; not treating that as deletion")
    with tx() as c:
        gone = [r["id"] for r in c.execute("SELECT id, path FROM notes WHERE deleted_at IS NULL") if r["path"] not in seen]
        if gone:
            c.execute("UPDATE notes SET deleted_at = now() WHERE id = ANY(%s)", (gone,)); c.execute("DELETE FROM chunks WHERE note_id = ANY(%s)", (gone,)); c.execute("DELETE FROM mentions WHERE note_id = ANY(%s)", (gone,))
        for r in c.execute("SELECT id FROM works w WHERE status NOT IN ('dropped','set-aside') AND NOT EXISTS (SELECT 1 FROM chunks WHERE work_id = w.id)").fetchall(): index_work(c, r["id"])
    return n, len(gone)

def embed_pending(tx, limit=10_000):
    done = 0
    while done < limit:
        with tx() as c:
            rows = c.execute("SELECT id, heading, text FROM chunks c WHERE NOT EXISTS (SELECT 1 FROM embeddings WHERE chunk_id = c.id AND model = %s) ORDER BY id LIMIT 32", (llm.EMBED,)).fetchall()
        if not rows: break
        vecs = llm.embed([f"{r['heading']}\n{r['text']}" for r in rows])
        with tx() as c:
            for r, x in zip(rows, vecs): c.execute("INSERT INTO embeddings SELECT id, %s, %s::vector FROM chunks WHERE id = %s ON CONFLICT DO NOTHING", (llm.EMBED, str(x), r["id"]))
        done += len(rows)
    return done
