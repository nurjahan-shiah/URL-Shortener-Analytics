import sqlite3
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

import app.main as main_module
from app.main import DB_PATH, app, cache_stats, redirect_cache

client = TestClient(app)


@pytest.fixture(autouse=True)
def _reset_rate_limits():
    """Each test starts with a clean per-IP rate limit store."""
    main_module.reset_rate_limits()


def test_shorten_redirect_and_stats():
    r = client.post("/api/shorten", json={"url": "https://example.com/a-long-page"})
    assert r.status_code == 200
    code = r.json()["short_code"]

    r = client.get(f"/{code}", follow_redirects=False)
    assert r.status_code in (307, 308)

    r = client.get(f"/api/stats/{code}")
    assert r.json()["clicks"] == 1


def test_unknown_code_404():
    assert client.get("/api/stats/doesnotexist123").status_code == 404


def test_custom_alias_redirect_and_stats():
    r = client.post(
        "/api/shorten",
        json={"url": "https://example.com/custom", "custom_alias": "my-link"},
    )
    assert r.status_code == 200
    assert r.json()["short_code"] == "my-link"

    r = client.get("/my-link", follow_redirects=False)
    assert r.status_code in (307, 308)

    r = client.get("/api/stats/my-link")
    assert r.json()["clicks"] == 1
    assert r.json()["long_url"] == "https://example.com/custom"


def test_custom_alias_conflict_409():
    first = client.post(
        "/api/shorten",
        json={"url": "https://example.com/first", "custom_alias": "taken-alias"},
    )
    assert first.status_code == 200

    second = client.post(
        "/api/shorten",
        json={"url": "https://example.com/second", "custom_alias": "taken-alias"},
    )
    assert second.status_code == 409


def test_custom_alias_invalid_rejected():
    r = client.post(
        "/api/shorten",
        json={"url": "https://example.com/bad", "custom_alias": "has space"},
    )
    assert r.status_code == 422

    r = client.post(
        "/api/shorten",
        json={"url": "https://example.com/bad", "custom_alias": "has/slash"},
    )
    assert r.status_code == 422


def test_link_with_future_expiry_redirects():
    r = client.post(
        "/api/shorten",
        json={"url": "https://example.com/not-expired", "expires_in_seconds": 3600},
    )
    assert r.status_code == 200
    assert r.json()["expires_at"] is not None
    code = r.json()["short_code"]

    r = client.get(f"/{code}", follow_redirects=False)
    assert r.status_code in (307, 308)

    r = client.get(f"/api/stats/{code}")
    assert r.json()["clicks"] == 1


def test_expired_link_returns_410():
    r = client.post(
        "/api/shorten",
        json={"url": "https://example.com/expired", "custom_alias": "will-expire"},
    )
    assert r.status_code == 200

    past = (datetime.now(timezone.utc) - timedelta(seconds=60)).isoformat()
    conn = sqlite3.connect(DB_PATH)
    conn.execute(
        "UPDATE urls SET expires_at = ? WHERE custom_alias = ?",
        (past, "will-expire"),
    )
    conn.commit()
    conn.close()

    r = client.get("/will-expire", follow_redirects=False)
    assert r.status_code == 410

    r = client.get("/api/stats/will-expire")
    assert r.status_code == 410


def test_expired_link_clicks_not_counted():
    r = client.post(
        "/api/shorten",
        json={"url": "https://example.com/no-count", "custom_alias": "no-count"},
    )
    assert r.status_code == 200

    past = (datetime.now(timezone.utc) - timedelta(seconds=60)).isoformat()
    conn = sqlite3.connect(DB_PATH)
    conn.execute(
        "UPDATE urls SET expires_at = ? WHERE custom_alias = ?",
        (past, "no-count"),
    )
    conn.commit()
    conn.close()

    client.get("/no-count", follow_redirects=False)
    conn = sqlite3.connect(DB_PATH)
    clicks = conn.execute(
        "SELECT clicks FROM urls WHERE custom_alias = ?", ("no-count",)
    ).fetchone()[0]
    conn.close()
    assert clicks == 0


def test_invalid_expiry_rejected():
    r = client.post(
        "/api/shorten",
        json={"url": "https://example.com/bad", "expires_in_seconds": 0},
    )
    assert r.status_code == 422

    r = client.post(
        "/api/shorten",
        json={"url": "https://example.com/bad", "expires_in_seconds": -5},
    )
    assert r.status_code == 422


def test_duplicate_url_returns_existing_code():
    first = client.post(
        "/api/shorten", json={"url": "https://example.com/duplicate"}
    )
    assert first.status_code == 200
    code = first.json()["short_code"]

    second = client.post(
        "/api/shorten", json={"url": "https://example.com/duplicate"}
    )
    assert second.status_code == 200
    assert second.json()["short_code"] == code

    conn = sqlite3.connect(DB_PATH)
    rows = conn.execute(
        "SELECT COUNT(*) FROM urls WHERE long_url = ?",
        ("https://example.com/duplicate",),
    ).fetchone()[0]
    conn.close()
    assert rows == 1


def test_duplicate_url_does_not_reset_clicks():
    r = client.post(
        "/api/shorten", json={"url": "https://example.com/duplicate-clicks"}
    )
    assert r.status_code == 200
    code = r.json()["short_code"]

    client.get(f"/{code}", follow_redirects=False)

    r = client.post(
        "/api/shorten", json={"url": "https://example.com/duplicate-clicks"}
    )
    assert r.status_code == 200
    assert r.json()["short_code"] == code

    r = client.get(f"/api/stats/{code}")
    assert r.json()["clicks"] == 1


