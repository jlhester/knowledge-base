CREATE EXTENSION IF NOT EXISTS vector;
-- Things other people made. Owned by this database.
CREATE TABLE IF NOT EXISTS works (
  id int GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  kind text NOT NULL DEFAULT 'article' CHECK (kind IN ('article','paper','video','book','action')),
  title text NOT NULL, subtitle text, url text UNIQUE, isbn text UNIQUE, publisher text,
  published date, published_precision text CHECK (published_precision IN ('day','year')), minutes int,
  status text NOT NULL DEFAULT 'inbox' CHECK (status IN ('inbox','to-read','reading','read','saved','dropped','set-aside')),
  priority int CHECK (priority BETWEEN 1 AND 3), rating int CHECK (rating BETWEEN 1 AND 5),
  added date NOT NULL DEFAULT current_date, started date, finished date, decided_at timestamptz,
  summary text, summary_source text, search_terms text[] NOT NULL DEFAULT '{}',
  scores jsonb, proposed_topic text, problem text, processed_at timestamptz);
CREATE INDEX IF NOT EXISTS works_status ON works(status);
-- Your order for Up next. A to-read item without a position is in To be read. (priority is no longer used.)
ALTER TABLE works ADD COLUMN IF NOT EXISTS position int;
-- Fields you changed by hand, which fetching a page again leaves alone.
ALTER TABLE works ADD COLUMN IF NOT EXISTS edited text[] NOT NULL DEFAULT '{}';
DO $$ BEGIN  -- databases made before papers had their own kind
  IF pg_get_constraintdef((SELECT oid FROM pg_constraint WHERE conname = 'works_kind_check')) NOT LIKE '%action%' THEN
    ALTER TABLE works DROP CONSTRAINT works_kind_check, ADD CONSTRAINT works_kind_check CHECK (kind IN ('article','paper','video','book','action'));
    UPDATE works SET kind = 'action' WHERE status = 'saved';
  END IF;  -- saved: the status of every item whose kind is action, since it's not for reading
  IF pg_get_constraintdef((SELECT oid FROM pg_constraint WHERE conname = 'works_status_check')) NOT LIKE '%saved%' THEN
    ALTER TABLE works DROP CONSTRAINT works_status_check, ADD CONSTRAINT works_status_check CHECK (status IN ('inbox','to-read','reading','read','saved','dropped','set-aside'));
  END IF;
END $$;
CREATE TABLE IF NOT EXISTS actions (
  id int GENERATED ALWAYS AS IDENTITY PRIMARY KEY, work_id int REFERENCES works ON DELETE SET NULL,
  kind text NOT NULL DEFAULT 'other', what text NOT NULL, due date,
  status text NOT NULL DEFAULT 'todo' CHECK (status IN ('todo','doing','done','dropped')),
  added date NOT NULL DEFAULT current_date, closed date);
ALTER TABLE actions ADD COLUMN IF NOT EXISTS note text;  -- such as why you decided against it
CREATE INDEX IF NOT EXISTS actions_work ON actions(work_id);
-- Your files. A copy of the vault's library/ folder, apart from topics and status on ideas and drafts.
CREATE TABLE IF NOT EXISTS notes (
  id int GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  path text UNIQUE NOT NULL, kind text NOT NULL, title text NOT NULL, status text,
  work_id int REFERENCES works ON DELETE SET NULL,
  body text NOT NULL, content_hash text NOT NULL, indexed_at timestamptz NOT NULL DEFAULT now(), deleted_at timestamptz);
CREATE INDEX IF NOT EXISTS notes_work ON notes(work_id);
CREATE TABLE IF NOT EXISTS mentions (
  work_id int NOT NULL REFERENCES works ON DELETE CASCADE, note_id int NOT NULL REFERENCES notes ON DELETE CASCADE,
  position int NOT NULL, heading text, passage text, PRIMARY KEY (work_id, note_id, position));
CREATE TABLE IF NOT EXISTS creators (
  id int GENERATED ALWAYS AS IDENTITY PRIMARY KEY, name text UNIQUE NOT NULL,
  kind text NOT NULL DEFAULT 'person' CHECK (kind IN ('person','organization')));
CREATE TABLE IF NOT EXISTS creator_aliases (alias text PRIMARY KEY, creator_id int NOT NULL REFERENCES creators ON DELETE CASCADE);
CREATE TABLE IF NOT EXISTS work_creators (
  work_id int REFERENCES works ON DELETE CASCADE, creator_id int REFERENCES creators ON DELETE CASCADE,
  position int NOT NULL, PRIMARY KEY (work_id, creator_id));
