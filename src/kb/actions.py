"""Things to do: apply somewhere, build something. Often from a saved item, but separate from whether you've read it."""
from datetime import date
from . import works

KINDS = ("apply", "build", "other")
STATUSES = {"todo": "To do", "doing": "Doing", "done": "Done", "dropped": "Decided against"}
OPEN = "a.status IN ('todo','doing')"

def clean(what, kind, due):
    what = " ".join(str(what).split())
    if not what: raise ValueError("say what there is to do")
    if kind not in KINDS: raise ValueError(f"the type must be one of {', '.join(KINDS)}")
    try: return what, kind, date.fromisoformat(due) if due else None
    except ValueError: raise ValueError("write the due date as 2026-12-18") from None

def tidy_note(x): return str(x or "").strip()[:2000] or None

def add(c, what, kind="other", due="", work_id=None, note="", org_id=None):
    """An item that's only in Triage moves out of it, without joining the reading list."""
    what, kind, due = clean(what, kind, due)
    if work_id:
        w = c.execute("SELECT status FROM works WHERE id = %s", (work_id,)).fetchone()
        if not w: raise ValueError("no such item")
        if w["status"] in ("inbox", "set-aside", "dropped"): works.set_status(c, work_id, "saved")
    return c.execute("INSERT INTO actions(what, kind, due, work_id, note, org_id) VALUES (%s, %s, %s, %s, %s, %s) RETURNING id", (what, kind, due, work_id, tidy_note(note), org_id)).fetchone()["id"]

def add_for_items(c, ids, kind):
    """One action per item, named after it, unless it already has an open one of that type."""
    for i in ids:
        w = c.execute("SELECT title FROM works WHERE id = %s", (i,)).fetchone()
        if not w: raise ValueError("no such item")
        if not c.execute(f"SELECT 1 FROM actions a WHERE work_id = %s AND kind = %s AND {OPEN}", (i, kind)).fetchone(): add(c, w["title"], kind, "", i)

def get(c, id_):
    a = c.execute("SELECT * FROM actions WHERE id = %s", (id_,)).fetchone()
    if not a: raise ValueError("no such action")
    return a

def edit(c, id_, what, kind, due, note=""): get(c, id_); c.execute("UPDATE actions SET what = %s, kind = %s, due = %s, note = %s WHERE id = %s", (*clean(what, kind, due), tidy_note(note), id_))

def set_org(c, id_, org_id):
    """Which organization it's about, if any."""
    if org_id and not c.execute("SELECT 1 FROM organizations WHERE id = %s", (org_id,)).fetchone(): raise ValueError("no such organization")
    get(c, id_); c.execute("UPDATE actions SET org_id = %s WHERE id = %s", (org_id, id_))

def set_status(c, id_, status, note=None):
    """note: replaces the old one, unless it's None."""
    if status not in STATUSES: raise ValueError("no such state")
    get(c, id_); c.execute("UPDATE actions SET status = %(s)s, closed = CASE WHEN %(s)s IN ('done','dropped') THEN coalesce(closed, current_date) END WHERE id = %(i)s", dict(s=status, i=id_))
    if note is not None: c.execute("UPDATE actions SET note = %s WHERE id = %s", (tidy_note(note), id_))

def delete(c, id_):
    """An item that was only kept for this action goes back to Triage."""
    w = get(c, id_)["work_id"]; c.execute("DELETE FROM actions WHERE id = %s", (id_,))
    if w and c.execute("SELECT 1 FROM works WHERE id = %s AND status = 'saved' AND NOT EXISTS (SELECT 1 FROM actions WHERE work_id = %s)", (w, w)).fetchone(): works.set_status(c, w, "inbox")

def listed(c, kind=None, closed=False, work_id=None, within=None, org_id=None):
    """Soonest deadline first, then what's underway. closed: True, or just "done" or "dropped". within: only those due in that many days, or overdue."""
    which = "true" if work_id or org_id else f"NOT {OPEN}" if closed else OPEN
    return c.execute(f"""SELECT a.*, o.name org, w.title, w.url, a.due < current_date AND {OPEN} late FROM actions a LEFT JOIN works w ON w.id = a.work_id LEFT JOIN organizations o ON o.id = a.org_id WHERE {which}
        AND (%(k)s::text IS NULL OR a.kind = %(k)s) AND (%(w)s::int IS NULL OR a.work_id = %(w)s) AND (%(o)s::int IS NULL OR a.org_id = %(o)s) AND (%(s)s::text IS NULL OR a.status = %(s)s) AND (%(d)s::int IS NULL OR a.due <= current_date + %(d)s::int)
        ORDER BY {OPEN} DESC, a.closed DESC NULLS LAST, a.due NULLS LAST, a.status, a.id""", dict(k=kind, o=org_id, w=work_id, d=within, s=closed if isinstance(closed, str) else None)).fetchall()