def test_duplicate_of_expired_link_creates_new_code():
    r = client.post(
        "/api/shorten",
        json={
            "url": "https://example.com/duplicate-expired",
            "custom_alias": "dup-expired",
        },
    )
    assert r.status_code == 200

    past = (datetime.now(timezone.utc) - timedelta(seconds=60)).isoformat()
    conn = sqlite3.connect(DB_PATH)
    conn.execute(
        "UPDATE urls SET expires_at = ? WHERE custom_alias = ?",
        (past, "dup-expired"),
    )
    conn.commit()
    conn.close()

    r = client.post(
        "/api/shorten", json={"url": "https://example.com/duplicate-expired"}
    )
    assert r.status_code == 200
    assert r.json()["short_code"] != "dup-expired"

    r = client.get(f"/{r.json()['short_code']}", follow_redirects=False)
    assert r.status_code in (307, 308)


def test_duplicate_url_with_same_alias_still_409():
    first = client.post(
        "/api/shorten",
        json={
            "url": "https://example.com/duplicate-alias",
            "custom_alias": "dup-alias",
        },
    )
    assert first.status_code == 200

    second = client.post(
        "/api/shorten",
        json={
            "url": "https://example.com/duplicate-alias",
            "custom_alias": "dup-alias",
        },
    )
    assert second.status_code == 409


def test_redirect_populates_cache_and_serves_from_it():
    r = client.post(
        "/api/shorten", json={"url": "https://example.com/cached-link"}
    )
    assert r.status_code == 200
    code = r.json()["short_code"]

    r = client.get(f"/{code}", follow_redirects=False)
    assert r.status_code in (307, 308)
    assert code in redirect_cache
    assert redirect_cache[code][1] == "https://example.com/cached-link"

    # The database row is gone, but the redirect still works from cache.
    conn = sqlite3.connect(DB_PATH)
    conn.execute("DELETE FROM urls WHERE id = ?", (redirect_cache[code][0],))
    conn.commit()
    conn.close()

    r = client.get(f"/{code}", follow_redirects=False)
    assert r.status_code in (307, 308)
    assert r.headers["location"] == "https://example.com/cached-link"


def test_cached_redirect_still_counts_clicks():
    r = client.post(
        "/api/shorten", json={"url": "https://example.com/cached-clicks"}
    )
    assert r.status_code == 200
    code = r.json()["short_code"]

    client.get(f"/{code}", follow_redirects=False)
    client.get(f"/{code}", follow_redirects=False)

    r = client.get(f"/api/stats/{code}")
    assert r.json()["clicks"] == 2


def test_cache_evicts_least_recently_used(monkeypatch):
    redirect_cache.clear()
    monkeypatch.setattr(main_module, "CACHE_MAX_SIZE", 2)

    codes = []
    for i in range(3):
        r = client.post(
            "/api/shorten",
            json={"url": f"https://example.com/lru-{i}"},
        )
        assert r.status_code == 200
        codes.append(r.json()["short_code"])

    for code in codes:
        r = client.get(f"/{code}", follow_redirects=False)
        assert r.status_code in (307, 308)

    assert len(redirect_cache) == 2
    assert codes[0] not in redirect_cache
    assert codes[1] in redirect_cache
    assert codes[2] in redirect_cache


def test_cache_refreshes_recency_on_hit(monkeypatch):
    redirect_cache.clear()
    monkeypatch.setattr(main_module, "CACHE_MAX_SIZE", 2)

    codes = []
    for i in range(2):
        r = client.post(
            "/api/shorten",
            json={"url": f"https://example.com/lru-hit-{i}"},
        )
        assert r.status_code == 200
        codes.append(r.json()["short_code"])

    for code in codes:
        client.get(f"/{code}", follow_redirects=False)

    # Revisit the first code so it becomes most recently used.
    client.get(f"/{codes[0]}", follow_redirects=False)

    r = client.post(
        "/api/shorten", json={"url": "https://example.com/lru-hit-2"}
    )
    assert r.status_code == 200
    client.get(f"/{r.json()['short_code']}", follow_redirects=False)

    assert codes[0] in redirect_cache
    assert codes[1] not in redirect_cache


def test_expired_link_is_not_cached():
    r = client.post(
        "/api/shorten",
        json={
            "url": "https://example.com/expired-cache",
            "custom_alias": "expired-cache",
        },
    )
    assert r.status_code == 200

    past = (datetime.now(timezone.utc) - timedelta(seconds=60)).isoformat()
    conn = sqlite3.connect(DB_PATH)
    conn.execute(
        "UPDATE urls SET expires_at = ? WHERE custom_alias = ?",
        (past, "expired-cache"),
    )
    conn.commit()
    conn.close()

    r = client.get("/expired-cache", follow_redirects=False)
    assert r.status_code == 410
    assert "expired-cache" not in redirect_cache


def test_cache_stats_counts_hits_and_misses():
    before = cache_stats()
    r = client.post(
        "/api/shorten", json={"url": "https://example.com/cache-stats"}
    )
    assert r.status_code == 200
    code = r.json()["short_code"]

    client.get(f"/{code}", follow_redirects=False)
    client.get(f"/{code}", follow_redirects=False)

    after = cache_stats()
    assert after["misses"] > before["misses"]
    assert after["hits"] > before["hits"]
    assert after["size"] >= 1
    assert after["max_size"] == main_module.CACHE_MAX_SIZE


def test_cache_stats_reports_ttl():
    assert cache_stats()["ttl_seconds"] == main_module.CACHE_TTL_SECONDS
    assert cache_stats()["ttl_seconds"] > 0