CREATE TABLE IF NOT EXISTS topics (
  id int GENERATED ALWAYS AS IDENTITY PRIMARY KEY, path text UNIQUE NOT NULL,
  parent_id int REFERENCES topics, definition text NOT NULL DEFAULT '', position int NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS work_topics (
  work_id int REFERENCES works ON DELETE CASCADE, topic_id int REFERENCES topics ON DELETE CASCADE,
  state text NOT NULL CHECK (state IN ('accepted','suggested')), PRIMARY KEY (work_id, topic_id));
CREATE TABLE IF NOT EXISTS note_topics (
  note_id int REFERENCES notes ON DELETE CASCADE, topic_id int REFERENCES topics ON DELETE CASCADE,
  state text NOT NULL CHECK (state IN ('accepted','suggested')), PRIMARY KEY (note_id, topic_id));
CREATE TABLE IF NOT EXISTS links (
  from_note int REFERENCES notes ON DELETE CASCADE, to_note int REFERENCES notes ON DELETE CASCADE,
  origin text NOT NULL CHECK (origin IN ('wikilink','suggested')), confidence real, evidence text,
  PRIMARY KEY (from_note, to_note, origin));
-- Places, not things to read. An organization might have no source, and a source might have no organization.
CREATE TABLE IF NOT EXISTS organizations (
  id int GENERATED ALWAYS AS IDENTITY PRIMARY KEY, name text NOT NULL, url text, note text, added date NOT NULL DEFAULT current_date);
CREATE TABLE IF NOT EXISTS sources (
  id int GENERATED ALWAYS AS IDENTITY PRIMARY KEY, name text NOT NULL, url text NOT NULL,
  kind text NOT NULL DEFAULT 'other' CHECK (kind IN ('blog','podcast','youtube','other')),
  org_id int REFERENCES organizations ON DELETE SET NULL, note text, added date NOT NULL DEFAULT current_date);
CREATE TABLE IF NOT EXISTS org_topics (
  org_id int REFERENCES organizations ON DELETE CASCADE, topic_id int REFERENCES topics ON DELETE CASCADE,
  state text NOT NULL CHECK (state IN ('accepted','suggested')), PRIMARY KEY (org_id, topic_id));
CREATE TABLE IF NOT EXISTS source_topics (
  source_id int REFERENCES sources ON DELETE CASCADE, topic_id int REFERENCES topics ON DELETE CASCADE,
  state text NOT NULL CHECK (state IN ('accepted','suggested')), PRIMARY KEY (source_id, topic_id));
ALTER TABLE actions ADD COLUMN IF NOT EXISTS org_id int REFERENCES organizations ON DELETE SET NULL;
-- Links something used to have, without http:// and www. Adding one again finds the same thing.
CREATE TABLE IF NOT EXISTS old_urls (what text NOT NULL CHECK (what IN ('item','org','source')), key text NOT NULL, id int NOT NULL, PRIMARY KEY (what, key));
-- Numbers of things that were merged into another one.
CREATE TABLE IF NOT EXISTS merged (what text NOT NULL CHECK (what IN ('item','org','source')), old_id int NOT NULL, new_id int NOT NULL, PRIMARY KEY (what, old_id));
-- Items with the same title that you've said are different. a is the lower number.
CREATE TABLE IF NOT EXISTS not_same (a int NOT NULL REFERENCES works ON DELETE CASCADE, b int NOT NULL REFERENCES works ON DELETE CASCADE, PRIMARY KEY (a, b));
CREATE TABLE IF NOT EXISTS undos (id int GENERATED ALWAYS AS IDENTITY PRIMARY KEY, made timestamptz NOT NULL DEFAULT now(), message text NOT NULL, state jsonb NOT NULL);
-- Search: passages from your notes, plus one generated passage per work.
CREATE TABLE IF NOT EXISTS chunks (
  id int GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  note_id int REFERENCES notes ON DELETE CASCADE, work_id int REFERENCES works ON DELETE CASCADE,
  position int NOT NULL DEFAULT 0, heading text NOT NULL DEFAULT '', text text NOT NULL,
  origin text NOT NULL CHECK (origin IN ('mine','generated')),
  tsv tsvector GENERATED ALWAYS AS (setweight(to_tsvector('english', heading), 'A') || to_tsvector('english', text)) STORED,
  CHECK (num_nonnulls(note_id, work_id) = 1));
CREATE INDEX IF NOT EXISTS chunks_tsv ON chunks USING gin(tsv);
CREATE INDEX IF NOT EXISTS chunks_note ON chunks(note_id);
CREATE INDEX IF NOT EXISTS chunks_work ON chunks(work_id);
CREATE TABLE IF NOT EXISTS embeddings (
  chunk_id int REFERENCES chunks ON DELETE CASCADE, model text, vector vector NOT NULL, PRIMARY KEY (chunk_id, model));
