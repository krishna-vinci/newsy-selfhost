-- When Newsy stored the article. Reports select on this, because feeds are
-- polled after articles are published. Existing rows stay NULL.
ALTER TABLE articles ADD COLUMN IF NOT EXISTS ingested_at TIMESTAMPTZ;
ALTER TABLE articles ALTER COLUMN ingested_at SET DEFAULT NOW();