def test_cache_entry_expires_after_ttl(monkeypatch):
    r = client.post(
        "/api/shorten", json={"url": "https://example.com/ttl-expires"}
    )
    assert r.status_code == 200
    code = r.json()["short_code"]

    r = client.get(f"/{code}", follow_redirects=False)
    assert r.status_code in (307, 308)
    assert code in redirect_cache

    # The database row is gone, so only a live cache entry could serve it.
    conn = sqlite3.connect(DB_PATH)
    conn.execute("DELETE FROM urls WHERE id = ?", (redirect_cache[code][0],))
    conn.commit()
    conn.close()

    # Within the TTL the stale entry still serves the redirect.
    r = client.get(f"/{code}", follow_redirects=False)
    assert r.status_code in (307, 308)

    # Once the TTL is zero the entry is treated as a miss and evicted,
    # and the re-check against the database finds no row, so 404.
    monkeypatch.setattr(main_module, "CACHE_TTL_SECONDS", 0)
    before = cache_stats()
    r = client.get(f"/{code}", follow_redirects=False)
    assert r.status_code == 404
    assert code not in redirect_cache
    after = cache_stats()
    assert after["misses"] == before["misses"] + 1
    assert after["hits"] == before["hits"]


def test_stale_cache_entry_revalidates_from_database(monkeypatch):
    r = client.post(
        "/api/shorten", json={"url": "https://example.com/ttl-old-target"}
    )
    assert r.status_code == 200
    code = r.json()["short_code"]

    r = client.get(f"/{code}", follow_redirects=False)
    assert r.status_code in (307, 308)
    assert redirect_cache[code][1] == "https://example.com/ttl-old-target"

    # Change the target in the database after the entry was cached.
    conn = sqlite3.connect(DB_PATH)
    conn.execute(
        "UPDATE urls SET long_url = ? WHERE id = ?",
        ("https://example.com/ttl-new-target", redirect_cache[code][0]),
    )
    conn.commit()
    conn.close()

    # Within the TTL the old target is still served from the cache.
    r = client.get(f"/{code}", follow_redirects=False)
    assert r.headers["location"] == "https://example.com/ttl-old-target"

    # Once the entry ages out it is revalidated against the database,
    # so the redirect follows the new target and the cache is refreshed.
    monkeypatch.setattr(main_module, "CACHE_TTL_SECONDS", 0)
    r = client.get(f"/{code}", follow_redirects=False)
    assert r.status_code in (307, 308)
    assert r.headers["location"] == "https://example.com/ttl-new-target"
    assert redirect_cache[code][1] == "https://example.com/ttl-new-target"


def test_shorten_rate_limit_blocks_after_limit(monkeypatch):
    monkeypatch.setattr(main_module, "RATE_LIMIT_MAX_REQUESTS", 3)

    for i in range(3):
        r = client.post(
            "/api/shorten",
            json={"url": f"https://example.com/rate-limited-{i}"},
        )
        assert r.status_code == 200

    r = client.post(
        "/api/shorten", json={"url": "https://example.com/rate-limited-3"}
    )
    assert r.status_code == 429
    assert "retry-after" in r.headers
    assert int(r.headers["retry-after"]) > 0


def test_rate_limit_is_per_ip(monkeypatch):
    monkeypatch.setattr(main_module, "RATE_LIMIT_MAX_REQUESTS", 2)
    headers_a = {"X-Forwarded-For": "203.0.113.1"}
    headers_b = {"X-Forwarded-For": "203.0.113.2"}

    for i in range(2):
        r = client.post(
            "/api/shorten",
            json={"url": f"https://example.com/per-ip-a-{i}"},
            headers=headers_a,
        )
        assert r.status_code == 200

    r = client.post(
        "/api/shorten",
        json={"url": "https://example.com/per-ip-a-3"},
        headers=headers_a,
    )
    assert r.status_code == 429

    r = client.post(
        "/api/shorten",
        json={"url": "https://example.com/per-ip-b"},
        headers=headers_b,
    )
    assert r.status_code == 200


def test_rate_limit_does_not_block_redirects(monkeypatch):
    monkeypatch.setattr(main_module, "RATE_LIMIT_MAX_REQUESTS", 1)

    r = client.post(
        "/api/shorten", json={"url": "https://example.com/rate-redirect"}
    )
    assert r.status_code == 200
    code = r.json()["short_code"]

    r = client.post(
        "/api/shorten", json={"url": "https://example.com/rate-redirect-2"}
    )
    assert r.status_code == 429

    r = client.get(f"/{code}", follow_redirects=False)
    assert r.status_code in (307, 308)


def test_click_events_table_schema():
    conn = sqlite3.connect(DB_PATH)
    columns = {
        row[1]: row[2]
        for row in conn.execute("PRAGMA table_info(click_events)")
    }
    conn.close()
    assert columns == {
        "id": "INTEGER",
        "url_id": "INTEGER",
        "clicked_at": "TEXT",
        "referrer": "TEXT",
    }


def _click_events_for(code: str):
    """Return all click event rows for a code, oldest first."""
    conn = sqlite3.connect(DB_PATH)
    rows = conn.execute(
        "SELECT id, url_id, clicked_at, referrer FROM click_events "
        "WHERE url_id = (SELECT id FROM urls WHERE custom_alias = ? "
        "OR id = ?) ORDER BY id",
        (code, code),
    ).fetchall()
    conn.close()
    return rows


def test_redirect_records_click_event_with_timestamp_and_referrer():
    before = datetime.now(timezone.utc)
    r = client.post(
        "/api/shorten",
        json={
            "url": "https://example.com/event-referrer",
            "custom_alias": "event-referrer",
        },
    )
    assert r.status_code == 200

    r = client.get(
        "/event-referrer",
        headers={"Referer": "https://example.com/some-page"},
        follow_redirects=False,
    )
    assert r.status_code in (307, 308)

    events = _click_events_for("event-referrer")
    assert len(events) == 1
    _, url_id, clicked_at, referrer = events[0]
    assert url_id is not None
    assert referrer == "https://example.com/some-page"
    clicked = datetime.fromisoformat(clicked_at)
    assert clicked.tzinfo is not None
    assert before <= clicked <= datetime.now(timezone.utc)


