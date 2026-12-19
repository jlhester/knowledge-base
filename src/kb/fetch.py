"""Fetch a page without cookies or logins. Text is returned for summarizing and never saved."""
from datetime import date
import html, io, ipaddress, json, re, socket
from dataclasses import dataclass, field
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
import httpx, trafilatura
from lxml import html as LH
from pypdf import PdfReader

TRACK = re.compile(r"^(utm_.*|fbclid|gclid|gad_.*|gbraid|wbraid|shem|ref|ref_src|mc_[ce]id|si|pvs)$", re.I)
MAX = 60_000_000

def canonical(url):
    s = urlsplit(url.strip()); host = (s.hostname or "").lower()
    path, q = s.path, [(k, x) for k, x in parse_qsl(s.query) if not TRACK.match(k)]
    if host in ("arxiv.org", "www.arxiv.org", "ar5iv.labs.arxiv.org", "ar5iv.org"):
        m = re.search(r"(\d{4}\.\d{4,5})", path)
        if m: return f"https://arxiv.org/abs/{m[1]}"
    if host in ("youtu.be", "youtube.com", "www.youtube.com", "m.youtube.com"):
        vid = path.strip("/") if host == "youtu.be" else dict(q).get("v")
        if vid: return f"https://www.youtube.com/watch?v={vid}"
    if host in ("www.lesswrong.com", "www.alignmentforum.org", "forum.effectivealtruism.org") and not any(k == "commentId" for k, _ in q):
        m = re.match(r"/posts/(\w+)", path) or re.match(r"/s/\w+/p/(\w+)", path)
        if m: return f"https://{'www.lesswrong.com' if host == 'www.alignmentforum.org' else host}/posts/{m[1]}"
    path = re.sub(r"/index\.html?$", "/", path)
    if path != "/": path = path.rstrip("/")
    port = f":{s.port}" if s.port and s.port not in (80, 443) else ""
    return urlunsplit(("https" if s.scheme in ("http", "https") else s.scheme, host + port, path or "/", urlencode(q), ""))

def guard(req):
    if req.url.scheme not in ("http", "https"): raise httpx.UnsupportedProtocol("not a web address")
    for a in socket.getaddrinfo(req.url.host, None):
        if not ipaddress.ip_address(a[4][0].split("%")[0]).is_global: raise httpx.ConnectError("private address, skipped")

@dataclass
class Page:
    url: str; title: str = ""; authors: list = field(default_factory=list); publisher: str = ""; head: str = ""; date: str = ""; text: str = ""; words: int = 0; problem: str = ""; video: bool = False; minutes: int = 0; untitled: bool = False; paper: bool = False

PAPERS = re.compile(r"""^https?://(www\.|papers\.|link\.|dl\.)?(
    arxiv\.org/(abs|pdf|html)/ | openreview\.net/(forum|pdf) | doi\.org/10\. | ssrn\.com/(sol3|abstract) | nber\.org/papers/ | aclanthology\.org/\d | (bio|med)rxiv\.org/content/
  | nature\.com/articles/s\d | springer\.com/(article|chapter)/ | science\.org/doi/ | pnas\.org/doi/ | acm\.org/doi/ | (\w+\.)?wiley\.com/doi/ | sciencedirect\.com/science/article/
  | ieeexplore\.ieee\.org/(abstract/)?document/ | jmlr\.org/papers/ | proceedings\.mlr\.press/v | (proceedings|papers)\.(neurips|nips)\.cc/paper )""", re.X | re.I)

def client():
    return httpx.Client(follow_redirects=True, timeout=45, trust_env=False, event_hooks={"request": [guard]},
                        headers={"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) kb/0.1", "Accept": "text/html,application/pdf,*/*"})

def get(c, url):
    with c.stream("GET", url) as r:
        r.raise_for_status(); b = bytearray()
        for chunk in r.iter_bytes():
            b += chunk
            if len(b) > MAX: raise ValueError("file too large")
        return bytes(b), r.headers.get("content-type", ""), r.encoding

def pdf_text(b):
    r = PdfReader(io.BytesIO(b)); return r, "\n".join((p.extract_text() or "") for p in r.pages)

def meta(doc, *names):
    out = []
    for n in names:
        out = [x.strip() for x in doc.xpath(f'//meta[@name="{n}" or @property="{n}"]/@content') if x.strip()]
        if out: break
    return out

def yt(s, name):
    """One text value from a YouTube page's embedded video data."""
    if name == "title":
        m = re.search(r"<title>(.*?)(?: - YouTube)?</title>", s, re.S); return html.unescape(m[1]).strip() if m else ""
    m = re.search(rf'"{name}":("(?:[^"\\]|\\.)*")', s)
    return json.loads(m[1]) if m else ""

def ld_people(s):
    """People named as author in the page's structured data."""
    out = []
    def walk(x, top):
        if isinstance(x, list): [walk(y, top) for y in x]
        elif isinstance(x, dict):
            a = x.get("author")
            if a and top and re.search("Article|Posting|Report|Paper", str(x.get("@type"))):
                out.extend(y["name"] for y in (a if isinstance(a, list) else [a]) if isinstance(y, dict) and y.get("name") and "Organization" not in str(y.get("@type")))
            walk(x.get("@graph", []), top)
    for b in re.findall(r"<script[^>]*ld\+json[^>]*>(.*?)</script>", s, re.S):
        try: walk(json.loads(b), True)
        except ValueError: pass
    return out

