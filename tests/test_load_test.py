"""Tests for the Day 15 load-test script (scripts/load_test.py).

The helpers are tested as pure functions, and the benchmark runner is
tested end to end in-process, through httpx's ASGI transport, so no
real server is needed. One test also exercises --serve mode, which
starts a real uvicorn server on a scratch database, and checks the
real database is untouched by it.
"""

import asyncio
import sqlite3

import httpx
import pytest

import app.main as main_module
from app.main import DB_PATH, app, redirect_cache
from scripts.load_test import (
    format_report,
    percentile,
    run_benchmark,
    run_requests,
    seed_links,
    serve_and_run,
    summarize,
)


@pytest.fixture(autouse=True)
def _reset_state():
    """Each test starts with clean rate limits and an empty cache."""
    main_module.reset_rate_limits()
    redirect_cache.clear()


def _in_process_client():
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        # trust_env=False: httpx cannot parse this environment's
        # no_proxy list (a bare "[::1]" entry), and a local test
        # client must never go through a proxy anyway.
        trust_env=False,
    )


def test_percentile_median_and_edges():
    values = [10, 20, 30, 40]
    assert percentile(values, 0) == 10
    assert percentile(values, 50) == 25
    assert percentile(values, 100) == 40
    assert percentile(values, 25) == 17.5


def test_percentile_single_value():
    assert percentile([7], 95) == 7


def test_percentile_empty_raises():
    with pytest.raises(ValueError):
        percentile([], 50)


def test_summarize_counts_and_latency():
    summary = summarize([10, 20, 30], [200, 307, 500])
    assert summary["requests"] == 3
    assert summary["ok"] == 2
    assert summary["errors"] == 1
    assert summary["mean_ms"] == 20
    assert summary["p50_ms"] == 20
    assert summary["max_ms"] == 30
    assert summary["status_counts"] == {"200": 1, "307": 1, "500": 1}


def test_summarize_counts_failed_request_as_error():
    summary = summarize([5, 8], [200, None])
    assert summary["ok"] == 1
    assert summary["errors"] == 1
    assert summary["status_counts"] == {"200": 1, "error": 1}


def test_run_requests_reports_real_latencies():
    async def _run():
        async with _in_process_client() as client:
            specs = [("GET", "/api/stats/summary", None, None)] * 10
            return await run_requests(client, specs, concurrency=4)

    summary = asyncio.run(_run())
    assert summary["requests"] == 10
    assert summary["ok"] == 10
    assert summary["errors"] == 0
    assert summary["mean_ms"] > 0
    assert summary["status_counts"] == {"200": 10}


def test_seed_links_creates_distinct_codes():
    async def _run():
        async with _in_process_client() as client:
            return await seed_links(client, 3)

    codes = asyncio.run(_run())
    assert len(codes) == 3
    assert len(set(codes)) == 3


def test_benchmark_end_to_end_in_process():
    """A small benchmark run works and reports honest counts.

    Twelve shorten requests from distinct IPs must all succeed: if
    the runner used one IP, the 10-per-minute limiter would 429 the
    last two, so this also proves the IP rotation works.
    """
    async def _run():
        async with _in_process_client() as client:
            return await run_benchmark(
                "http://test",
                redirect_requests=20,
                redirect_concurrency=4,
                shorten_requests=12,
                shorten_concurrency=2,
                seed_links_count=3,
                client=client,
            )

    report = asyncio.run(_run())
    assert report["redirect"]["requests"] == 20
    assert report["redirect"]["ok"] == 20
    assert report["redirect"]["errors"] == 0
    assert report["redirect"]["status_counts"] == {"307": 20}
    assert report["shorten"]["requests"] == 12
    assert report["shorten"]["ok"] == 12
    assert report["shorten"]["errors"] == 0
    assert report["shorten"]["status_counts"] == {"200": 12}
    assert report["overall_requests_per_second"] > 0
    text = format_report(report)
    assert "20 requests" in text
    assert "req/s" in text


def test_serve_and_run_uses_scratch_database():
    """--serve mode benchmarks a scratch DB and leaves the real one alone."""
    before = sqlite3.connect(DB_PATH).execute(
        "SELECT COUNT(*) FROM urls"
    ).fetchone()[0]
    report = serve_and_run(
        8001,
        redirect_requests=5,
        redirect_concurrency=2,
        shorten_requests=2,
        shorten_concurrency=1,
        seed_links_count=2,
    )
    assert report["redirect"]["ok"] == 5
    assert report["shorten"]["ok"] == 2
    after = sqlite3.connect(DB_PATH).execute(
        "SELECT COUNT(*) FROM urls"
    ).fetchone()[0]
    assert after == before