def test_click_event_without_referrer_stores_null():
    r = client.post(
        "/api/shorten",
        json={
            "url": "https://example.com/event-no-referrer",
            "custom_alias": "event-no-referrer",
        },
    )
    assert r.status_code == 200

    r = client.get("/event-no-referrer", follow_redirects=False)
    assert r.status_code in (307, 308)

    events = _click_events_for("event-no-referrer")
    assert len(events) == 1
    assert events[0][3] is None


def test_each_redirect_records_its_own_event():
    r = client.post(
        "/api/shorten",
        json={
            "url": "https://example.com/event-many",
            "custom_alias": "event-many",
        },
    )
    assert r.status_code == 200

    for i in range(3):
        r = client.get(
            "/event-many",
            headers={"Referer": f"https://example.com/page-{i}"},
            follow_redirects=False,
        )
        assert r.status_code in (307, 308)

    events = _click_events_for("event-many")
    assert len(events) == 3
    assert [e[3] for e in events] == [
        "https://example.com/page-0",
        "https://example.com/page-1",
        "https://example.com/page-2",
    ]
    # The total counter on the link row still agrees with the event rows.
    r = client.get("/api/stats/event-many")
    assert r.json()["clicks"] == 3


def test_cached_redirect_records_click_event():
    r = client.post(
        "/api/shorten",
        json={
            "url": "https://example.com/event-cached",
            "custom_alias": "event-cached",
        },
    )
    assert r.status_code == 200

    # First redirect misses the cache, the second is served from it.
    client.get("/event-cached", follow_redirects=False)
    r = client.get("/event-cached", follow_redirects=False)
    assert r.status_code in (307, 308)

    events = _click_events_for("event-cached")
    assert len(events) == 2


def test_expired_link_records_no_click_event():
    r = client.post(
        "/api/shorten",
        json={
            "url": "https://example.com/event-expired",
            "custom_alias": "event-expired",
        },
    )
    assert r.status_code == 200

    past = (datetime.now(timezone.utc) - timedelta(seconds=60)).isoformat()
    conn = sqlite3.connect(DB_PATH)
    conn.execute(
        "UPDATE urls SET expires_at = ? WHERE custom_alias = ?",
        (past, "event-expired"),
    )
    conn.commit()
    conn.close()

    r = client.get("/event-expired", follow_redirects=False)
    assert r.status_code == 410

    events = _click_events_for("event-expired")
    assert events == []


def _insert_click_events(alias: str, clicked_ats: list[str]) -> None:
    """Insert click event rows with the given ISO timestamps for a link."""
    conn = sqlite3.connect(DB_PATH)
    url_id = conn.execute(
        "SELECT id FROM urls WHERE custom_alias = ?", (alias,)
    ).fetchone()[0]
    for clicked_at in clicked_ats:
        conn.execute(
            "INSERT INTO click_events (url_id, clicked_at, referrer) "
            "VALUES (?, ?, ?)",
            (url_id, clicked_at, None),
        )
    conn.commit()
    conn.close()


def test_per_day_counts_group_clicks_by_day():
    r = client.post(
        "/api/shorten",
        json={
            "url": "https://example.com/per-day",
            "custom_alias": "per-day",
        },
    )
    assert r.status_code == 200

    today = datetime.now(timezone.utc).date()
    yesterday = today - timedelta(days=1)
    two_days_ago = today - timedelta(days=2)
    _insert_click_events(
        "per-day",
        [
            datetime.combine(today, datetime.min.time(), tzinfo=timezone.utc)
            .isoformat(),
            datetime.combine(
                yesterday, datetime.min.time(), tzinfo=timezone.utc
            ).isoformat(),
            datetime.combine(
                yesterday, datetime.min.time(), tzinfo=timezone.utc
            ).isoformat(),
        ],
    )

    r = client.get(
        "/api/stats/per-day/per-day",
        params={
            "start_date": two_days_ago.isoformat(),
            "end_date": today.isoformat(),
        },
    )
    assert r.status_code == 200
    body = r.json()
    assert body["short_code"] == "per-day"
    assert body["start_date"] == two_days_ago.isoformat()
    assert body["end_date"] == today.isoformat()
    assert body["total_clicks"] == 3
    assert body["per_day"] == [
        {"date": two_days_ago.isoformat(), "clicks": 0},
        {"date": yesterday.isoformat(), "clicks": 2},
        {"date": today.isoformat(), "clicks": 1},
    ]


def test_per_day_defaults_to_last_30_days():
    r = client.post(
        "/api/shorten",
        json={
            "url": "https://example.com/per-day-default",
            "custom_alias": "per-day-default",
        },
    )
    assert r.status_code == 200
    client.get("/per-day-default", follow_redirects=False)

    today = datetime.now(timezone.utc).date()
    r = client.get("/api/stats/per-day-default/per-day")
    assert r.status_code == 200
    body = r.json()
    assert body["start_date"] == (today - timedelta(days=29)).isoformat()
    assert body["end_date"] == today.isoformat()
    assert len(body["per_day"]) == 30
    assert body["total_clicks"] == 1
    assert body["per_day"][-1] == {"date": today.isoformat(), "clicks": 1}
    assert all(entry["clicks"] == 0 for entry in body["per_day"][:-1])


def test_per_day_agrees_with_total_stats():
    r = client.post(
        "/api/shorten",
        json={
            "url": "https://example.com/per-day-total",
            "custom_alias": "per-day-total",
        },
    )
    assert r.status_code == 200

    for _ in range(3):
        client.get("/per-day-total", follow_redirects=False)

    r = client.get("/api/stats/per-day-total/per-day")
    assert r.status_code == 200
    assert r.json()["total_clicks"] == 3

    r = client.get("/api/stats/per-day-total")
    assert r.json()["clicks"] == 3


