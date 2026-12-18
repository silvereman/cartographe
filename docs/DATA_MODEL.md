# Cartographe — Data Model (Postgres, relational)

Versioned snapshots + cross-version diffing are the core feature, so the graph is stored as
relational `nodes`/`edges` (not a JSONB blob). `networkx` loads a crawl's rows into a DiGraph
on demand for diffing and for rendering the viewer.

```sql
-- A network = one operator's USSD service we map.
CREATE TABLE networks (
  id          BIGSERIAL PRIMARY KEY,
  name        TEXT NOT NULL,            -- "Orange Money BF"
  country     TEXT NOT NULL DEFAULT 'BF',
  operator    TEXT NOT NULL,            -- "Orange" | "Moov" | "Telecel"
  root_code   TEXT NOT NULL,            -- "*128#"
  dummy_msisdn TEXT,                    -- valid-looking fake number for field traversal
  dummy_amount INT,                     -- mid-range amount above known minimums
  mask_config JSONB,                    -- per-network state_hash / redaction tuning
  created_at  TIMESTAMPTZ DEFAULT now()
);

-- The set of USSD root codes one operator exposes (docs/ENTRYPOINT_DISCOVERY.md). Operators
-- spread services across MANY roots (Moov *128#/*555#/*101#/*200#), so a network owns a set of
-- these. `networks.root_code` stays the PRIMARY/display root (crawls + diffs still key on it);
-- extra roots discovered by a sweep live here. Aliases (two codes -> one menu, deduped by
-- discovered_state_hash) point at their canonical row via alias_of and are never deep-crawled.
CREATE TABLE entry_points (
  id          BIGSERIAL PRIMARY KEY,
  network_id  BIGINT REFERENCES networks(id),
  code        TEXT NOT NULL,            -- "*555#"
  alias_of    BIGINT REFERENCES entry_points(id),  -- NULL = canonical root; else the code it aliases
  is_deep_crawled BOOLEAN NOT NULL DEFAULT true,   -- false for aliases / field-only roots
  discovered_state_hash TEXT,           -- the dedup key; NULL for a backfilled, never-swept root
  first_seen_crawl_id BIGINT REFERENCES crawls(id),
  last_verified_at TIMESTAMPTZ DEFAULT now(),      -- when a sweep last re-saw this code live
  created_at  TIMESTAMPTZ DEFAULT now(),
  UNIQUE (network_id, code)
);

-- A change in a network's ROOT SET between two sweeps -- a new root appearing = the operator
-- launched a service line, a first-class "what changed" signal alongside menu diffs (§6).
CREATE TABLE entry_point_diffs (
  id          BIGSERIAL PRIMARY KEY,
  network_id  BIGINT REFERENCES networks(id),
  added       JSONB,                    -- [{code, is_alias}]
  removed     JSONB,                    -- reserved; sweeps don't emit removals yet (transient dials)
  summary     TEXT,                     -- French, human-readable
  created_at  TIMESTAMPTZ DEFAULT now()
);

-- One crawl run = one snapshot of the whole tree.
CREATE TABLE crawls (
  id          BIGSERIAL PRIMARY KEY,
  network_id  BIGINT REFERENCES networks(id),
  device_id   TEXT,                     -- which phone ran it
  sim_msisdn  TEXT,                     -- label only, redacted/optional
  pass_number INT NOT NULL DEFAULT 1,
  status      TEXT NOT NULL DEFAULT 'running',  -- running | partial | complete | failed
  protocol_version INT NOT NULL DEFAULT 1,
  started_at  TIMESTAMPTZ DEFAULT now(),
  finished_at TIMESTAMPTZ
);

-- Screen content, stored ONCE per unique (state_hash, screen_text) pair. state_hash masks
-- ALL amounts (incl. catalog prices), so the SAME hash can legitimately carry DIFFERENT
-- screen_text over time (a promo price changed) -- keying on the pair creates a new variant
-- row instead of overwriting, which is exactly what the diff job's "changed" case needs.
CREATE TABLE state_contents (
  id          BIGSERIAL PRIMARY KEY,
  state_hash  TEXT NOT NULL,            -- sha256 of masked static text + option structure
  screen_text TEXT,                     -- REDACTED static text only
  kind        TEXT NOT NULL,            -- MENU|AMOUNT_FIELD|PHONE_FIELD|PIN_GATE|CONFIRMATION|INFO_LEAF|PENDING_AI
  is_terminal BOOLEAN NOT NULL DEFAULT false,
  screenshot_url TEXT,                  -- only for PENDING_AI, post-redaction
  first_seen_crawl_id BIGINT REFERENCES crawls(id),
  created_at  TIMESTAMPTZ DEFAULT now(),
  UNIQUE (state_hash, screen_text)
);
CREATE INDEX ON state_contents (state_hash);

-- A thin per-crawl pointer: which path, in which crawl, pointed at which content variant.
CREATE TABLE nodes (
  id          BIGSERIAL PRIMARY KEY,
  crawl_id    BIGINT REFERENCES crawls(id),
  network_id  BIGINT REFERENCES networks(id),
  path        TEXT NOT NULL,            -- "*128#>3>2" (root-relative input path)
  state_content_id BIGINT REFERENCES state_contents(id),
  note        TEXT,                     -- e.g. "input_rejected" -- crawl/path-specific, not content
  copied_forward BOOLEAN NOT NULL DEFAULT false,  -- true = carried over from a prior crawl by a patch upload, not re-dialed this crawl
  UNIQUE (crawl_id, path)
);
CREATE INDEX ON nodes (crawl_id);

-- A traversal between two states within a crawl. The crawler emits edges keyed on PATH +
-- target STATE_HASH (not node ids, which don't exist until ingest), so we store those directly.
CREATE TABLE edges (
  id            BIGSERIAL PRIMARY KEY,
  crawl_id      BIGINT REFERENCES crawls(id),
  from_path     TEXT NOT NULL,          -- the parent node's path, e.g. "*128#>2"
  input         TEXT NOT NULL,          -- "3" (menu digit) or "500"/"<MSISDN>" (field input)
  to_state_hash TEXT,                   -- target state; null only for a not-yet-resolved edge
  is_loop       BOOLEAN NOT NULL DEFAULT false  -- true = back-edge to an already-seen state
);
CREATE INDEX ON edges (crawl_id);

-- The cross-crawl AI cache. Keyed on state, NOT on a specific crawl, so it persists.
CREATE TABLE annotations (
  id          BIGSERIAL PRIMARY KEY,
  state_hash  TEXT UNIQUE NOT NULL,
  kind        TEXT NOT NULL,
  action      TEXT NOT NULL,           -- type | stop
  dummy_kind  TEXT,                    -- amount | phone | null
  then_       TEXT NOT NULL,           -- continue | terminal
  confidence  REAL NOT NULL,
  needs_review BOOLEAN NOT NULL DEFAULT false,
  reason      TEXT,
  model       TEXT,                    -- "claude-haiku-4-5-20251001"
  protocol_version INT NOT NULL DEFAULT 1,
  decided_at  TIMESTAMPTZ DEFAULT now()
);

-- Computed delta between two COMPLETE snapshots of a network. The product.
CREATE TABLE diffs (
  id          BIGSERIAL PRIMARY KEY,
  network_id  BIGINT REFERENCES networks(id),
  crawl_a     BIGINT REFERENCES crawls(id),   -- older complete snapshot
  crawl_b     BIGINT REFERENCES crawls(id),   -- newer complete snapshot
  added       JSONB,                   -- nodes/paths present in b, absent in a
  removed     JSONB,                   -- present in a, absent in b
  changed     JSONB,                   -- same path, different static text
  created_at  TIMESTAMPTZ DEFAULT now()
);

-- Overnight observability: progress pings from the crawler. crawl_id/job_id/device_id are all
-- nullable because a device now heartbeats DURING a job, before its crawl row exists.
CREATE TABLE heartbeats (
  id          BIGSERIAL PRIMARY KEY,
  crawl_id    BIGINT REFERENCES crawls(id),   -- nullable: a live ping has no crawl yet
  job_id      BIGINT REFERENCES jobs(id),
  device_id   BIGINT REFERENCES devices(id),
  nodes_done  INT,
  frontier_left INT,
  last_screen_kind TEXT,
  ts          TIMESTAMPTZ DEFAULT now()
);

-- ==== M6 control plane: the backend drives a firmware-grade device fleet ====================

-- A managed crawler phone. Install once, never touch; re-registers on every poll.
CREATE TABLE devices (
  id            BIGSERIAL PRIMARY KEY,
  device_uid    TEXT UNIQUE,               -- stable install id from the app
  label         TEXT,
  app_version   TEXT,
  operators     TEXT,                       -- CSV of detected SIM operators
  battery_pct   INT,
  charging      BOOLEAN,
  paused        BOOLEAN DEFAULT false,      -- kill switch: skip job leasing
  registered_at TIMESTAMPTZ DEFAULT now(),
  last_seen_at  TIMESTAMPTZ DEFAULT now()
);

-- One unit of crawl work the backend issues to a device. LEASE SEMANTICS = peek-then-pop at
-- fleet level: leased -> uploaded only once the result is ingested; an expired lease is re-issued.
CREATE TABLE jobs (
  id            BIGSERIAL PRIMARY KEY,
  network_id    BIGINT REFERENCES networks(id),
  device_id     BIGINT REFERENCES devices(id),
  kind          TEXT DEFAULT 'full',        -- full | patch
  config        JSONB,                      -- the CrawlConfig JSON, run verbatim by the device
  status        TEXT DEFAULT 'queued',      -- queued|leased|running|uploaded|failed|cancelled
  cancelled     BOOLEAN DEFAULT false,      -- kill switch: device aborts at next heartbeat
  lease_expires_at TIMESTAMPTZ,
  attempts      INT DEFAULT 0,
  fail_reason   TEXT,
  crawl_id      BIGINT REFERENCES crawls(id),  -- use_alter: breaks the crawls<->jobs FK cycle
  created_at    TIMESTAMPTZ DEFAULT now(),
  updated_at    TIMESTAMPTZ DEFAULT now()
);
-- crawls gains job_id BIGINT REFERENCES jobs(id) NULL (ties an upload back to its job).

-- ==== M7 product: freshness, watchlists, alert outbox ======================================
-- state_contents gains last_verified_at TIMESTAMPTZ (refreshed on every crawl that re-observes
-- the content — "verified within 24h" is the differentiator vs stale crowdsourced maps).
-- diffs gains summary TEXT (one-line French AI summary of the delta; cached at diff creation).

-- A customer subscription: alert me when anything under path_prefix on this network changes.
CREATE TABLE watchlists (
  id            BIGSERIAL PRIMARY KEY,
  network_id    BIGINT REFERENCES networks(id),
  label         TEXT,
  path_prefix   TEXT DEFAULT '',            -- '' = whole network
  webhook_url   TEXT,
  email         TEXT,
  active        BOOLEAN DEFAULT true,
  created_at    TIMESTAMPTZ DEFAULT now()
);

-- Alert outbox: one row per (watchlist, diff). At-least-once, retried, never double-fired.
CREATE TABLE webhook_deliveries (
  id            BIGSERIAL PRIMARY KEY,
  watchlist_id  BIGINT REFERENCES watchlists(id),
  diff_id       BIGINT REFERENCES diffs(id),
  status        TEXT DEFAULT 'pending',     -- pending | sent | failed
  attempts      INT DEFAULT 0,
  last_error    TEXT,
  created_at    TIMESTAMPTZ DEFAULT now(),
  sent_at       TIMESTAMPTZ,
  UNIQUE (watchlist_id, diff_id)
);
```

