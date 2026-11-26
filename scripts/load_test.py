"""Load test for the URL shortener (Day 15).

Hammers a running server with two scenarios and prints latency and
throughput numbers:

- redirect storm: GET /{code} for seeded links, the hot path. This is
  the read-heavy workload a shortener lives or dies by. The same few
  codes are hit over and over, so after the first request each redirect
  is served from the in-memory cache (Day 5), while every redirect
  still writes its click to SQLite.
- shorten load: POST /api/shorten with a fresh URL per request. Each
  request carries a different fake client IP (X-Forwarded-For), because
  the limiter is per IP (Day 6): one IP would measure the limiter, not
  the handler. Rotating IPs simulates many clients.

Run it against a server you started yourself:

    uvicorn app.main:app --port 8000
    python scripts/load_test.py --base-url http://127.0.0.1:8000

Or let the script start (and stop) its own server on a scratch
database, so the benchmark never touches the real urls.db:

    python scripts/load_test.py --serve

Options: --redirect-requests, --redirect-concurrency,
--shorten-requests, --shorten-concurrency, --seed-links, --port,
--output (write the JSON report to a file).

Only httpx (already in requirements.txt) is used for the client, plus
the standard library. The server is started with uvicorn, also already
a dependency. The scratch database is chosen with the URL_SHORTENER_DB
environment variable (Day 15), and deleted when the run finishes.
"""

import argparse
import asyncio
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx

# How many fake client IPs the shorten scenario rotates through. The
# limiter allows 10 requests per minute per IP, so this many IPs keep
# a few hundred shorten requests clear of the limit.
SHORTEN_IP_POOL = 50

# Where the seeded links point. example.com is a stable, public
# destination that passes URL validation (Day 12).
SEED_URL_BASE = "https://example.com/bench"


def percentile(sorted_values, p):
    """Return the p-th percentile of an already sorted list of numbers.

    Linear interpolation between the two nearest ranks, so p50 of
    [10, 20, 30, 40] is 25, not 20 or 30. Raises ValueError on an
    empty list: a percentile of no measurements means nothing.
    """
    if not sorted_values:
        raise ValueError("percentile of an empty list is undefined")
    if len(sorted_values) == 1:
        return sorted_values[0]
    rank = (p / 100) * (len(sorted_values) - 1)
    low = int(rank)
    high = min(low + 1, len(sorted_values) - 1)
    weight = rank - low
    return sorted_values[low] * (1 - weight) + sorted_values[high] * weight


def summarize(latencies_ms, statuses):
    """Summarise one scenario: counts, latency stats, status breakdown.

    latencies_ms is a list of per-request latencies in milliseconds,
    statuses the matching list of HTTP status codes (None when the
    request failed before a response arrived). A request counts as ok
    when its status is below 400, which covers the 307 redirects and
    the 200 shortens; anything else, including a failed request, is an
    error. All latency figures are in milliseconds, rounded to two
    decimals for the report.
    """
    ordered = sorted(latencies_ms)
    status_counts = {}
    for status in statuses:
        key = str(status) if status is not None else "error"
        status_counts[key] = status_counts.get(key, 0) + 1
    ok = sum(count for status, count in status_counts.items()
             if status != "error" and int(status) < 400)
    return {
        "requests": len(latencies_ms),
        "ok": ok,
        "errors": len(latencies_ms) - ok,
        "mean_ms": round(sum(ordered) / len(ordered), 2),
        "p50_ms": round(percentile(ordered, 50), 2),
        "p95_ms": round(percentile(ordered, 95), 2),
        "p99_ms": round(percentile(ordered, 99), 2),
        "max_ms": round(ordered[-1], 2),
        "status_counts": status_counts,
    }


async def _one_request(client, semaphore, method, path, headers, json_body):
    """Fire one request and return (status code or None, latency ms)."""
    async with semaphore:
        start = time.perf_counter()
        try:
            response = await client.request(
                method, path, headers=headers, json=json_body
            )
            status = response.status_code
        except httpx.HTTPError:
            status = None
        latency_ms = (time.perf_counter() - start) * 1000
        return status, latency_ms