def test_per_day_unknown_code_404():
    assert (
        client.get("/api/stats/doesnotexist123/per-day").status_code == 404
    )


def test_per_day_expired_link_410():
    r = client.post(
        "/api/shorten",
        json={
            "url": "https://example.com/per-day-expired",
            "custom_alias": "per-day-expired",
        },
    )
    assert r.status_code == 200

    past = (datetime.now(timezone.utc) - timedelta(seconds=60)).isoformat()
    conn = sqlite3.connect(DB_PATH)
    conn.execute(
        "UPDATE urls SET expires_at = ? WHERE custom_alias = ?",
        (past, "per-day-expired"),
    )
    conn.commit()
    conn.close()

    r = client.get("/api/stats/per-day-expired/per-day")
    assert r.status_code == 410


def test_per_day_rejects_start_after_end():
    r = client.post(
        "/api/shorten",
        json={
            "url": "https://example.com/per-day-range",
            "custom_alias": "per-day-range",
        },
    )
    assert r.status_code == 200

    r = client.get(
        "/api/stats/per-day-range/per-day",
        params={"start_date": "2026-11-11", "end_date": "2026-11-10"},
    )
    assert r.status_code == 422


def test_per_day_rejects_bad_date_and_wide_range():
    r = client.post(
        "/api/shorten",
        json={
            "url": "https://example.com/per-day-bad-range",
            "custom_alias": "per-day-bad-range",
        },
    )
    assert r.status_code == 200

    r = client.get(
        "/api/stats/per-day-bad-range/per-day",
        params={"start_date": "2026-02-30", "end_date": "2026-03-01"},
    )
    assert r.status_code == 422

    r = client.get(
        "/api/stats/per-day-bad-range/per-day",
        params={"start_date": "not-a-date", "end_date": "2026-03-01"},
    )
    assert r.status_code == 422

    r = client.get(
        "/api/stats/per-day-bad-range/per-day",
        params={"start_date": "2025-01-01", "end_date": "2026-12-31"},
    )
    assert r.status_code == 422


def test_top_links_orders_by_clicks():
    for alias, clicks in [
        ("top-a", 3),
        ("top-b", 1),
        ("top-c", 5),
    ]:
        r = client.post(
            "/api/shorten",
            json={
                "url": f"https://example.com/{alias}",
                "custom_alias": alias,
            },
        )
        assert r.status_code == 200
        for _ in range(clicks):
            client.get(f"/{alias}", follow_redirects=False)

    r = client.get("/api/stats/top", params={"limit": 100})
    assert r.status_code == 200
    body = r.json()
    assert body["limit"] == 100
    mine = [link for link in body["links"] if link["short_code"] in ("top-a", "top-b", "top-c")]
    assert [link["short_code"] for link in mine] == ["top-c", "top-a", "top-b"]
    assert [link["clicks"] for link in mine] == [5, 3, 1]
    assert mine[0]["long_url"] == "https://example.com/top-c"


def test_top_links_limit_and_descending_order():
    r = client.get("/api/stats/top", params={"limit": 2})
    assert r.status_code == 200
    body = r.json()
    assert body["limit"] == 2
    assert len(body["links"]) == 2
    clicks = [link["clicks"] for link in body["links"]]
    assert clicks == sorted(clicks, reverse=True)


def test_top_links_default_limit_and_validation():
    r = client.get("/api/stats/top")
    assert r.status_code == 200
    body = r.json()
    assert body["limit"] == 10
    assert len(body["links"]) <= 10

    assert client.get("/api/stats/top", params={"limit": 0}).status_code == 422
    assert client.get("/api/stats/top", params={"limit": 101}).status_code == 422


def test_top_links_excludes_expired():
    r = client.post(
        "/api/shorten",
        json={
            "url": "https://example.com/top-expired",
            "custom_alias": "top-expired",
        },
    )
    assert r.status_code == 200
    for _ in range(5):
        client.get("/top-expired", follow_redirects=False)

    past = (datetime.now(timezone.utc) - timedelta(seconds=60)).isoformat()
    conn = sqlite3.connect(DB_PATH)
    conn.execute(
        "UPDATE urls SET expires_at = ? WHERE custom_alias = ?",
        (past, "top-expired"),
    )
    conn.commit()
    conn.close()

    r = client.get("/api/stats/top", params={"limit": 100})
    assert r.status_code == 200
    assert all(
        link["short_code"] != "top-expired" for link in r.json()["links"]
    )


def test_top_links_shows_alias_and_generated_code():
    r = client.post(
        "/api/shorten",
        json={
            "url": "https://example.com/top-alias",
            "custom_alias": "top-alias",
        },
    )
    assert r.status_code == 200
    client.get("/top-alias", follow_redirects=False)

    r = client.post(
        "/api/shorten", json={"url": "https://example.com/top-generated"}
    )
    assert r.status_code == 200
    generated = r.json()["short_code"]
    client.get(f"/{generated}", follow_redirects=False)

    r = client.get("/api/stats/top", params={"limit": 100})
    assert r.status_code == 200
    by_code = {link["short_code"]: link for link in r.json()["links"]}
    assert by_code["top-alias"]["clicks"] == 1
    assert by_code["top-alias"]["long_url"] == "https://example.com/top-alias"
    assert by_code[generated]["clicks"] == 1
    assert by_code[generated]["long_url"] == "https://example.com/top-generated"



