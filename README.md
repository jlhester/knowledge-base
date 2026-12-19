# Knowledge base

A personal library for articles, videos and books built around [Obsidian](https://obsidian.md/help/). Notes on items are added in Obsidian. Other metadata is tracked in Postgres (up next, topics, authors, etc). 
All AI work (eg article summaries) runs on a local model. Search uses the postgres db to search all the users' notes as well as item metadata.

Note: the point of this knowledge base isn't to summarize articles, it's to create a sane way to organize TBR items so a user can add their own notes and impressions. The AI article summaries are 
just to allow a user to search for a particular article or decide what to read next.

## Architecture

Each fact has one owner.

| Where | What it owns |
| --- | --- |
| Obsidian vault | Everything manually written: notes on articles and books, ideas, drafts |
| Postgres | Item metadata: status, topics, authors, ratings, dates, summaries, search terms |

```
Obsidian vault ──(one-way sync)──▶ Postgres + pgvector ◀── web page and `kb` command
                                        ▲
   bookmarks and links ──▶ fetch ──▶ local model (Ollama)
```

- **The tool only uses `library/`.** It never reads or writes anything else in the vault, and the sync never edits your notes.
- **Notes connect by number.** A note has a `kb: 142` [property](https://obsidian.md/help/properties), so you can rename it or move it within `library/`.
- **Article text is not saved.** Pages are fetched without logins, summarized, then discarded.
- **Links in your notes count.** If a library note links to another saved item, that passage shows up on the item's page.

## What you can do

- **Reading:** see what you're reading, and keep a short Up next list in your own order.
- **To be read:** everything you've kept. Pick from it to fill Up next.
- **Actions:** things to do, such as applications and projects to build, with deadlines. They can come from a saved item.
- **Organizations and Sources:** companies and nonprofits you're interested in, and blogs, podcasts and channels worth following. A source can belong to an organization, and both show what you've saved from them.
- **Finished:** everything you've read, with your ratings and notes.
- **Triage:** sort imported links into something to read, an action, an organization or a source, or drop them. You can undo a choice right after making it.
- **Duplicates:** links are checked against everything you've saved, including links that have since changed. Merge two items, organizations or sources that turn out to be the same.
- **Search:** by word and by meaning together, filtered by topic, status or kind, or limited to your own writing.
- **Topics:** nested, such as `ai-safety/evals`. Rename, merge or remove them in one place.
- **Authors:** everything by one person on one page, with other spellings and usernames merged.

**Start notes** on an item opens Obsidian on the device you're using through an [Obsidian link](https://obsidian.md/help/uri). To write from a phone or second computer, use [Obsidian Sync](https://obsidian.md/help/sync) or something similar, and keep Obsidian running on the machine that hosts this project.

## Setup

You need Linux or macOS, Docker, [uv](https://docs.astral.sh/uv/), Python 3.12 or later, and [Ollama](https://docs.ollama.com/).

```sh
cp .env.example .env                # set a database password
cp kb.example.toml kb.toml          # set where your vault is
docker compose up -d --wait
ollama pull qwen3:8b
ollama pull qwen3-embedding:0.6b
uv sync
uv run kb serve                     # http://127.0.0.1:8110
```

Add your own topics before importing links, because the model only suggests from your list:

```sh
uv run kb topics add ai-safety/evals "measuring model capabilities and dangerous behavior"
```

To keep it running on Linux, copy `deploy/kb.service` to `~/.config/systemd/user/`, then run `systemctl --user enable --now kb`.

To run the page in Docker too, see [Running in Docker](#running-in-docker).

> **The web page has no login.** Bind it to `127.0.0.1` or a private network such as a [tailnet](https://tailscale.com/docs), never a public address. It refuses unknown hostnames and changes sent from other websites.

### Importing open tabs from Chrome

Bookmark all tabs into a folder named `KB import`, wait a few seconds, then pull out just that folder. This is the macOS path. If you're signed in to Chrome, the file may be `AccountBookmarks` instead of `Bookmarks`.

```sh
mkdir -p import
jq -c '.. | objects | select(.type=="folder" and .name=="KB import")' \
  ~/Library/Application\ Support/Google/Chrome/Default/Bookmarks > import/kb-import.json
uv run kb import import/kb-import.json
```

Mail, shopping, job postings and home pages are set aside for you to check. The running service summarizes the rest one at a time.

## Running in Docker

Each push to `main` tests the code and publishes an image to `ghcr.io/jlhester/knowledge-base`. Add it to your own Compose file:

```yaml
services:
  kb:
    image: ghcr.io/jlhester/knowledge-base:latest
    environment:
      TZ: America/New_York
      KB_DSN: host=kb-db user=kb dbname=kb password=${KB_DB_PASSWORD}
    volumes:
      - ./data:/data                            # kb.toml and backups/, writable by user 1000
      - ~/MyVault/library:/vault/MyVault/library  # only this folder is shared
    ports: ["127.0.0.1:8110:8110"]
    depends_on: {kb-db: {condition: service_healthy}}
    restart: unless-stopped
  kb-db:
    image: pgvector/pgvector:pg17
    environment: {POSTGRES_USER: kb, POSTGRES_DB: kb, POSTGRES_PASSWORD: "${KB_DB_PASSWORD}"}
    volumes: ["./db:/var/lib/postgresql/data"]
    healthcheck: {test: ["CMD-SHELL", "pg_isready -U kb"], interval: 5s, retries: 10}
    restart: unless-stopped
```

In `data/kb.toml`, set `vault = "/vault/MyVault"` and point `ollama` at a machine the container can reach. Run commands with `docker exec kb kb ...`. On a server without the Obsidian app, [Obsidian Headless](https://github.com/obsidianmd/obsidian-headless) can keep the vault in sync.

## Commands

```sh
uv run kb add <url>                 # add to your reading list
uv run kb note "part of a title"    # create or find the note for an item
uv run kb show "part of a title"    # an item's details
uv run kb set 142 rating=4 kind=paper topics+=ai-safety/evals
uv run kb delete 142 --yes          # for good; dropping an item keeps a record
uv run kb todo                      # or: kb todo "Apply to X" --type apply --due 2026-12-31
uv run kb ask "what is ...?"        # answered from your library, with sources
uv run kb search "reward hacking"   # add --mine for only your own writing
uv run kb topics list               # also: add, define, rename, merge, remove, resuggest
uv run kb alias "Full Name" username
uv run kb sync                      # runs by itself while the service is up
uv run kb backup                    # also runs daily
```

## Asking questions

`kb ask` and the Ask page find the passages closest to your question, then have the local model answer from those alone, with a citation for each source. If your library doesn't cover something, it should say so. It's a small model, so check the source before relying on an answer.

### Other agents

`kb mcp` is a read-only [MCP](https://modelcontextprotocol.io/) server, so other agents can search and read the library. For Claude Code:

```sh
claude mcp add --scope user knowledge-base -- "$PWD/.venv/bin/kb" mcp
```

> An agent that runs on a cloud model sends whatever it reads to that provider, including your notes. `kb ask` stays on your machine.

## Code

| File | Purpose |
| --- | --- |
| `schema.sql` | Tables. `works` are things others made, `notes` are your files |
| `sync.py` | One-way copy of the vault, including passages and links |
| `fetch.py` | Page, PDF and video fetching, and finding authors |
| `llm.py` | Summaries, topic scoring and embeddings through Ollama |
| `works.py` | Importing, processing, status changes and notes |
| `actions.py` | Things to do |
| `tracked.py` | Organizations and sources |
| `sorting.py` | Deciding what a link is, and undoing it |
| `links.py`, `merge.py` | Finding duplicates and combining them |
| `topics.py`, `authors.py` | Editing topics, and merging author names |
| `search.py` | Full-text and [pgvector](https://github.com/pgvector/pgvector) results merged into one ranking |
| `ask.py`, `mcp_server.py` | Answering questions, and access for other agents |
| `service.py` | Vault watcher, summary queue and daily backup |
| `web.py`, `templates/` | The web page |

All of these are in `src/kb/`. Run the tests with `uv run pytest`. They use a separate, temporary database in the same Postgres container.

## Backups

Postgres holds data that exists nowhere else, so the service writes a daily dump and a plain JSON copy to `backups/db/` and keeps 14 days. Copy that folder to another disk. To restore:

```sh
docker exec -i knowledge-base-db pg_restore -U kb -d kb --clean --if-exists < backups/db/YYYY-MM-DD.dump
```

## What is kept out of git

`kb.toml`, `.env`, `import/` and `backups/`. Between them they hold your paths, password, bookmarks and reading history.

## License

[MIT](LICENSE)