async def run_requests(client, specs, concurrency):
    """Run a list of request specs concurrently, return a summary.

    Each spec is (method, path, headers, json_body). At most
    `concurrency` requests are in flight at once, which is what makes
    the concurrency flag meaningful: it is the number of simultaneous
    clients, not just the total request count.
    """
    semaphore = asyncio.Semaphore(concurrency)
    tasks = [
        _one_request(client, semaphore, method, path, headers, json_body)
        for method, path, headers, json_body in specs
    ]
    results = await asyncio.gather(*tasks)
    statuses = [status for status, _ in results]
    latencies = [latency for _, latency in results]
    return summarize(latencies, statuses)


def _fake_ip(index):
    """Return a distinct fake client IP for request number `index`."""
    return f"10.0.0.{(index % SHORTEN_IP_POOL) + 1}"


async def seed_links(client, count):
    """Create `count` links and return their short codes.

    Each seed uses its own fake client IP, so seeding does not trip
    the per-IP rate limiter. A failed seed raises RuntimeError: a
    benchmark over links that were never created would measure 404s.
    """
    codes = []
    for i in range(count):
        response = await client.post(
            "/api/shorten",
            json={"url": f"{SEED_URL_BASE}/{i}"},
            headers={"X-Forwarded-For": _fake_ip(i)},
        )
        if response.status_code != 200:
            raise RuntimeError(
                f"Seeding link {i} failed with {response.status_code}: "
                f"{response.text[:200]}"
            )
        codes.append(response.json()["short_code"])
    return codes


async def run_benchmark(
    base_url,
    *,
    redirect_requests=2000,
    redirect_concurrency=20,
    shorten_requests=200,
    shorten_concurrency=10,
    seed_links_count=20,
    client=None,
):
    """Run both scenarios and return the full report dict.

    Pass a client to run against an in-process app (tests do this with
    an ASGI transport); otherwise one is created for base_url. The
    report carries the settings used, so a number is never quoted
    without the concurrency and request count behind it.
    """
    own_client = client is None
    if own_client:
        # trust_env=False: the load test talks to a local server, so
        # proxy settings must never apply, and some environments set
        # a no_proxy list (e.g. a bare "[::1]" entry) that httpx
        # cannot parse when it reads proxy settings from the env.
        client = httpx.AsyncClient(base_url=base_url, trust_env=False)
    try:
        started = time.perf_counter()
        codes = await seed_links(client, seed_links_count)
        redirect_specs = [
            ("GET", f"/{codes[i % len(codes)]}", None, None)
            for i in range(redirect_requests)
        ]
        redirect = await run_requests(
            client, redirect_specs, redirect_concurrency
        )
        shorten_specs = [
            (
                "POST",
                "/api/shorten",
                {"X-Forwarded-For": _fake_ip(i)},
                {"url": f"{SEED_URL_BASE}/load-{i}"},
            )
            for i in range(shorten_requests)
        ]
        shorten = await run_requests(
            client, shorten_specs, shorten_concurrency
        )
        elapsed = time.perf_counter() - started
    finally:
        if own_client:
            await client.aclose()
    total = redirect_requests + shorten_requests
    return {
        "base_url": base_url,
        "seed_links": seed_links_count,
        "redirect_requests": redirect_requests,
        "redirect_concurrency": redirect_concurrency,
        "shorten_requests": shorten_requests,
        "shorten_concurrency": shorten_concurrency,
        "elapsed_seconds": round(elapsed, 2),
        "overall_requests_per_second": round(total / elapsed, 1),
        "redirect": redirect,
        "shorten": shorten,
    }


def format_report(report):
    """Render the report as a human-readable table."""
    redirect = report["redirect"]
    shorten = report["shorten"]
    redirect_rps = round(
        report["redirect_requests"]
        / max(report["elapsed_seconds"], 0.001),
        1,
    )
    lines = [
        "URL shortener load test",
        f"Target: {report['base_url']} "
        f"({report['seed_links']} seeded links, "
        f"{report['elapsed_seconds']}s total)",
        "",
        "Redirects "
        f"({report['redirect_requests']} requests, "
        f"concurrency {report['redirect_concurrency']}):",
        f"  throughput: {redirect_rps} req/s",
        f"  ok: {redirect['ok']}, errors: {redirect['errors']}",
        f"  mean: {redirect['mean_ms']} ms, "
        f"p50: {redirect['p50_ms']} ms, "
        f"p95: {redirect['p95_ms']} ms, "
        f"p99: {redirect['p99_ms']} ms, "
        f"max: {redirect['max_ms']} ms",
        f"  statuses: {redirect['status_counts']}",
        "",
        "Shortens "
        f"({report['shorten_requests']} requests, "
        f"concurrency {report['shorten_concurrency']}):",
        f"  ok: {shorten['ok']}, errors: {shorten['errors']}",
        f"  mean: {shorten['mean_ms']} ms, "
        f"p50: {shorten['p50_ms']} ms, "
        f"p95: {shorten['p95_ms']} ms, "
        f"p99: {shorten['p99_ms']} ms, "
        f"max: {shorten['max_ms']} ms",
        f"  statuses: {shorten['status_counts']}",
        "",
        f"Overall: {report['overall_requests_per_second']} req/s",
    ]
    return "\n".join(lines)


