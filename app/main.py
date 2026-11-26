"""Day 1: URL shortener core, shorten, redirect, stats.
Day 2: custom aliases, user-chosen code, conflict returns 409.
Day 3: link expiry, expired links return 410.
Day 4: duplicate URLs return the existing code.
Day 5: in-memory LRU cache in front of the database for redirects.
Day 6: rate limiting on shorten, per IP, sliding window.
Day 7: click events table, one row per redirect with timestamp and referrer.
Day 8: per-day click counts endpoint, click events grouped by UTC date.
Day 9: top links endpoint, most-clicked live links first.
Day 10: deactivate / delete a link, soft delete, redirect and stats
return 410 afterwards.
Day 11: list links with pagination, newest first.
Day 12: URL validation hardening, reject unsafe or unusable targets
with 422 before any row is written.
Day 13: analytics summary endpoint, overall totals plus the top link.
Day 14: cache TTL, entries expire after CACHE_TTL_SECONDS, plus
invalidation on delete, both cached keys evicted at once.
Day 15: load-test script (scripts/load_test.py) plus a URL_SHORTENER_DB
override, so the benchmark runs against a scratch database instead of
the real urls.db.

Storage is SQLite, created next to this module as urls.db on first run.
Short codes are base62 of the row id: simple and collision-free.
Custom aliases are stored in their own column and take precedence in lookup.
Expiry is an optional UTC timestamp per link, set at shorten time.
Duplicate URLs reuse the existing live link, one URL maps to one code.
Redirects are served from an in-memory LRU cache keyed by code, so a hot
link avoids a database lookup. Each entry carries a TTL, so a cached
redirect is revalidated against the database once it ages out, and a
deactivated link is evicted from the cache at once. The database stays
the source of truth: clicks are still incremented in SQLite on every
redirect, and stats always read click counts from the database, never
from the cache.
"""
import ipaddress
import os
import re
import sqlite3
import time
from collections import OrderedDict
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field, HttpUrl, field_validator

# The database lives next to this module as urls.db by default. Setting
# URL_SHORTENER_DB points it elsewhere instead, which is how the load
# test (scripts/load_test.py) runs its benchmark against a scratch
# database without touching the real one. Tests can do the same by
# monkeypatching this name, as test_summary_empty_service does.
DB_PATH = Path(
    os.environ.get("URL_SHORTENER_DB") or Path(__file__).parent / "urls.db"
)
_ALPHABET = "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"
_ALIAS_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

# In-memory LRU cache for redirects: code -> (row id, long_url, expires_at,
# cached_at). The cached_at stamp is a monotonic timestamp of when the
# entry was stored, so the TTL is immune to wall-clock changes. Bounded
# so a flood of distinct codes cannot grow memory without limit. An entry
# whose stored expires_at has passed is evicted on hit, and an entry
# older than the TTL is evicted on hit too, so the caller re-checks the
# database and picks up any change made there since the entry was cached.
CACHE_MAX_SIZE = 1000
CACHE_TTL_SECONDS = 300
redirect_cache: OrderedDict[str, tuple[int, str, str | None, float]] = (
    OrderedDict()
)
_cache_hits = 0
_cache_misses = 0

app = FastAPI(title="URL Shortener with Analytics")


def cache_stats() -> dict:
    """Return cache size, hit/miss counts, max size and TTL in seconds."""
    return {
        "size": len(redirect_cache),
        "hits": _cache_hits,
        "misses": _cache_misses,
        "max_size": CACHE_MAX_SIZE,
        "ttl_seconds": CACHE_TTL_SECONDS,
    }


def _cache_get(code: str) -> tuple[int, str, str | None] | None:
    """Return the cached entry for a code, or None on a miss.

    A hit refreshes the entry's recency. An entry older than the TTL, or
    whose stored expiry has passed, is evicted and treated as a miss, so
    the caller re-checks the database and returns 410 for an expired or
    deactivated link, or re-caches the fresh row. An evicted entry counts
    as a miss, not a hit, since no redirect was served from it.
    """
    global _cache_hits, _cache_misses
    entry = redirect_cache.get(code)
    if entry is None:
        _cache_misses += 1
        return None
    if time.monotonic() - entry[3] > CACHE_TTL_SECONDS:
        del redirect_cache[code]
        _cache_misses += 1
        return None
    expires_at = entry[2]
    if expires_at is not None and datetime.fromisoformat(
        expires_at
    ) <= datetime.now(timezone.utc):
        del redirect_cache[code]
        _cache_misses += 1
        return None
    _cache_hits += 1
    redirect_cache.move_to_end(code)
    return entry[:3]


