"""Reading and writing vault notes. Only library/ and blogs/ are ever written."""
import json, os, re, tempfile
from pathlib import Path
import yaml
from . import config

VAULT = config.VAULT

def lib(): return VAULT / "library"

def split(text):
    """(frontmatter text or None, body)"""
    m = re.match(r"---\n(.*?)^---[ \t]*(?:\n|\Z)", text, re.S | re.M)
    return (m[1], text[m.end():]) if m else (None, text)

def props(text):
    fm, _ = split(text)
    if fm is None: return {}
    d = yaml.safe_load(fm)
    return d if isinstance(d, dict) else {}

def as_list(v):
    if v is None: return []
    if isinstance(v, str): return [x.strip().lstrip("#") for x in v.split(",") if x.strip()]
    return [str(x).lstrip("#") for x in v]

def as_names(v):
    """Names may contain commas, so a plain string is one name."""
    return [] if not v else [v] if isinstance(v, str) else [str(x) for x in v]

def yaml_list(key, items):
    if not items: return f"{key}: []\n"
    return f"{key}:\n" + "".join(f"  - {json.dumps(x, ensure_ascii=False) if re.search(r'[^A-Za-z0-9 /_-]', x) or not x[0].isalpha() else x}\n" for x in items)

def set_list(text, key, items):
    """Replace one list property, leaving every other byte of the note alone."""
    fm, body = split(text)
    if fm is None: raise ValueError("note has no properties")
    new = yaml_list(key, items)
    pat = re.compile(rf"^{re.escape(key)}:.*\n(?:[ \t]+.*\n|- .*\n)*", re.M)
    fm2 = pat.sub(lambda _: new, fm, count=1) if pat.search(fm) else fm + new
    return f"---\n{fm2}---\n{body}"

def write(path, text):
    path = Path(path).resolve()
    if not any(path.is_relative_to((VAULT / d).resolve()) for d in ("library", "blogs")):
        raise PermissionError(f"refusing to write outside library/ and blogs/: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".kb-")
    with os.fdopen(fd, "w") as f: f.write(text)
    os.chmod(tmp, path.stat().st_mode & 0o777 if path.exists() else 0o644)
    os.replace(tmp, path)

def items():
    """Notes that can carry topics."""
    for d in ("library", "blogs"):
        for p in sorted((VAULT / d).rglob("*.md")):
            if (lib() / "templates") in p.parents or (lib() / "topics") in p.parents: continue
            if split(p.read_text())[0] is not None: yield p
