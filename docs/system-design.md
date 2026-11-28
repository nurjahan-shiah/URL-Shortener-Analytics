# System Design: URL Shortener with Analytics

A design write-up for the URL shortener built in `app/main.py`, written
after the system was built and measured, so every claim below points at
code and numbers that actually exist in this repo. The load-test results
it cites come from `scripts/load_test.py` (see the Benchmarks section of
the README).

## 1. What the system does

- Shorten a long URL into a short code (`POST /api/shorten`), with
  optional custom alias and optional expiry.
- Redirect a short code to its long URL (`GET /{code}`) and count the
  click, recording when it happened and where the visitor came from.
- Answer analytics questions: total clicks for a code, clicks per day,
  the most-clicked links, a paginated list of all links, and an overall
  summary.
- Deactivate a link (`DELETE /api/links/{code}`) so it stops redirecting
  at once while its history survives.

## 2. Architecture

One Python process, FastAPI on top, SQLite as the only store, and an
in-memory LRU cache in front of the database on the redirect path.
There is no separate cache server, queue, or worker.

```
                    +------------------+
                    |     Client       |
                    +--------+---------+
                             | HTTP
                    +--------v---------+
                    |  FastAPI app     |
                    |  app/main.py     |
                    |                  |
                    |  rate limiter    |  (in memory, per IP,
                    |  redirect cache  |   10/min on shorten)
                    |  (in memory LRU, |  (1000 entries, 300 s TTL)
                    |   1000 entries)  |
                    +--------+---------+
                             | SQL
                    +--------v---------+
                    |  SQLite urls.db  |
                    |  urls            |
                    |  click_events    |
                    +------------------+
```

Why one process and one database: the service is small, the data fits
in a single file, and every feature in the daily plan (Days 1-15) was
built to be understood in one sitting. The cost of that simplicity is
that the process is a single point of failure and the database is the
bottleneck under write load, which the measurements in section 7
confirm. Section 8 describes what changes when that stops being
enough.

## 3. API

| Endpoint | Method | What it does | Notable status codes |
| --- | --- | --- | --- |
| `/api/shorten` | POST | Create a short link, or return the existing live one for a duplicate URL | 200, 409 alias taken, 422 bad URL, 429 rate limited |
| `/{code}` | GET | Redirect to the long URL, record a click | 307, 404 unknown code, 410 expired or deactivated |
| `/api/stats/{code}` | GET | Total clicks for a code | 404, 410 |
| `/api/stats/{code}/per-day` | GET | Click counts per UTC day, zero-filled, default last 30 days | 404, 410, 422 bad range |
| `/api/stats/top` | GET | Most-clicked live links, `limit` 1-100, default 10 | 422 bad limit |
| `/api/stats/summary` | GET | Total links, live links, total clicks, top link | 200, top link null when empty |
| `/api/links` | GET | All links, newest first, `page`/`per_page` (default 20, max 100) | 200, empty list past the end |
| `/api/links/{code}` | DELETE | Deactivate a link (soft delete) | 200, 404 |

Every response is JSON except the redirect, which is a 307. A 307
(rather than 301) matters: a 301 tells browsers and search engines the
redirect is permanent, so they cache it and stop asking the service,
which would silently stop clicks being counted. A 307 is temporary, so
every visit still hits the service and still counts.

## 4. Data model

SQLite, two tables, created on first run by `_db()` in `app/main.py`.

### `urls`

| Column | Type | Notes |
| --- | --- | --- |
| `id` | INTEGER PRIMARY KEY AUTOINCREMENT | Row id; the short code is base62 of this id |
| `long_url` | TEXT NOT NULL | The destination, stored exactly as given |
| `clicks` | INTEGER NOT NULL DEFAULT 0 | Cheap running total, incremented per redirect |
| `custom_alias` | TEXT UNIQUE | User-chosen code, null when the code is generated |
| `expires_at` | TEXT | UTC ISO timestamp, null for no expiry |
| `is_active` | INTEGER NOT NULL DEFAULT 1 | 0 after a soft delete |

### `click_events`

| Column | Type | Notes |
| --- | --- | --- |
| `id` | INTEGER PRIMARY KEY AUTOINCREMENT | |
| `url_id` | INTEGER NOT NULL | No enforced foreign key (see below) |
| `clicked_at` | TEXT NOT NULL | UTC ISO timestamp of the redirect |
| `referrer` | TEXT | From the `Referer` header, null when absent |

Index: `idx_click_events_url_time ON click_events (url_id, clicked_at)`.
Per-day counts are one query, `GROUP BY date(clicked_at)`, so the index
is what keeps that query fast as the events table grows.

Two deliberate choices in this schema:

- **Two click counters, not one.** `urls.clicks` is the cheap total
  that stats, top links and the summary all read. `click_events` is
  the append-only log that per-day counts and any future referrer
  breakdown are derived from. They agree as long as every redirect
  increments both, which the redirect handler does in the same
  connection. The trade-off is that a partial failure could split
  them; the summary deliberately reads `SUM(urls.clicks)`, not a
  `COUNT(*)` over events, so the two endpoints that report totals
  cannot disagree with each other.
- **No foreign key on `click_events.url_id`.** Rows are never hard
  deleted, so the key would almost never fire, and a redirect served
  from the cache for a row deleted out from under it still records
  its event instead of failing on a constraint. The cost is that
  nothing in the database stops an orphan event row; the application
  is the only thing keeping the two tables consistent.

## 5. How the pieces work

### Short codes

The generated code is base62 of the row id (`_encode`/`_decode`),
digits plus lowercase plus uppercase. That makes codes short (id 62
is `10`), collision-free by construction, and trivially reversible,
which is also its weakness: codes are predictable, so anyone can guess
the next link. Custom aliases (Day 2) are the user-facing answer:
a user-chosen code, validated to `[A-Za-z0-9_-]{1,64}`, stored in its
own unique column, looked up before generated codes. A taken alias,
or one that would shadow an existing generated code, returns 409.

A production shortener usually uses random codes or a hash, so codes
cannot be enumerated. Predictability was accepted here because the
service has no private links and no authentication; if links ever
became private, random codes would be the first change.

### Shorten flow

1. Pydantic validates the request: the URL must be http(s), at most
   2048 characters, with no embedded credentials, no localhost or
   internal hostname, no private or reserved IP literal, and a real
   hostname with a dot and a lettered TLD (Day 12). A bad URL is
   rejected with 422 before the handler runs, so it creates no row
   and consumes no rate-limit quota.
2. The rate limiter runs: 10 shortens per minute per IP, sliding
   window over monotonic timestamps, kept in memory. Over the limit
   returns 429 with a `Retry-After` header. The IP is the first entry
   of `X-Forwarded-For` when present, else the socket address.
3. With a custom alias, the alias is checked for conflicts and the
   row is inserted.
4. Without an alias, the handler looks for an existing live link for
   the exact URL string and returns it (Day 4), so one URL maps to
   one code. Expired or deactivated links are not reused.
5. Otherwise a row is inserted and the code is base62 of its id.

### Redirect flow

1. The in-memory LRU cache is checked first, keyed by the requested
   code, capped at 1000 entries. On a hit, the cached entry is used
   and no database read happens.
2. On a miss, the database is queried: custom alias first, then the
   generated code by decoding it to a row id. Unknown codes, including
   codes that decode to out-of-range ids, return 404.
3. The shared resolver (`_resolve`) enforces the two liveness rules
   for redirect, stats and per-day stats alike: a deactivated link
   returns 410, an expired link returns 410, and the click is never
   counted for either.
4. The click is recorded in the database: `urls.clicks` is
   incremented and one row is appended to `click_events`, in the
   same connection. The cache never serves analytics, so cached
   redirects cannot produce stale stats.
5. The response is a 307 to the long URL.

### Cache correctness

The cache saves the read, not the write: every redirect still writes
to SQLite twice (the counter and the event), even on a cache hit.
That is why the load test found redirects slower than shortens, and
it is the bottleneck to fix next (section 8).

Each cached entry carries the link's `expires_at` and a monotonic
`cached_at` stamp. An entry whose expiry has passed is evicted on
hit, and an entry older than the 300-second TTL is evicted on hit,
so a row changed in the database is picked up once the entry ages
out. Deleting a link evicts both cached keys at once, the generated
code and the custom alias, so a deactivated link stops redirecting
immediately instead of lingering until its TTL runs out. A 300-second
TTL bounds how long a wrong redirect can be served to five minutes;
a shorter TTL would revalidate sooner at the cost of more database
lookups.

### Analytics

- Per-day counts: one SQL query over `click_events`, grouped by UTC
  date, zero-filled across the requested range, capped at 365 days.
- Top links: one query over `urls`, `ORDER BY clicks DESC, id ASC`
  with a `LIMIT`, so ties resolve to the oldest link first and the
  ranking always agrees with per-link stats. Expired links are
  filtered out in the query.
- Summary: SQL aggregates (`COUNT(*)`, `SUM(clicks)`) plus the same
  top-link ranking as `/api/stats/top`, so the two endpoints agree.
  `top_link` is null when no live link exists.
- List links: one `SELECT ... ORDER BY id DESC LIMIT ? OFFSET ?`
  plus a `COUNT(*)` for the total. Offset pagination is simple and
  fits a table of this size, but it drifts if rows are inserted or
  deleted between pages; cursor pagination is the next step once the
  table grows.

### Validation and safety