def _cache_put(code: str, entry: tuple[int, str, str | None]) -> None:
    """Store an entry, stamped with the current time for its TTL.

    Evicts the least recently used entries if the cache is full.
    """
    redirect_cache[code] = (*entry, time.monotonic())
    redirect_cache.move_to_end(code)
    while len(redirect_cache) > CACHE_MAX_SIZE:
        redirect_cache.popitem(last=False)


def _cache_invalidate(row_id: int, custom_alias: str | None) -> None:
    """Drop every cached entry for a link, by generated code and alias.

    A link can be cached under either key, depending on which code the
    redirect used, so both are removed. Called on delete so a deactivated
    link stops redirecting at once instead of lingering in the cache.
    Together with the TTL, this is the cache's invalidation story:
    explicit eviction here, and revalidation once any entry ages out.
    """
    redirect_cache.pop(_encode(row_id), None)
    if custom_alias is not None:
        redirect_cache.pop(custom_alias, None)


# Rate limiting for shorten: a fixed number of requests per IP per sliding
# window, kept in memory. In-memory means the counters reset on restart and
# do not survive across instances, which is fine for a single process; a
# shared store (Redis) would be the next step for multiple replicas.
RATE_LIMIT_MAX_REQUESTS = 10
RATE_LIMIT_WINDOW_SECONDS = 60

# Per-IP list of monotonic timestamps of accepted shorten requests.
_rate_limit_store: dict[str, list[float]] = {}


def reset_rate_limits() -> None:
    """Clear all per-IP rate limit state. Used by tests."""
    _rate_limit_store.clear()


def _client_ip(request: Request) -> str:
    """Identify the caller for rate limiting.

    Prefer the first entry of X-Forwarded-For when present, since the app
    usually sits behind a proxy and the socket address would then be the
    proxy, not the caller. Fall back to the socket address.
    """
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def _check_rate_limit(client_ip: str) -> None:
    """Record one shorten request for an IP, or raise 429 if over the limit.

    Uses a sliding window: only requests inside the last
    RATE_LIMIT_WINDOW_SECONDS count. The 429 carries a Retry-After header
    in seconds, so a well-behaved client knows when to retry.
    """
    now = time.monotonic()
    window_start = now - RATE_LIMIT_WINDOW_SECONDS
    timestamps = _rate_limit_store.setdefault(client_ip, [])
    timestamps[:] = [t for t in timestamps if t > window_start]
    if len(timestamps) >= RATE_LIMIT_MAX_REQUESTS:
        retry_after = int(RATE_LIMIT_WINDOW_SECONDS - (now - timestamps[0])) + 1
        raise HTTPException(
            status_code=429,
            detail="Rate limit exceeded, try again later",
            headers={"Retry-After": str(retry_after)},
        )
    timestamps.append(now)


def _db():
    conn = sqlite3.connect(DB_PATH)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS urls ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "long_url TEXT NOT NULL, clicks INTEGER NOT NULL DEFAULT 0, "
        "custom_alias TEXT UNIQUE, expires_at TEXT, "
        "is_active INTEGER NOT NULL DEFAULT 1)"
    )
    columns = [row[1] for row in conn.execute("PRAGMA table_info(urls)")]
    if "custom_alias" not in columns:
        conn.execute("ALTER TABLE urls ADD COLUMN custom_alias TEXT UNIQUE")
    if "expires_at" not in columns:
        conn.execute("ALTER TABLE urls ADD COLUMN expires_at TEXT")
    if "is_active" not in columns:
        conn.execute(
            "ALTER TABLE urls ADD COLUMN is_active INTEGER NOT NULL DEFAULT 1"
        )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS click_events ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "url_id INTEGER NOT NULL, "
        "clicked_at TEXT NOT NULL, "
        "referrer TEXT)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_click_events_url_time "
        "ON click_events (url_id, clicked_at)"
    )
    conn.commit()
    return conn


def _record_click(conn, url_id: int, referrer: str | None) -> None:
    """Append one click event row for a redirect.

    The timestamp is UTC, ISO format. The referrer comes from the
    request's Referer header and is None when the header is absent.
    Events are append-only, and the table deliberately has no enforced
    foreign key, so a redirect served from the cache for a row that was
    deleted still records its event instead of failing.
    """
    conn.execute(
        "INSERT INTO click_events (url_id, clicked_at, referrer) "
        "VALUES (?, ?, ?)",
        (url_id, datetime.now(timezone.utc).isoformat(), referrer),
    )


