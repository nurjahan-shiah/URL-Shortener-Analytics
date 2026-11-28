# URL Shortener with Analytics

A scalable URL shortener built in small daily commits as big-tech interview prep.
The point is not just a working shortener, it's the design decisions, trade-offs,
and measurements recorded along the way, so you can talk about them in an interview.

**Status:** In progress, one feature per day, pushed daily.
Day 16 is done (Nov 28, 2026). The project is finished when every item below is
checked off, which should be around Nov 29, 2026 if no day is missed.

## What it does so far
- `POST /api/shorten`, takes a long URL, returns a short code
- `POST /api/shorten` rejects unsafe targets with 422: non-http(s)
  schemes, embedded credentials, localhost and internal hostnames,
  private or reserved IP literals, bare hostnames and URLs over
  2048 characters, and a rejected URL creates no row and consumes
  no rate-limit quota
- `POST /api/shorten` with `custom_alias`, takes a user-chosen code instead
- `POST /api/shorten` with `expires_in_seconds`, sets a lifetime for the link
- `POST /api/shorten` for a URL that already has a live link returns the
  existing code instead of creating a new row
- `POST /api/shorten` is rate limited to 10 requests per minute per IP,
  further requests get 429 with a `Retry-After` header
- `GET /{code}`, redirects to the original URL and records a click
- `GET /{code}` for a hot link is served from an in-memory LRU cache, so the
  redirect avoids a database lookup while clicks are still counted in SQLite;
  each cached entry lives at most 300 seconds, then it is revalidated
  against the database, and deactivating a link evicts it from the cache
  at once, so a deleted link stops redirecting immediately
- `GET /{code}` for an expired link returns 410 Gone, and the click is not counted
- `GET /{code}` records a click event (UTC timestamp, referrer from the
  `Referer` header) in the `click_events` table on every redirect
- `GET /api/stats/{code}`, total clicks for a code
- `GET /api/stats/{code}/per-day`, click counts per UTC day, zero-filled
  across the requested range, defaults to the last 30 days including today;
  `start_date` and `end_date` query params take YYYY-MM-DD dates
- `GET /api/stats/top`, the most-clicked live links, most clicks first;
  `limit` query param, default 10, max 100
- `DELETE /api/links/{code}`, deactivates a link (soft delete). The link
  then returns 410 Gone on redirect and stats, is left out of top links,
  and shortening the same URL again creates a fresh link
- `GET /api/links`, lists every link, newest first, paginated with
  `page` and `per_page` query params, default 20 per page, max 100;
  each entry carries short_code, long_url, clicks, active and expires_at,
  and the response carries total and total_pages
- `GET /api/stats/summary`, overall analytics in one call: total links,
  live links, total clicks, and the most-clicked live link (null when
  there is no live link)

## Stack
Python, FastAPI, SQLite (for now; a caching layer arrives in Week 2).

## Run it
```bash
pip install -r requirements.txt
uvicorn app.main:app
```

## Run tests
```bash
pytest
```

## Benchmarks
Run the load test yourself. It starts its own server on a scratch
database, so it never touches the real `urls.db`:
```bash
python scripts/load_test.py --serve
```
Results from Nov 20, 2026, on this VM, one uvicorn worker, SQLite,
20 seeded links, 2000 redirects at concurrency 20 and 200 shortens
at concurrency 10 (a repeat run gave the same shape: redirects
301 req/s, p50 44 ms, p95 148 ms):
- Redirects: 289 req/s, mean 60 ms, p50 46 ms, p95 153 ms, p99 228 ms,
  max 323 ms; 2000 of 2000 ok, all 307
- Shortens: mean 28 ms, p50 23 ms, p95 67 ms, p99 118 ms, max 144 ms;
  200 of 200 ok, all 200
- Overall: 318 req/s over 6.91 s

What the numbers mean: redirects are slower than shortens even though
the redirect is served from the in-memory cache, because every redirect
still writes to SQLite twice (the click counter and the click event),
and SQLite serialises those writes under concurrency, which is what
the p95 of 153 ms shows. The cache saves the read, not the write, so
the write path is the bottleneck to fix next, for example by batching
click writes or moving them off the redirect path.

## System design
The full design write-up is in [docs/system-design.md](docs/system-design.md):
architecture, API, data model, how each piece works, failure modes,
the measured numbers above, and what changes at 10x and 100x traffic,
in the order the measurements say to do them.