Shortening is the only write that takes untrusted input, so it is
where the validation lives. The checks are deliberately DNS-free:
they judge the literal host, so a public hostname that resolves to
a private address (DNS rebinding) is still a gap, and the honest fix
is resolving and re-checking at redirect time. The rate limiter
only guards shortening; redirects and stats are not limited, because
reads are cheap and a hot link should never be throttled.

## 6. Failure modes and consistency

| Failure | What happens | Why it is acceptable here |
| --- | --- | --- |
| Process restarts | Cache and rate-limit counters are lost; SQLite survives | The cache rebuilds on demand and the database is the source of truth |
| Two processes run at once | Each has its own cache and limiter; both write one SQLite file | Works, but caches can disagree for up to the TTL and limits are per process, not global |
| A redirect's click write fails | The redirect still returns, or fails, depending on where it throws | No retry or dead-letter queue; acceptable at this scale, not in production |
| `urls.clicks` and `click_events` disagree | Totals read `urls.clicks`, per-day counts read events | The two are incremented in the same connection, so a split needs a mid-write failure |
| Duplicate URL raced twice | Both requests miss the dedup lookup and insert two rows | No unique constraint on `long_url`; a unique index would close it, at the cost of handling the race in the insert |
| Cache serves a stale redirect | At most 300 seconds, or until delete eviction | Bounded by the TTL; the trade-off is explicit in the cache design |
| SQLite write contention | Writes serialise; latency grows under concurrency | Measured in section 7; batching or a write queue is the fix |

## 7. Measured performance

From `scripts/load_test.py`, Nov 20, 2026, one uvicorn worker,
SQLite, 20 seeded links, 2000 redirects at concurrency 20 and
200 shortens at concurrency 10 (a repeat run gave the same shape:
redirects 301 req/s, p50 44 ms, p95 148 ms):

- Redirects: 289 req/s, mean 60 ms, p50 46 ms, p95 153 ms,
  p99 228 ms, max 323 ms; 2000 of 2000 ok, all 307.
- Shortens: mean 28 ms, p50 23 ms, p95 67 ms, p99 118 ms,
  max 144 ms; 200 of 200 ok, all 200.
- Overall: 318 req/s over 6.91 s.

The headline: redirects are slower than shortens even though the
redirect is served from the in-memory cache, because every redirect
still writes to SQLite twice (the click counter and the click
event), and SQLite serialises those writes under concurrency, which
is what the p95 of 153 ms shows. The cache saves the read, not the
write, so the write path is the bottleneck to fix next.

## 8. What changes at 10x and 100x

In the order the measurements say to do them:

1. **Move click writes off the redirect path.** Batch click events
   in memory and flush them every second, or push them to a queue
   and let a worker write them. This is the single biggest win:
   the redirect becomes a cache hit plus one queued write, and the
   p95 should drop towards the shortens' numbers. The cost is that
   a crash loses up to a second of clicks, and stats lag the flush
   by up to a second.
2. **Replace SQLite with Postgres.** One writer, row-level locking,
   and real connection pooling, so concurrent writes stop
   serialising the way SQLite's single writer does. The schema
   barely changes; the `click_events` index already exists for the
   per-day query.
3. **Replace the in-memory cache and limiter with Redis.** Both are
   per-process today, so they reset on restart and do not share
   across replicas. Redis gives one shared cache and one shared
   rate-limit counter, and the TTL and eviction rules already
   written here map onto Redis expiry directly.
4. **Split reads from writes.** Analytics queries (per-day counts,
   top links, summary) run against a read replica, so a heavy
   analytics request cannot slow down redirects.
5. **Shard by short code.** When one Postgres instance stops being
   enough, shard `urls` and `click_events` by a hash of the code,
   so each shard owns a slice of links and their events. Global
   top-links and summary then need an aggregation step across
   shards, which is the first genuinely hard problem in this list.
6. **Add the missing production pieces.** Authentication and private
   links (which also fixes predictable codes), HTTPS and HSTS,
   request logging and metrics, a cleanup job for expired rows and
   click-event retention, and DNS re-resolution at redirect time
   to close the rebinding gap.

None of these is needed yet. The point of listing them is that each
one maps to a specific limit measured or named above, not to a
generic "scale it up" wish list.

## 9. Testing

81 tests in `tests/test_main.py` and `tests/test_load_test.py`, run
with `pytest` in a fresh virtualenv. They cover every endpoint and
status code, the cache TTL and eviction, the rate limiter, URL
validation, duplicate handling, expiry, soft delete, pagination,
per-day zero-filling, and the summary endpoint, plus the load-test
script's own statistics helpers. The load test itself runs against a
scratch database via the `URL_SHORTENER_DB` environment variable,
so benchmarking never touches the real `urls.db`.