def page_authors(doc, s, md):
    if a := meta(doc, "citation_author"): return a
    # Distill-style papers (distill.pub, transformer-circuits.pub) list everyone in one byline.
    for el in doc.xpath('//*[contains(concat(" ", normalize-space(@class), " "), " authors ")]')[:1]:
        t = ", ".join(x.strip() for x in el.itertext() if x.strip())
        a = [x for x in (re.sub(r"[*†‡§¶∗\d]+", "", y).strip() for y in re.split(r"[,;]|\band\b", re.split(r"Affiliations?|Published", t)[0])) if x and x.lower() not in ("authors", "author")]
        if a and all(2 <= len(x.split()) <= 5 for x in a): return a
    if a := ld_people(s): return a
    if a := [x for x in meta(doc, "author") if not x.startswith("http")]: return a if len(a) > 1 else re.split(r"\s*(?:;|,| and | & )\s*", a[0]) if not re.fullmatch(r"\w+, \w+", a[0]) else a
    return [x.strip() for x in ((md.author if md else "") or "").split(";") if x.strip()]

def stated_date(stated, guess):
    """Prefer the date a page states. A guess of January 1 or today usually comes from a footer or a clock, so leave it out."""
    if d := stated[:10].replace("/", "-"): return d[:4] if d.endswith("-01-01") else d
    return "" if guess.endswith("-01-01") or guess[:10] >= str(date.today()) else guess[:10]

def fetch(url, hint=""):
    url = canonical(url); p = Page(url)
    hint = re.sub(r"^\(\d+\)\s*", "", hint)
    try:
        with client() as c:
            if "youtube.com/watch" in url:
                p.video = True
                s = get(c, url)[0].decode("utf-8", "replace")
                p.title, p.publisher = yt(s, "title"), yt(s, "ownerChannelName")
                p.text, p.date = yt(s, "shortDescription"), yt(s, "publishDate")[:10]
                p.minutes = max(1, round(int(yt(s, "lengthSeconds") or 0) / 60))
                if not p.publisher: raise ValueError("video unavailable")
                p.head = f"Channel: {p.publisher}\nTitle: {p.title}\nDescription: {p.text[:2500]}"
                p.words = len(p.text.split())
                if p.words < 40: p.text = ""; p.problem = "video: no useful description"
                return p
            if m := re.match(r"https://(www\.lesswrong\.com|forum\.effectivealtruism\.org)/posts/(\w+)$", url):
                r = c.post(f"https://{m[1]}/graphql", json={"query": '{post(input:{selector:{_id:"%s"}}){result{title postedAt user{displayName fullName} coauthors{displayName fullName} contents{html}}}}' % m[2]})
                d = r.raise_for_status().json()["data"]["post"]["result"]
                p.title, p.date = d["title"], d["postedAt"][:10]
                p.authors = [x["fullName"] or x["displayName"] for x in [d["user"], *(d["coauthors"] or [])] if x]
                p.text = " ".join(LH.fromstring(f"<div>{d['contents']['html']}</div>").itertext()); p.words = len(p.text.split())
                return p
            b, ct, enc = get(c, url); enc = enc or "utf-8"
            if b[:5] == b"%PDF-":
                r, p.text = pdf_text(b); m = r.metadata or {}
                p.title = str(m.get("/Title") or "").strip(); p.head = p.text[:2500]
                if len(p.title) < 8 or re.search(r"\.(docx?|pdf|indd)$|^Microsoft|^untitled", p.title, re.I): p.title = ""
            else:
                s = b.decode(enc or "utf-8", "replace"); doc = LH.fromstring(re.sub(r"^\s*<\?xml[^>]*>", "", s))
                md = trafilatura.extract_metadata(s, default_url=url)
                p.title = (meta(doc, "citation_title", "og:title") or [md.title if md else ""])[0] or ""
                p.authors = page_authors(doc, s, md); p.publisher = (meta(doc, "og:site_name") or [(md.sitename if md else "") or ""])[0]
                p.paper = bool(meta(doc, "citation_title") and meta(doc, "citation_journal_title", "citation_conference_title", "citation_arxiv_id", "citation_doi"))
                p.date = stated_date((meta(doc, "citation_date", "article:published_time") or [""])[0], (md.date if md else "") or "")
                p.text = trafilatura.extract(s, include_comments=False) or ""
                if url.startswith("https://arxiv.org/abs/"):
                    abstract = (meta(doc, "citation_abstract") or [""])[0]
                    pb, _, _ = get(c, url.replace("/abs/", "/pdf/")); p.text = abstract + "\n\n" + pdf_text(pb)[1]
    except Exception as e:
        code = getattr(getattr(e, "response", None), "status_code", None)
        p.problem = f"site refused or failed (HTTP {code})" if code else f"could not read: {type(e).__name__}"
        p.text = ""
    p.words = len(p.text.split())
    if not p.problem and p.words < 150: p.problem = "too little readable text (paywall or script-only page)"; p.text = ""
    p.untitled = not p.title and (not hint or bool(re.search(r"\.pdf$", hint)))
    p.title = p.title or hint or url
    return p