def _encode(n: int) -> str:
    if n == 0:
        return _ALPHABET[0]
    out = []
    while n:
        n, r = divmod(n, 62)
        out.append(_ALPHABET[r])
    return "".join(reversed(out))


def _decode(code: str) -> int:
    n = 0
    for ch in code:
        if ch not in _ALPHABET:
            raise ValueError("Invalid character in short code")
        n = n * 62 + _ALPHABET.index(ch)
        if n > 2**63 - 1:
            raise ValueError("Short code out of range")
    return n


def _lookup_id(code: str) -> int:
    """Return the row id for a code, or raise a 404 for anything invalid."""
    try:
        return _decode(code)
    except ValueError:
        raise HTTPException(status_code=404, detail="Unknown short code")


def _resolve(conn, code: str):
    """Return (id, long_url, clicks, expires_at, is_active) for a code.

    Raises 404 for an unknown code, 410 for an expired or deactivated
    link. The 410 covers redirect, stats and per-day stats alike, since
    they all resolve through here.
    """
    row = conn.execute(
        "SELECT id, long_url, clicks, expires_at, is_active FROM urls "
        "WHERE custom_alias = ?",
        (code,),
    ).fetchone()
    if row is None:
        row_id = _lookup_id(code)
        row = conn.execute(
            "SELECT id, long_url, clicks, expires_at, is_active FROM urls "
            "WHERE id = ?",
            (row_id,),
        ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Unknown short code")
    if row[4] == 0:
        raise HTTPException(status_code=410, detail="Link deactivated")
    if row[3] is not None:
        expires_at = datetime.fromisoformat(row[3])
        if expires_at <= datetime.now(timezone.utc):
            raise HTTPException(status_code=410, detail="Link expired")
    return row


def _lookup_row(conn, code: str):
    """Return (id, long_url, clicks, custom_alias, expires_at, is_active).

    Unlike _resolve, this finds the row regardless of expiry or active
    state, so the delete endpoint can act on any existing link. Returns
    None for an unknown code.
    """
    row = conn.execute(
        "SELECT id, long_url, clicks, custom_alias, expires_at, is_active "
        "FROM urls WHERE custom_alias = ?",
        (code,),
    ).fetchone()
    if row is None:
        try:
            row_id = _decode(code)
        except ValueError:
            return None
        row = conn.execute(
            "SELECT id, long_url, clicks, custom_alias, expires_at, "
            "is_active FROM urls WHERE id = ?",
            (row_id,),
        ).fetchone()
    return row


# URL validation hardening (Day 12): the longest URL a caller may
# shorten, and the hostnames that are never accepted. The checks run as a
# Pydantic field validator, so a bad URL is rejected with 422 before the
# handler runs, before the rate limiter runs, and before any row is
# written. The aim is to stop the shortener being used as an open
# redirect to a private network or a lookalike login page.
MAX_URL_LENGTH = 2048
_BLOCKED_HOST_SUFFIXES = (".localhost", ".local", ".internal", ".lan")
_HOST_LABEL_RE = re.compile(r"^[a-z0-9-]+$")


def _validate_url(value: HttpUrl) -> HttpUrl:
    """Reject URLs that are unsafe or unusable as a redirect target.

    Pydantic's HttpUrl already rejects a missing scheme, a non-http(s)
    scheme and a malformed URL, so this adds the checks it does not do:
    no embedded credentials (a phishing classic), no localhost or
    internal suffix, no private, loopback, link-local, reserved or
    multicast IP literal, no bare hostname with no dot, and no hostname
    with an empty, overlong, badly formed or all-numeric final label.
    A public IP literal is allowed: it is a real destination, just not
    a name. The length cap keeps one absurd URL from bloating the row.
    """
    url_str = str(value)
    if len(url_str) > MAX_URL_LENGTH:
        raise ValueError(
            f"URL must be at most {MAX_URL_LENGTH} characters"
        )
    if value.username is not None or value.password is not None:
        raise ValueError("URLs with embedded credentials are not allowed")
    host = value.host
    if not host:
        raise ValueError("URL must have a host")
    if host == "localhost" or host.endswith(_BLOCKED_HOST_SUFFIXES):
        raise ValueError("URLs pointing at local hosts are not allowed")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
    if ip is not None:
        if (
            not ip.is_global
            or ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_reserved
            or ip.is_multicast
            or ip.is_unspecified
        ):
            raise ValueError(
                "URLs pointing at private or reserved addresses "
                "are not allowed"
            )
        return value
    if "." not in host:
        raise ValueError("Hostname must contain a dot")
    labels = host.split(".")
    if len(host) > 253 or any(
        label == ""
        or len(label) > 63
        or not _HOST_LABEL_RE.match(label)
        or label.startswith("-")
        or label.endswith("-")
        for label in labels
    ):
        raise ValueError("Invalid hostname")
    if not any(ch.isalpha() for ch in labels[-1]):
        raise ValueError(
            "Hostname must end in a top-level domain with a letter"
        )
    return value


class ShortenRequest(BaseModel):
    url: HttpUrl
    custom_alias: str | None = Field(
        default=None, pattern=r"^[A-Za-z0-9_-]{1,64}$"
    )
    expires_in_seconds: int | None = Field(default=None, gt=0)

    @field_validator("url", mode="after")
    @classmethod
    def _check_url(cls, value: HttpUrl) -> HttpUrl:
        return _validate_url(value)


@app.post("/api/shorten")
def shorten(req: ShortenRequest, request: Request):
    _check_rate_limit(_client_ip(request))
    conn = _db()
    expires_at = None
    if req.expires_in_seconds is not None:
        expires_at = (
            datetime.now(timezone.utc)
            + timedelta(seconds=req.expires_in_seconds)
        ).isoformat()
    if req.custom_alias is not None:
        alias = req.custom_alias
        taken = conn.execute(
            "SELECT id FROM urls WHERE custom_alias = ?", (alias,)
        ).fetchone()
        if taken is not None:
            conn.close()
            raise HTTPException(status_code=409, detail="Custom alias taken")
        try:
            existing_id = _decode(alias)
        except ValueError:
            existing_id = None
        if existing_id is not None:
            shadowed = conn.execute(
                "SELECT id FROM urls WHERE id = ?", (existing_id,)
            ).fetchone()
            if shadowed is not None:
                conn.close()
                raise HTTPException(
                    status_code=409, detail="Custom alias taken"
                )
        conn.execute(
            "INSERT INTO urls (long_url, custom_alias, expires_at) "
            "VALUES (?, ?, ?)",
            (str(req.url), alias, expires_at),
        )
        conn.commit()
        conn.close()
        return {
            "short_code": alias,
            "short_url": f"http://localhost:8000/{alias}",
            "expires_at": expires_at,
        }
    existing = conn.execute(
        "SELECT id, custom_alias, expires_at, is_active FROM urls "
        "WHERE long_url = ? ORDER BY id LIMIT 1",
        (str(req.url),),
    ).fetchone()
    if existing is not None:
        stored_expires_at = existing[2]
        live = (
            existing[3] == 1
            and (
                stored_expires_at is None
                or datetime.fromisoformat(stored_expires_at)
                > datetime.now(timezone.utc)
            )
        )
        if live:
            code = (
                existing[1] if existing[1] is not None else _encode(existing[0])
            )
            conn.close()
            return {
                "short_code": code,
                "short_url": f"http://localhost:8000/{code}",
                "expires_at": stored_expires_at,
            }
    cur = conn.execute(
        "INSERT INTO urls (long_url, expires_at) VALUES (?, ?)",
        (str(req.url), expires_at),
    )
    conn.commit()
    code = _encode(cur.lastrowid)
    conn.close()
    return {
        "short_code": code,
        "short_url": f"http://localhost:8000/{code}",
        "expires_at": expires_at,
    }


@app.get("/{code}")
def redirect(code: str, request: Request):
    cached = _cache_get(code)
    if cached is not None:
        row_id, long_url, _expires_at = cached
        conn = _db()
        conn.execute(
            "UPDATE urls SET clicks = clicks + 1 WHERE id = ?", (row_id,)
        )
        _record_click(conn, row_id, request.headers.get("referer"))
        conn.commit()
        conn.close()
        return RedirectResponse(url=long_url)
    conn = _db()
    row = _resolve(conn, code)
    _cache_put(code, (row[0], row[1], row[3]))
    conn.execute("UPDATE urls SET clicks = clicks + 1 WHERE id = ?", (row[0],))
    _record_click(conn, row[0], request.headers.get("referer"))
    conn.commit()
    conn.close()
    return RedirectResponse(url=row[1])


@app.delete("/api/links/{code}")
def deactivate_link(code: str):
    """Deactivate a link (soft delete).

    The row stays in the database, so its click history survives, but
    the link stops redirecting and its stats return 410, like an expired
    link. Deleting is idempotent: deactivating an already deactivated
    link returns 200 again. An unknown code returns 404. The custom
    alias stays reserved, so it still returns 409 if reused, and the
    cached redirect entries are evicted so the link stops working at
    once. Shortening the same URL again creates a fresh link.
    """
    conn = _db()
    row = _lookup_row(conn, code)
    if row is None:
        conn.close()
        raise HTTPException(status_code=404, detail="Unknown short code")
    conn.execute("UPDATE urls SET is_active = 0 WHERE id = ?", (row[0],))
    conn.commit()
    _cache_invalidate(row[0], row[3])
    conn.close()
    return {
        "short_code": code,
        "long_url": row[1],
        "clicks": row[2],
        "active": False,
    }


# List links: how many links to return per page when the caller does not
# pass per_page, and the most a caller may ask for in one page. A 100 cap
# keeps one request from forcing a huge response.
LIST_LINKS_DEFAULT_PER_PAGE = 20
LIST_LINKS_MAX_PER_PAGE = 100


@app.get("/api/links")
def list_links(
    page: int = Query(default=1, ge=1),
    per_page: int = Query(
        default=LIST_LINKS_DEFAULT_PER_PAGE, ge=1, le=LIST_LINKS_MAX_PER_PAGE
    ),
):
    """Return all links, newest first, one page at a time.

    The listing covers every link, live, expired and deactivated alike,
    since it is the management view of the table rather than a redirect
    path. Each entry carries active and expires_at, so the caller can
    tell a live link from a dead one without a second request. The total
    and total_pages fields let a client page through the whole table.
    Newest first means ordering by row id descending: ids are assigned
    in creation order, so the newest link has the highest id. A page
    outside the data is not an error, it returns an empty links list.
    A page below 1 or a per_page outside 1 to 100 returns 422.
    """
    conn = _db()
    total = conn.execute("SELECT COUNT(*) FROM urls").fetchone()[0]
    total_pages = (total + per_page - 1) // per_page if total else 0
    offset = (page - 1) * per_page
    rows = conn.execute(
        "SELECT id, long_url, clicks, custom_alias, expires_at, is_active "
        "FROM urls ORDER BY id DESC LIMIT ? OFFSET ?",
        (per_page, offset),
    ).fetchall()
    conn.close()
    links = [
        {
            "short_code": row[3] if row[3] is not None else _encode(row[0]),
            "long_url": row[1],
            "clicks": row[2],
            "active": row[5] == 1,
            "expires_at": row[4],
        }
        for row in rows
    ]
    return {
        "total": total,
        "page": page,
        "per_page": per_page,
        "total_pages": total_pages,
        "links": links,
    }


# Top links: how many links to return when the caller does not pass a
# limit, and the most a caller may ask for in one request. A 100 cap keeps
# one request from forcing a huge response.
TOP_LINKS_DEFAULT_LIMIT = 10
TOP_LINKS_MAX_LIMIT = 100


@app.get("/api/stats/top")
def top_links(
    limit: int = Query(default=TOP_LINKS_DEFAULT_LIMIT, ge=1, le=TOP_LINKS_MAX_LIMIT),
):
    """Return the most-clicked live links, most clicks first.

    The ranking reads the urls.clicks counter, which is incremented on
    every redirect, so it always agrees with /api/stats. Ties are broken
    by the oldest link first, so the order is stable. Expired and
    deactivated links are left out, since they no longer redirect and
    return 410 elsewhere.
    The short_code is the custom alias when one was set, else the
    generated base62 code. A limit outside 1 to 100 returns 422.
    """
    conn = _db()
    now = datetime.now(timezone.utc).isoformat()
    rows = conn.execute(
        "SELECT id, long_url, clicks, custom_alias FROM urls "
        "WHERE is_active = 1 AND (expires_at IS NULL OR expires_at > ?) "
        "ORDER BY clicks DESC, id ASC LIMIT ?",
        (now, limit),
    ).fetchall()
    conn.close()
    links = [
        {
            "short_code": row[3] if row[3] is not None else _encode(row[0]),
            "long_url": row[1],
            "clicks": row[2],
        }
        for row in rows
    ]
    return {"limit": limit, "links": links}


@app.get("/api/stats/summary")
def analytics_summary():
    """Return overall analytics: totals and the most-clicked live link.

    total_links counts every row, live, expired and deactivated alike,
    matching the list-links management view. active_links counts only
    live links, the same filter as top links. total_clicks is the sum
    of the urls.clicks counter, so it agrees with /api/stats. top_link
    uses the same ranking as /api/stats/top (most clicks, ties to the
    oldest link) and is null when no live link exists, so an empty
    service still has a valid summary.
    This route is registered before /api/stats/{code}, like
    /api/stats/top, so the literal path is not swallowed as a code.
    """
    conn = _db()
    now = datetime.now(timezone.utc).isoformat()
    total_links = conn.execute("SELECT COUNT(*) FROM urls").fetchone()[0]
    active_links = conn.execute(
        "SELECT COUNT(*) FROM urls "
        "WHERE is_active = 1 AND (expires_at IS NULL OR expires_at > ?)",
        (now,),
    ).fetchone()[0]
    total_clicks = conn.execute(
        "SELECT COALESCE(SUM(clicks), 0) FROM urls"
    ).fetchone()[0]
    top = conn.execute(
        "SELECT id, long_url, clicks, custom_alias FROM urls "
        "WHERE is_active = 1 AND (expires_at IS NULL OR expires_at > ?) "
        "ORDER BY clicks DESC, id ASC LIMIT 1",
        (now,),
    ).fetchone()
    conn.close()
    top_link = None
    if top is not None:
        top_link = {
            "short_code": top[3] if top[3] is not None else _encode(top[0]),
            "long_url": top[1],
            "clicks": top[2],
        }
    return {
        "total_links": total_links,
        "active_links": active_links,
        "total_clicks": total_clicks,
        "top_link": top_link,
    }


@app.get("/api/stats/{code}")
def stats(code: str):
    conn = _db()
    row = _resolve(conn, code)
    conn.close()
    return {"short_code": code, "long_url": row[1], "clicks": row[2]}


# Per-day click counts: how many days of history to return when the caller
# does not pass a date range, and the widest range a caller may ask for.
# A 365-day cap keeps one request from forcing a huge zero-filled response.
PER_DAY_DEFAULT_DAYS = 30
PER_DAY_MAX_DAYS = 365


def _parse_date(value: str) -> "datetime.date":
    """Parse a YYYY-MM-DD date, or raise 422 for an impossible calendar date."""
    try:
        return datetime.strptime(value, "%Y-%m-%d").date()
    except ValueError:
        raise HTTPException(
            status_code=422, detail=f"Invalid date: {value}"
        )


@app.get("/api/stats/{code}/per-day")
def per_day_stats(
    code: str,
    start_date: str | None = Query(
        default=None, pattern=r"^\d{4}-\d{2}-\d{2}$"
    ),
    end_date: str | None = Query(
        default=None, pattern=r"^\d{4}-\d{2}-\d{2}$"
    ),
):
    """Return click counts per UTC day for a link, zero-filled across the range.

    The counts come from the click_events table (Day 7), grouped by the UTC
    date of each event, so they agree with the total in /api/stats. The
    default window is the last 30 days including today; pass start_date and
    end_date (YYYY-MM-DD, inclusive) for another window. Days with no clicks
    are included with a count of 0, so the result can be plotted directly.
    An unknown code returns 404 and an expired link returns 410, matching
    the other stats endpoint.
    """
    conn = _db()
    row = _resolve(conn, code)
    today = datetime.now(timezone.utc).date()
    end = _parse_date(end_date) if end_date is not None else today
    start = (
        _parse_date(start_date)
        if start_date is not None
        else end - timedelta(days=PER_DAY_DEFAULT_DAYS - 1)
    )
    if start > end:
        conn.close()
        raise HTTPException(
            status_code=422,
            detail="start_date must not be after end_date",
        )
    if (end - start).days + 1 > PER_DAY_MAX_DAYS:
        conn.close()
        raise HTTPException(
            status_code=422,
            detail="Date range must be at most 365 days",
        )
    rows = conn.execute(
        "SELECT date(clicked_at) AS day, COUNT(*) FROM click_events "
        "WHERE url_id = ? AND date(clicked_at) BETWEEN ? AND ? "
        "GROUP BY day ORDER BY day",
        (row[0], start.isoformat(), end.isoformat()),
    ).fetchall()
    conn.close()
    counts = {day: count for day, count in rows}
    per_day = []
    day = start
    while day <= end:
        per_day.append(
            {"date": day.isoformat(), "clicks": counts.get(day.isoformat(), 0)}
        )
        day += timedelta(days=1)
    return {
        "short_code": code,
        "start_date": start.isoformat(),
        "end_date": end.isoformat(),
        "total_clicks": sum(counts.values()),
        "per_day": per_day,
    }




