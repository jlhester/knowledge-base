"""One creator row per person or organization; aliases hold other spellings, usernames and personal sites."""
import re

def key(name):
    """Same person with or without middle initials: 'Stuart J. Russell' and 'Stuart Russell'."""
    w = name.replace(".", " ").casefold().split()
    return " ".join([w[0], *(x for x in w[1:-1] if len(x) > 1), w[-1]]) if len(w) > 1 else " ".join(w)

def clean(name):
    name = re.sub(r"https?://\S+|[*†‡§¶∗]+|\(.*?\)|(?<=[a-z])\d+$", "", name); name = re.sub(r"\s+", " ", name).strip(" ,;·|")
    name = re.sub(r"^((by|authors?|professor|dr)\s+|(prof|dr)\.\s*)", "", name, flags=re.I)
    name = re.sub(r",?\s+(Ph\.?D\.?|M\.?D\.?)$", "", name)
    if (m := re.fullmatch(r"([^,]+), ([^,]+)", name)) and not re.fullmatch(r"(Jr|Sr|PhD|Inc|Ltd|LLC)\.?", m[2]): name = f"{m[2]} {m[1]}"
    return name

def resolve(c, names):
    """Creator ids for these names, creating any that are new."""
    out = []
    known = None
    for raw in names:
        n = clean(raw)
        if not n or len(n) > 120: continue
        r = c.execute("SELECT creator_id id FROM creator_aliases WHERE alias = ANY(%s) LIMIT 1", ([raw.strip().casefold(), n.casefold()],)).fetchone()
        if not r:
            if known is None: known = {key(x["name"]): x["id"] for x in c.execute("SELECT id, name FROM creators ORDER BY id DESC")}
            i = known.get(key(n))
            if not i:
                i = c.execute("INSERT INTO creators(name) VALUES (%s) ON CONFLICT (name) DO UPDATE SET name = excluded.name RETURNING id", (n,)).fetchone()["id"]
                known[key(n)] = i
        else: i = r["id"]
        if i not in out: out.append(i)
    return out

def set_for(c, work_id, names):
    ids = resolve(c, names); c.execute("DELETE FROM work_creators WHERE work_id = %s", (work_id,))
    for k, i in enumerate(ids): c.execute("INSERT INTO work_creators VALUES (%s, %s, %s)", (work_id, i, k))
    c.execute("DELETE FROM creators x WHERE NOT EXISTS (SELECT 1 FROM work_creators WHERE creator_id = x.id) AND NOT EXISTS (SELECT 1 FROM creator_aliases WHERE creator_id = x.id)")

def site_owner(c, host):
    r = c.execute("SELECT name FROM creators JOIN creator_aliases ON creator_id = id WHERE alias = %s", (host,)).fetchone()
    return r and r["name"]

def alias(c, name, other):
    """Make `other` mean `name`, merging the two if both already exist."""
    keep = resolve(c, [name])[0]
    dup = c.execute("SELECT id FROM creators WHERE lower(name) = lower(%s) AND id <> %s", (other, keep)).fetchone()
    if dup:
        c.execute("INSERT INTO work_creators SELECT work_id, %s, position FROM work_creators WHERE creator_id = %s ON CONFLICT DO NOTHING", (keep, dup["id"]))
        c.execute("UPDATE creator_aliases SET creator_id = %s WHERE creator_id = %s", (keep, dup["id"])); c.execute("DELETE FROM creators WHERE id = %s", (dup["id"],))
    c.execute("INSERT INTO creator_aliases VALUES (%s, %s) ON CONFLICT (alias) DO UPDATE SET creator_id = excluded.creator_id", (other.strip().casefold(), keep))