async def _wait_for_server(base_url, timeout_seconds=30):
    """Poll the summary endpoint until the server answers, or time out."""
    deadline = time.monotonic() + timeout_seconds
    # trust_env=False, see run_benchmark: proxy settings must never
    # apply to a local server, and httpx cannot parse some no_proxy
    # entries this environment sets.
    async with httpx.AsyncClient(
        base_url=base_url, trust_env=False
    ) as client:
        while time.monotonic() < deadline:
            try:
                response = await client.get("/api/stats/summary")
                if response.status_code == 200:
                    return
            except httpx.HTTPError:
                pass
            await asyncio.sleep(0.2)
    raise RuntimeError(f"Server at {base_url} did not start in time")


def serve_and_run(port, **benchmark_kwargs):
    """Start a server on a scratch database, benchmark it, shut it down.

    The server runs in a subprocess with URL_SHORTENER_DB pointed at a
    temporary file, so the benchmark never touches the real urls.db.
    The temporary directory, database included, is deleted when the
    run finishes, even if the benchmark raises.
    """
    repo_root = Path(__file__).resolve().parent.parent
    base_url = f"http://127.0.0.1:{port}"
    with tempfile.TemporaryDirectory(prefix="url-shortener-bench-") as tmp:
        env = dict(os.environ)
        env["URL_SHORTENER_DB"] = str(Path(tmp) / "bench.db")
        proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "uvicorn",
                "app.main:app",
                "--port",
                str(port),
                "--log-level",
                "error",
            ],
            cwd=str(repo_root),
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            asyncio.run(_wait_for_server(base_url))
            return asyncio.run(
                run_benchmark(base_url, **benchmark_kwargs)
            )
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()


def main(argv=None):
    """Parse arguments, run the benchmark, print the report."""
    parser = argparse.ArgumentParser(
        description="Load test the URL shortener and print benchmark numbers."
    )
    parser.add_argument(
        "--base-url",
        default="http://127.0.0.1:8000",
        help="Server to test (ignored with --serve)",
    )
    parser.add_argument(
        "--serve",
        action="store_true",
        help="Start a server on a scratch database, test it, stop it",
    )
    parser.add_argument(
        "--port", type=int, default=8001, help="Port for --serve (default 8001)"
    )
    parser.add_argument(
        "--redirect-requests", type=int, default=2000,
        help="Redirect requests to fire (default 2000)",
    )
    parser.add_argument(
        "--redirect-concurrency", type=int, default=20,
        help="Simultaneous redirect clients (default 20)",
    )
    parser.add_argument(
        "--shorten-requests", type=int, default=200,
        help="Shorten requests to fire (default 200)",
    )
    parser.add_argument(
        "--shorten-concurrency", type=int, default=10,
        help="Simultaneous shorten clients (default 10)",
    )
    parser.add_argument(
        "--seed-links", type=int, default=20,
        help="Links to seed for the redirect storm (default 20)",
    )
    parser.add_argument(
        "--output",
        help="Write the JSON report to this file as well as printing it",
    )
    args = parser.parse_args(argv)
    kwargs = {
        "redirect_requests": args.redirect_requests,
        "redirect_concurrency": args.redirect_concurrency,
        "shorten_requests": args.shorten_requests,
        "shorten_concurrency": args.shorten_concurrency,
        "seed_links_count": args.seed_links,
    }
    if args.serve:
        report = serve_and_run(args.port, **kwargs)
    else:
        report = asyncio.run(
            run_benchmark(args.base_url, **kwargs)
        )
    print(format_report(report))
    if args.output:
        Path(args.output).write_text(json.dumps(report, indent=2) + "\n")
        print(f"\nJSON report written to {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