## Daily build plan (one feature + tests per day)
- [x] Day 1, Core API: shorten, redirect, click stats (Nov 3)
- [x] Day 2, Custom aliases (user-chosen code, conflict returns 409) (Nov 4)
- [x] Day 3, Link expiry (expired links return 410) (Nov 5)
- [x] Day 4, Duplicate URLs return the existing code (Nov 7)
- [x] Day 5, In-memory LRU cache in front of the database for redirects (Nov 8)
- [x] Day 6, Rate limiting on shorten (per IP) (Nov 9)
- [x] Day 7, Click events table (timestamp, referrer per click) (Nov 10)
- [x] Day 8, Per-day click counts endpoint (Nov 11)
- [x] Day 9, Top links endpoint (Nov 12)
- [x] Day 10, Deactivate / delete a link (Nov 13)
- [x] Day 11, List links with pagination (Nov 14)
- [x] Day 12, URL validation hardening + extra tests (Nov 15)
- [x] Day 13, Analytics summary endpoint (totals, top link) (Nov 16)
- [x] Day 14, Cache TTL + invalidation on delete (Nov 18)
- [x] Day 15, Load-test script + real benchmark numbers (Nov 26)
- [x] Day 16, System-design write-up (`docs/system-design.md`) (Nov 28)
- [ ] Day 17, Final polish: interview talking points, cleanup, project complete

## Design decisions (log them here as you go)
- Short codes: base62 of an auto-incrementing id, simple, collision-free, but
  predictable. Custom aliases (Day 2) are the user-facing answer to that.
- Clicks: recorded on redirect, not on shorten. Every redirect appends one
  row to `click_events` (UTC timestamp, referrer from the `Referer` header,
  null when the header is absent), so per-day counts and referrer breakdowns
  can be derived later instead of pre-aggregated. The `urls.clicks` counter
  stays as the cheap total, and the two agree. An index on
  `(url_id, clicked_at)` keeps per-link, per-day queries fast. Events are
  append-only with no enforced foreign key, so a redirect served from the
  cache for a deleted row still records its event. Keeping one row per click
  forever grows the table without bound; a retention or rollup job is the
  next step once traffic justifies it.
- Caching: hot links will be cached in front of the database; the database
  stays the source of truth.
- Unknown short codes return 404, including codes that decode to out-of-range
  ids (fixed after a test caught an OverflowError on Day 1).
- Custom aliases: stored in a unique column, looked up before generated
  codes, limited to letters, digits, hyphen and underscore, 1 to 64 chars.
  A taken alias, or an alias that would shadow an existing generated code,
  returns 409. Invalid characters return 422 from request validation.
- Link expiry: an optional `expires_in_seconds` at shorten time, stored as a
  UTC ISO timestamp in `expires_at`. The check happens in the shared resolver,
  so an expired link returns 410 on both redirect and stats, and the click
  is never counted. Expired rows are kept, not deleted, so stats history
  survives and a future cleanup job can purge them.
- Duplicate URLs: shortening a URL that already has a live link returns the
  existing code, so one URL maps to one code and no duplicate rows pile up.
  The lookup is on the exact stored URL string. An expired link is not
  reused, shortening it again creates a fresh link. A requested
  `expires_in_seconds` is ignored when an existing live link is returned,
  the response carries the existing link's expiry instead. Alias requests
  are exempt: a taken alias still returns 409, even for the same URL.
- Redirect cache: an in-memory `OrderedDict` LRU, keyed by the requested
  code, capped at 1000 entries, sitting in front of SQLite on the redirect
  path only. A hit still writes the click to the database, and stats always
  read click counts from the database, so the cache can never serve stale
  analytics. The cached entry carries `expires_at`, checked on every hit,
  so an expired link is evicted instead of served. Each entry also carries
  a monotonic `cached_at` stamp and a 300-second TTL, checked on every
  hit, so a row changed in the database after caching is picked up once
  the entry ages out, and a stale entry counts as a miss, not a hit.
  Deleting a link evicts both cached keys at once, the generated code and
  the custom alias, so a deactivated link stops redirecting immediately
  instead of lingering until its TTL runs out. A 300-second TTL bounds
  how long a wrong redirect can be served to five minutes; a shorter TTL
  would revalidate sooner at the cost of more database lookups.
- Rate limiting: `POST /api/shorten` only, 10 requests per minute per IP,
  sliding window over monotonic timestamps kept in memory. Over the limit
  returns 429 with a `Retry-After` header in seconds. The IP is the first
  entry of `X-Forwarded-For` when present, else the socket address, so the
  limit works behind a proxy. Redirects and stats are not limited, reads
  are cheap and a hot link should never be throttled. In-memory counters
  reset on restart and do not share across instances; a shared store such
  as Redis is the next step for multiple replicas. Invalid requests fail
  validation (422) before the limiter runs, so they do not consume quota.
- Per-day counts: derived from the `click_events` table with one SQL query,
  `GROUP BY date(clicked_at)` over the requested range, so the per-day
  numbers always add up to the total in `/api/stats`. Dates are UTC days,
  matching how events are timestamped. The response zero-fills days with
  no clicks, so a caller can plot it without filling gaps itself. The
  default window is the last 30 days; an explicit `start_date`/`end_date`
  is capped at 365 days to keep one request from forcing a huge response.
  A bad range (start after end, or an impossible date) returns 422, and
  unknown or expired codes behave like the other stats endpoint (404/410).