def test_deactivate_link_stops_redirect_and_stats():
    r = client.post(
        "/api/shorten",
        json={
            "url": "https://example.com/deactivate",
            "custom_alias": "deactivate",
        },
    )
    assert r.status_code == 200

    r = client.get("/deactivate", follow_redirects=False)
    assert r.status_code in (307, 308)

    r = client.delete("/api/links/deactivate")
    assert r.status_code == 200
    body = r.json()
    assert body["short_code"] == "deactivate"
    assert body["long_url"] == "https://example.com/deactivate"
    assert body["clicks"] == 1
    assert body["active"] is False

    assert client.get("/deactivate", follow_redirects=False).status_code == 410
    assert client.get("/api/stats/deactivate").status_code == 410
    assert client.get("/api/stats/deactivate/per-day").status_code == 410


def test_deactivate_unknown_code_404():
    assert client.delete("/api/links/doesnotexist123").status_code == 404


def test_deactivate_is_idempotent():
    r = client.post(
        "/api/shorten",
        json={
            "url": "https://example.com/deactivate-twice",
            "custom_alias": "deactivate-twice",
        },
    )
    assert r.status_code == 200

    first = client.delete("/api/links/deactivate-twice")
    assert first.status_code == 200
    assert first.json()["active"] is False

    second = client.delete("/api/links/deactivate-twice")
    assert second.status_code == 200
    assert second.json()["active"] is False


def test_deactivated_link_excluded_from_top_links():
    r = client.post(
        "/api/shorten",
        json={
            "url": "https://example.com/deactivate-top",
            "custom_alias": "deactivate-top",
        },
    )
    assert r.status_code == 200
    for _ in range(5):
        client.get("/deactivate-top", follow_redirects=False)

    r = client.delete("/api/links/deactivate-top")
    assert r.status_code == 200

    r = client.get("/api/stats/top", params={"limit": 100})
    assert r.status_code == 200
    assert all(
        link["short_code"] != "deactivate-top" for link in r.json()["links"]
    )


def test_deactivated_link_clicks_not_counted():
    r = client.post(
        "/api/shorten",
        json={
            "url": "https://example.com/deactivate-no-count",
            "custom_alias": "deactivate-no-count",
        },
    )
    assert r.status_code == 200

    client.get("/deactivate-no-count", follow_redirects=False)
    assert client.delete("/api/links/deactivate-no-count").status_code == 200

    r = client.get("/deactivate-no-count", follow_redirects=False)
    assert r.status_code == 410

    conn = sqlite3.connect(DB_PATH)
    clicks = conn.execute(
        "SELECT clicks FROM urls WHERE custom_alias = ?",
        ("deactivate-no-count",),
    ).fetchone()[0]
    conn.close()
    assert clicks == 1


def test_duplicate_url_after_deactivate_creates_new_link():
    first = client.post(
        "/api/shorten", json={"url": "https://example.com/deactivate-dup"}
    )
    assert first.status_code == 200
    old_code = first.json()["short_code"]

    assert client.delete(f"/api/links/{old_code}").status_code == 200

    second = client.post(
        "/api/shorten", json={"url": "https://example.com/deactivate-dup"}
    )
    assert second.status_code == 200
    assert second.json()["short_code"] != old_code

    r = client.get(f"/{second.json()['short_code']}", follow_redirects=False)
    assert r.status_code in (307, 308)


def test_deactivated_alias_still_reserved():
    r = client.post(
        "/api/shorten",
        json={
            "url": "https://example.com/deactivate-alias",
            "custom_alias": "deactivate-alias",
        },
    )
    assert r.status_code == 200

    assert client.delete("/api/links/deactivate-alias").status_code == 200

    r = client.post(
        "/api/shorten",
        json={
            "url": "https://example.com/other-url",
            "custom_alias": "deactivate-alias",
        },
    )
    assert r.status_code == 409


def test_deactivate_evicts_cached_redirect():
    r = client.post(
        "/api/shorten",
        json={
            "url": "https://example.com/deactivate-cached",
            "custom_alias": "deactivate-cached",
        },
    )
    assert r.status_code == 200

    r = client.get("/deactivate-cached", follow_redirects=False)
    assert r.status_code in (307, 308)
    assert "deactivate-cached" in redirect_cache

    assert client.delete("/api/links/deactivate-cached").status_code == 200
    assert "deactivate-cached" not in redirect_cache

    r = client.get("/deactivate-cached", follow_redirects=False)
    assert r.status_code == 410


def test_deactivate_evicts_cached_generated_code():
    r = client.post(
        "/api/shorten",
        json={"url": "https://example.com/deactivate-cached-generated"},
    )
    assert r.status_code == 200
    code = r.json()["short_code"]

    r = client.get(f"/{code}", follow_redirects=False)
    assert r.status_code in (307, 308)
    assert code in redirect_cache

    assert client.delete(f"/api/links/{code}").status_code == 200
    assert code not in redirect_cache

    r = client.get(f"/{code}", follow_redirects=False)
    assert r.status_code == 410


def test_deactivate_generated_code():
    r = client.post(
        "/api/shorten", json={"url": "https://example.com/deactivate-generated"}
    )
    assert r.status_code == 200
    code = r.json()["short_code"]

    r = client.delete(f"/api/links/{code}")
    assert r.status_code == 200
    assert r.json()["short_code"] == code
    assert r.json()["active"] is False

    assert client.get(f"/{code}", follow_redirects=False).status_code == 410


def test_deactivate_expired_link_still_works():
    r = client.post(
        "/api/shorten",
        json={
            "url": "https://example.com/deactivate-expired",
            "custom_alias": "deactivate-expired",
        },
    )
    assert r.status_code == 200

    past = (datetime.now(timezone.utc) - timedelta(seconds=60)).isoformat()
    conn = sqlite3.connect(DB_PATH)
    conn.execute(
        "UPDATE urls SET expires_at = ? WHERE custom_alias = ?",
        (past, "deactivate-expired"),
    )
    conn.commit()
    conn.close()

    r = client.delete("/api/links/deactivate-expired")
    assert r.status_code == 200
    assert r.json()["active"] is False


