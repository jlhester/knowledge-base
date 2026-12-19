import re
SLUG = re.compile(r"[a-z0-9][a-z0-9-]*(/[a-z0-9][a-z0-9-]*)*")
class TopicError(ValueError): pass

def tidy(name):
    """What someone types, as a topic name: 'AI Safety / Honesty' becomes ai-safety/honesty."""
    return "/".join(re.sub(r"[^a-z0-9]+", "-", p.replace("'", "").replace("’", "").lower()).strip("-") for p in name.strip().strip("/").split("/"))

def definitions(c): return {r["path"]: r["definition"] for r in ordered(c)}

def ordered(c):
    rows = {r["path"]: r for r in c.execute("SELECT * FROM topics")}
    return sorted(rows.values(), key=lambda r: [(rows["/".join(p)]["position"], p[-1]) for p in (r["path"].split("/")[:i] for i in range(1, r["path"].count("/") + 2))])

def ensure(c, path, definition=""):
    """Create a topic and any missing parents; returns its id."""
    if not SLUG.fullmatch(path): raise TopicError(f"'{path}' is not valid: use lowercase letters, digits and dashes, with / for subtopics")
    r = c.execute("SELECT id FROM topics WHERE path = %s", (path,)).fetchone()
    if r: return r["id"]
    parent = ensure(c, path.rsplit("/", 1)[0]) if "/" in path else None
    return c.execute("INSERT INTO topics(path, parent_id, definition, position) VALUES (%s, %s, %s, (SELECT coalesce(max(position), 0) + 1 FROM topics)) RETURNING id", (path, parent, definition)).fetchone()["id"]

def family(c, path):
    return c.execute("SELECT id, path, definition FROM topics WHERE path = %s OR starts_with(path, %s) ORDER BY length(path)", (path, path + "/")).fetchall()

def move(c, old, new):
    """Rename, or merge if the new name exists. Subtopics come along."""
    fam = family(c, old)
    if not fam: raise TopicError(f"no topic '{old}'")
    if new == old or new.startswith(old + "/"): raise TopicError("a topic can't move inside itself")
    for t in fam:
        target = new + t["path"][len(old):]
        to = ensure(c, target); c.execute("UPDATE topics SET definition = %s WHERE id = %s AND definition = ''", (t["definition"], to))
        for tab, col in (("work_topics", "work_id"), ("note_topics", "note_id"), ("org_topics", "org_id"), ("source_topics", "source_id")):
            c.execute(f"INSERT INTO {tab} SELECT {col}, %s, state FROM {tab} WHERE topic_id = %s ON CONFLICT ({col}, topic_id) DO UPDATE SET state = least({tab}.state, excluded.state)", (to, t["id"]))
    remove(c, old, True)

def remove(c, path, with_subtopics=False):
    fam = family(c, path)
    if not fam: raise TopicError(f"no topic '{path}'")
    if len(fam) > 1 and not with_subtopics: raise TopicError("it has subtopics (" + ", ".join(t["path"] for t in fam[1:]) + "); move them first or include them")
    for t in reversed(fam): c.execute("DELETE FROM topics WHERE id = %s", (t["id"],))

def assign(c, what, id_, paths, state="accepted"):
    """Add topics to a 'work', 'note', 'org' or 'source'. Accepting always wins over suggesting."""
    for p in paths:
        r = c.execute("SELECT id FROM topics WHERE path = %s", (p,)).fetchone()
        if not r: raise TopicError(f"no topic '{p}'")
        c.execute(f"INSERT INTO {what}_topics VALUES (%s, %s, %s) ON CONFLICT ({what}_id, topic_id) DO UPDATE SET state = least({what}_topics.state, excluded.state)", (id_, r["id"], state))

def replace(c, what, id_, paths):
    c.execute(f"DELETE FROM {what}_topics WHERE {what}_id = %s", (id_,)); assign(c, what, id_, dict.fromkeys(paths))
