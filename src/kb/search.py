"""Hybrid search: full-text and vector rankings merged with reciprocal rank fusion."""
import logging
from . import llm
log = logging.getLogger("kb.search")

BASE = """FROM chunks c LEFT JOIN notes n ON n.id = c.note_id LEFT JOIN works w ON w.id = coalesce(c.work_id, n.work_id)
WHERE (w.id IS NULL OR w.status NOT IN ('dropped','set-aside') OR c.note_id IS NOT NULL)
  AND (%(origin)s::text IS NULL OR c.origin = %(origin)s) AND (%(status)s::text IS NULL OR w.status = %(status)s)
  AND (%(kind)s::text IS NULL OR coalesce(w.kind, n.kind) = %(kind)s)
  AND (%(topic)s::text IS NULL OR EXISTS (SELECT 1 FROM topics t WHERE (t.path = %(topic)s OR starts_with(t.path, %(topic)s || '/')) AND
       (EXISTS (SELECT 1 FROM work_topics x WHERE x.topic_id = t.id AND x.work_id = w.id AND x.state = 'accepted')
        OR EXISTS (SELECT 1 FROM note_topics x WHERE x.topic_id = t.id AND x.note_id = n.id AND x.state = 'accepted'))))"""

def search(c, q, topic=None, status=None, kind=None, origin=None, limit=20, any_word=False):
    """any_word suits whole questions, where requiring every word would match nothing."""
    a = dict(q=q, topic=topic or None, status=status or None, kind=kind or None, origin=origin or None, model=llm.EMBED)
    tsq = "replace(plainto_tsquery('english', %(q)s)::text, '&', '|')::tsquery" if any_word else "websearch_to_tsquery('english', %(q)s)"
    text = [r["id"] for r in c.execute(f"SELECT c.id {BASE} AND c.tsv @@ {tsq} ORDER BY ts_rank_cd(c.tsv, {tsq}) DESC, c.id LIMIT 60", a)]
    vec = []
    try:
        a["v"] = str(llm.embed([q], query=True)[0])
        vec = [r["id"] for r in c.execute(f"SELECT c.id {BASE.replace('WHERE', 'JOIN embeddings e ON e.chunk_id = c.id AND e.model = %(model)s WHERE', 1)} ORDER BY e.vector <=> %(v)s::vector LIMIT 60", a)]
    except Exception as e: log.warning("meaning-based search unavailable, using words only: %s", e)
    score = {}
    for ids in (text, vec):
        for k, i in enumerate(ids): score[i] = score.get(i, 0) + 1 / (60 + k)
    top = sorted(score, key=lambda i: -score[i])[:limit * 4]
    rows = {r["id"]: r for r in c.execute("""SELECT c.id, c.heading, c.text, c.origin, n.id note_id, n.path, n.title note_title, n.kind note_kind, w.id work_id, w.title work_title, w.status, w.position, w.url, coalesce(w.kind, n.kind) kind
        FROM chunks c LEFT JOIN notes n ON n.id = c.note_id LEFT JOIN works w ON w.id = coalesce(c.work_id, n.work_id) WHERE c.id = ANY(%s)""", (top,))}
    out, per = [], {}
    for i in top:  # at most two passages from the same item
        r = rows[i]
        k = r["work_id"] and ("w", r["work_id"]) or ("n", r["note_id"])
        if per.get(k, 0) < 2: per[k] = per.get(k, 0) + 1; out.append(r | {"score": score[i]})
    return out[:limit]