def _list_all_mine(prefix: str, per_page: int = 100):
    """Collect every link whose short_code starts with prefix, in order.

    The database is shared across tests, so the listing is filtered to
    this test's own links. Pages are walked until total_pages is reached.
    """
    mine = []
    page = 1
    while True:
        r = client.get("/api/links", params={"page": page, "per_page": per_page})
        assert r.status_code == 200
        body = r.json()
        mine.extend(
            link for link in body["links"] if link["short_code"].startswith(prefix)
        )
        if page >= body["total_pages"]:
            return mine, body
        page += 1


def test_list_links_returns_newest_first():
    aliases = [f"list-new-{i}" for i in range(3)]
    for alias in aliases:
        r = client.post(
            "/api/shorten",
            json={
                "url": f"https://example.com/{alias}",
                "custom_alias": alias,
            },
        )
        assert r.status_code == 200

    mine, body = _list_all_mine("list-new-")
    assert [link["short_code"] for link in mine] == list(reversed(aliases))
    assert all(link["long_url"].startswith("https://example.com/list-new-") for link in mine)
    assert all(link["clicks"] == 0 for link in mine)
    assert all(link["active"] is True for link in mine)
    assert all(link["expires_at"] is None for link in mine)
    assert body["total"] >= 3
    assert body["page"] == 1
    assert body["per_page"] == 100


def test_list_links_paginates():
    aliases = [f"list-page-{i}" for i in range(5)]
    for alias in aliases:
        r = client.post(
            "/api/shorten",
            json={
                "url": f"https://example.com/{alias}",
                "custom_alias": alias,
            },
        )
        assert r.status_code == 200

    # Walk the pages two at a time, collecting only this test's links.
    # The page size applies to the whole table, so a page may hold fewer
    # than two of mine; what matters is that every one of mine shows up
    # exactly once, in newest-first order, across the pages.
    mine, _ = _list_all_mine("list-page-", per_page=2)
    assert [link["short_code"] for link in mine] == list(reversed(aliases))

    first = client.get("/api/links", params={"page": 1, "per_page": 2})
    assert first.status_code == 200
    assert first.json()["page"] == 1
    assert first.json()["per_page"] == 2
    assert len(first.json()["links"]) == 2
    assert first.json()["total_pages"] >= 1
    assert first.json()["total"] >= 5

    # A page past the end returns an empty list, not an error.
    far = client.get(
        "/api/links", params={"page": first.json()["total_pages"] + 1, "per_page": 2}
    )
    assert far.status_code == 200
    assert far.json()["links"] == []


def test_list_links_default_page_size_and_validation():
    r = client.get("/api/links")
    assert r.status_code == 200
    body = r.json()
    assert body["page"] == 1
    assert body["per_page"] == 20
    assert len(body["links"]) <= 20

    assert client.get("/api/links", params={"page": 0}).status_code == 422
    assert client.get("/api/links", params={"per_page": 0}).status_code == 422
    assert client.get("/api/links", params={"per_page": 101}).status_code == 422


def test_list_links_includes_deactivated_and_expired():
    r = client.post(
        "/api/shorten",
        json={
            "url": "https://example.com/list-dead",
            "custom_alias": "list-dead",
        },
    )
    assert r.status_code == 200
    assert client.delete("/api/links/list-dead").status_code == 200

    r = client.post(
        "/api/shorten",
        json={
            "url": "https://example.com/list-old",
            "custom_alias": "list-old",
            "expires_in_seconds": 3600,
        },
    )
    assert r.status_code == 200
    past = (datetime.now(timezone.utc) - timedelta(seconds=60)).isoformat()
    conn = sqlite3.connect(DB_PATH)
    conn.execute(
        "UPDATE urls SET expires_at = ? WHERE custom_alias = ?",
        (past, "list-old"),
    )
    conn.commit()
    conn.close()

    mine, _ = _list_all_mine("list-")
    by_code = {link["short_code"]: link for link in mine}
    assert by_code["list-dead"]["active"] is False
    assert by_code["list-old"]["active"] is True
    assert by_code["list-old"]["expires_at"] == past


def test_list_links_shows_clicks_and_generated_code():
    r = client.post(
        "/api/shorten", json={"url": "https://example.com/list-clicks"}
    )
    assert r.status_code == 200
    code = r.json()["short_code"]
    for _ in range(2):
        client.get(f"/{code}", follow_redirects=False)

    r = client.get("/api/links", params={"page": 1, "per_page": 100})
    assert r.status_code == 200
    by_code = {link["short_code"]: link for link in r.json()["links"]}
    assert by_code[code]["clicks"] == 2
    assert by_code[code]["long_url"] == "https://example.com/list-clicks"
    assert by_code[code]["active"] is True


# Day 12: URL validation hardening.


def test_shorten_rejects_non_http_schemes():
    for bad_url in [
        "ftp://example.com/file.txt",
        "javascript:alert(1)",
        "file:///etc/passwd",
        "mailto:someone@example.com",
    ]:
        r = client.post("/api/shorten", json={"url": bad_url})
        assert r.status_code == 422, bad_url


def test_shorten_rejects_malformed_urls():
    for bad_url in [
        "not-a-url",
        "example.com/page",
        "https://",
        "https://exa mple.com/page",
        "",
    ]:
        r = client.post("/api/shorten", json={"url": bad_url})
        assert r.status_code == 422, bad_url


def test_shorten_rejects_credentials_in_url():
    r = client.post(
        "/api/shorten",
        json={"url": "https://user:secret@example.com/page"},
    )
    assert r.status_code == 422

    r = client.post(
        "/api/shorten", json={"url": "https://user@example.com/page"}
    )
    assert r.status_code == 422