## Notes
- **`annotations.state_hash` is the cache key**, decoupled from any crawl — that's what makes
  the AI cost track novelty, not crawl size.
- **`state_hash` is NOT 1:1 with `screen_text`.** `StateIdentity.maskDynamic` masks every
  currency-amount token — including catalog/promo prices, not just balances — before hashing.
  So the same `state_hash` can legitimately show up with two different `screen_text` values
  across crawls (a price changed). `state_contents` is keyed on the `(state_hash, screen_text)`
  pair for exactly this reason: re-observing an identical screen collapses to one row, but a
  price change creates a new variant rather than silently overwriting the old one.
- **Patch crawls.** A crawl whose upload sets `is_patch=true` only re-dialed a subset of
  paths (the ones a prior pass left `UNKNOWN`/`PENDING_AI`, now resolvable via the
  `annotations` cache). Ingest copies forward every untouched `nodes` row from the network's
  previous crawl — pointing at the *same* `state_content_id` — so a small patch upload still
  answers `GET /crawls/{id}/tree` with the network's full tree. `nodes.copied_forward`
  distinguishes a carried-forward pointer from one this crawl actually re-dialed.
- **Diff baseline rule:** only `crawls.status = 'complete'` rows are eligible as `crawl_a` /
  `crawl_b`. Enforce in the diff job, not the schema. "Changed" (§10 of `DESIGN.md`) means
  same `path`, different `state_content_id`, between two complete snapshots.
- **On-device** the crawler keeps a parallel **persisted frontier** in SQLite
  (`frontier(crawl_id, path, pushed_at)`, implemented as `SqliteFrontier` in
  `app/src/main/kotlin/com/cartographe/android/`) for crash-resume; it is *not* part of the
  backend schema — only finished nodes/edges are uploaded.
- `screen_text` is always **redacted** before it reaches this DB (`SAFETY.md` §5).