- Top links: one SQL query over `urls`, ordered by `clicks DESC, id ASC`
  with a `LIMIT`, so the ranking always agrees with `/api/stats` and ties
  resolve to the oldest link first for a stable order. Expired links are
  filtered out in the query, since they no longer redirect and return 410
  elsewhere. The endpoint is registered before `/api/stats/{code}`, so the
  literal path `/api/stats/top` is not swallowed as a short code. The
  default limit is 10 and the max is 100, so one request cannot force a
  huge response; a limit outside 1 to 100 returns 422.
- Deactivation: a soft delete, an `is_active` flag on the row, not a
  `DELETE` of the row, so click history survives and stats stay
  consistent. A deactivated link returns 410 on redirect, stats and
  per-day stats, the same status as an expired link, and is filtered out
  of top links. The check lives in the shared resolver, so all three
  endpoints agree. Deleting is idempotent, a second delete returns 200
  again, and an unknown code returns 404. The custom alias stays
  reserved, so reusing it still returns 409, and shortening the same URL
  again creates a fresh link instead of reviving the old one. The cached
  redirect entries (under both the alias and the generated code) are
  evicted on delete, so the link stops working at once; the cache TTL
  that Day 14 adds is separate from this invalidation.
- URL validation: `POST /api/shorten` rejects unsafe targets with 422
  before the handler runs, so a rejected URL creates no row and consumes
  no rate-limit quota. Pydantic's `HttpUrl` already rejects a missing or
  non-http(s) scheme and a malformed URL; the extra validator adds what
  it does not check: no embedded credentials (`user:pass@host`, a
  phishing classic), no `localhost` or `.local`/`.internal`/`.lan`
  suffix, no private, loopback, link-local, reserved or multicast IP
  literal (checked with `ipaddress`, a public IP literal is still
  allowed), no bare hostname with no dot, and no hostname with an empty,
  overlong, badly formed or all-numeric final label. URLs are capped at
  2048 characters. The checks are deliberately DNS-free, they judge the
  literal host, so a public hostname that resolves to a private address
  (DNS rebinding) is still a gap, and the honest fix is resolving and
  re-checking at redirect time, which is a bigger change than one day.
- List links: one `SELECT ... ORDER BY id DESC LIMIT ? OFFSET ?` plus a
  `COUNT(*)` for the total, so the response can carry total and
  total_pages for client-side paging. Newest first means ordering by
  row id descending, since ids are assigned in creation order. The
  listing covers every link, live, expired and deactivated, because it
  is the management view of the table; each entry carries active and
  expires_at, so the caller can tell a live link from a dead one
  without a second request. Offset pagination is simple and fits a
  table of this size, but it drifts if rows are inserted or deleted
  between pages; cursor pagination is the next step once the table
  grows. The default page size is 20 and the max is 100, and a page
  past the end returns an empty list instead of an error.
- Analytics summary: the totals come from SQL aggregates, `COUNT(*)`
  for total and live links and `SUM(clicks)` for total clicks, so the
  endpoint loads no rows. The top link uses the same ranking as
  `/api/stats/top` (most clicks, ties to the oldest link), so the two
  endpoints always agree. Live means `is_active = 1` and unexpired,
  the same filter as top links; total_links counts every row, expired
  and deactivated included, matching the list-links management view.
  total_clicks is `SUM(urls.clicks)`, the same cheap counter the
  per-link stats read, so it agrees with `/api/stats`; it is not a
  `COUNT(*)` over `click_events`, though the two agree as long as every
  redirect increments both. top_link is null when no live link exists,
  so an empty service still has a valid summary. The route is
  registered before `/api/stats/{code}`, like `/api/stats/top`, so the
  literal path `summary` is not swallowed as a short code.
- Load testing: `scripts/load_test.py` hammers a running server with
  two scenarios, a redirect storm over seeded links and a shorten
  load, and reports throughput plus mean, p50, p95, p99 and max
  latency. The shorten scenario sends each request from a different
  fake client IP (`X-Forwarded-For`), because the limiter is per IP
  and one IP would measure the limiter, not the handler. The script
  can start its own server (`--serve`) on a scratch database via the
  `URL_SHORTENER_DB` environment variable, so benchmarking never
  pollutes the real `urls.db`; the scratch database is deleted when
  the run finishes. The clients are built with `trust_env=False`, so
  proxy settings never apply to local traffic, and because some
  environments set a `no_proxy` list (a bare `[::1]` entry) that
  httpx cannot parse when it reads proxy settings from the env.
  Real numbers are in the Benchmarks section above: the headline is
  that redirects are slower than shortens because every redirect
  writes to SQLite twice, so the cache saves the read, not the write.
- System design: the full write-up lives in `docs/system-design.md`
  (Day 16), written after the system was built and measured, so every
  claim in it points at code and numbers that exist in this repo. It
  covers the architecture, the two-table data model, why short codes
  are base62 of the row id, why redirects return 307 instead of 301,
  the cache TTL and invalidation rules, the failure modes, and what
  changes at 10x and 100x traffic, in the order the measurements say
  to do them, starting with moving click writes off the redirect path.