def test_shorten_rejects_private_and_loopback_hosts():
    for bad_url in [
        "http://localhost/page",
        "http://localhost:8000/page",
        "http://127.0.0.1/page",
        "http://10.0.0.5/page",
        "http://172.16.0.1/page",
        "http://192.168.1.1/page",
        "http://169.254.1.1/page",
        "http://0.0.0.0/page",
        "http://[::1]/page",
        "http://[fe80::1]/page",
    ]:
        r = client.post("/api/shorten", json={"url": bad_url})
        assert r.status_code == 422, bad_url


def test_shorten_rejects_bare_and_internal_hostnames():
    for bad_url in [
        "https://example",
        "https://printer.local/page",
        "https://host.internal/page",
        "https://intranet.lan/page",
        "https://foo_bar.example.com/page",
        "https://example.123/page",
        "https://-bad.example.com/page",
        "https://example.com./page",
    ]:
        r = client.post("/api/shorten", json={"url": bad_url})
        assert r.status_code == 422, bad_url


def test_shorten_rejects_overlong_url():
    long_url = "https://example.com/" + "a" * 2030
    assert len(long_url) > 2048
    r = client.post("/api/shorten", json={"url": long_url})
    assert r.status_code == 422


def test_shorten_accepts_valid_public_urls():
    for good_url in [
        "https://example.com/valid-public",
        "https://sub.example.com:8443/path?query=1",
        "http://example.org/page",
        "https://8.8.8.8/public-ip",
        "https://EXAMPLE.com/upper-host",
    ]:
        r = client.post("/api/shorten", json={"url": good_url})
        assert r.status_code == 200, good_url


def test_rejected_url_creates_no_link():
    conn = sqlite3.connect(DB_PATH)
    before = conn.execute("SELECT COUNT(*) FROM urls").fetchone()[0]
    conn.close()

    r = client.post("/api/shorten", json={"url": "http://192.168.1.1/secret"})
    assert r.status_code == 422

    conn = sqlite3.connect(DB_PATH)
    after = conn.execute("SELECT COUNT(*) FROM urls").fetchone()[0]
    conn.close()
    assert after == before


def test_invalid_urls_do_not_consume_rate_limit():
    for _ in range(10):
        r = client.post("/api/shorten", json={"url": "http://localhost/blocked"})
        assert r.status_code == 422

    r = client.post(
        "/api/shorten", json={"url": "https://example.com/rate-limit-kept"}
    )
    assert r.status_code == 200


def _summary():
    r = client.get("/api/stats/summary")
    assert r.status_code == 200
    return r.json()


def test_summary_totals_track_new_links_and_clicks():
    before = _summary()

    r = client.post(
        "/api/shorten",
        json={
            "url": "https://example.com/summary-a",
            "custom_alias": "summary-a",
        },
    )
    assert r.status_code == 200
    client.get("/summary-a", follow_redirects=False)

    r = client.post(
        "/api/shorten", json={"url": "https://example.com/summary-b"}
    )
    assert r.status_code == 200
    code_b = r.json()["short_code"]
    for _ in range(2):
        client.get(f"/{code_b}", follow_redirects=False)

    r = client.post(
        "/api/shorten", json={"url": "https://example.com/summary-c"}
    )
    assert r.status_code == 200

    after = _summary()
    assert after["total_links"] == before["total_links"] + 3
    assert after["active_links"] == before["active_links"] + 3
    assert after["total_clicks"] == before["total_clicks"] + 3


def test_summary_top_link_agrees_with_top_links():
    r = client.post(
        "/api/shorten",
        json={
            "url": "https://example.com/summary-top",
            "custom_alias": "summary-top",
        },
    )
    assert r.status_code == 200
    for _ in range(10):
        client.get("/summary-top", follow_redirects=False)

    summary = _summary()
    assert summary["top_link"] is not None
    assert summary["top_link"]["short_code"] == "summary-top"
    assert summary["top_link"]["long_url"] == "https://example.com/summary-top"
    assert summary["top_link"]["clicks"] == 10

    r = client.get("/api/stats/top", params={"limit": 1})
    assert r.status_code == 200
    assert r.json()["links"][0] == summary["top_link"]


def test_summary_excludes_expired_and_deactivated():
    r = client.post(
        "/api/shorten",
        json={
            "url": "https://example.com/summary-expired",
            "custom_alias": "summary-expired",
        },
    )
    assert r.status_code == 200
    for _ in range(5):
        client.get("/summary-expired", follow_redirects=False)

    r = client.post(
        "/api/shorten",
        json={
            "url": "https://example.com/summary-deactivated",
            "custom_alias": "summary-deactivated",
        },
    )
    assert r.status_code == 200
    for _ in range(3):
        client.get("/summary-deactivated", follow_redirects=False)

    before = _summary()

    past = (datetime.now(timezone.utc) - timedelta(seconds=60)).isoformat()
    conn = sqlite3.connect(DB_PATH)
    conn.execute(
        "UPDATE urls SET expires_at = ? WHERE custom_alias = ?",
        (past, "summary-expired"),
    )
    conn.commit()
    conn.close()

    r = client.delete("/api/links/summary-deactivated")
    assert r.status_code == 200

    after = _summary()
    assert after["total_links"] == before["total_links"]
    assert after["active_links"] == before["active_links"] - 2
    assert after["total_clicks"] == before["total_clicks"]
    assert after["top_link"] is not None
    assert after["top_link"]["short_code"] not in (
        "summary-expired",
        "summary-deactivated",
    )


def test_summary_empty_service(monkeypatch, tmp_path):
    monkeypatch.setattr(main_module, "DB_PATH", tmp_path / "empty.db")
    summary = _summary()
    assert summary == {
        "total_links": 0,
        "active_links": 0,
        "total_clicks": 0,
        "top_link": None,
    }

