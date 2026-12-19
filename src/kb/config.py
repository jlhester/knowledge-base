"""Settings come from kb.toml, which is private and not in git. See kb.example.toml."""
import os, tomllib
from pathlib import Path

ROOT = Path(__file__).parents[2]
FILE = Path(os.environ.get("KB_CONFIG", ROOT / "kb.toml"))
_c = tomllib.loads(FILE.read_text()) if FILE.exists() else {}

VAULT = Path(os.environ.get("KB_VAULT") or _c.get("vault", "~/vault")).expanduser()
FOLDERS = tuple(_c.get("folders", ["library", "blogs", "classes"]))
FILES = tuple(_c.get("files", []))
SET_ASIDE = {k: tuple(x) for k, x in _c.get("set_aside", {}).items()}
HOST = _c.get("host", "127.0.0.1"); PORT = _c.get("port", 8110)
ALLOWED_HOSTS = tuple(_c.get("allowed_hosts", [])) + ("127.0.0.1", "localhost")
OLLAMA = _c.get("ollama", "http://127.0.0.1:11434")
MODEL = _c.get("model", "qwen3:8b"); EMBED_MODEL = _c.get("embed_model", "qwen3-embedding:0.6b")
