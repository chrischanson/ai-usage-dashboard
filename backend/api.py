"""FastAPI app factory for the AI Usage Dashboard."""
import os
import threading
import time
from contextlib import asynccontextmanager, contextmanager
from fastapi import FastAPI, Query
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, RedirectResponse, JSONResponse

from db import (
    latest_usage,
    history,
    history_by_source,
    downsample_history,
    window_summary,
    warm_caches,
    latest_quota,
    metrics,
)
from db import connect as _db_connect, init_schema
from source_registry import get_all_names, is_valid_source


def error_response(code: str, message: str, status: int = 400):
    return JSONResponse(
        status_code=status,
        content={"error": {"code": code, "message": message}},
    )


_quota_cache: dict = {}
_QUOTA_TTL_SECONDS = 60

# Floor between *live collection attempts* for one source, however many forced
# refreshes arrive. `?force=true` deliberately bypasses the TTL, which makes it
# the one route that spawns a subprocess (`codex app-server`) and calls an
# upstream API with the user's credentials on demand -- so without a floor, a
# caller who can reach the port can drive one process spawn per request.
#
# Attempts are tracked, not successes: a failing source is never cached (a
# cached failure would pin an error in front of good data), so keying off the
# cache alone would leave exactly the failing case unthrottled.
_FORCE_MIN_INTERVAL_SECONDS = 10
_last_fetch_attempt: dict = {}

# Endpoints are sync `def` routes, so FastAPI runs each request in a
# threadpool worker -> concurrent requests are real concurrent threads, not
# coroutines on one loop, and a plain threading.Lock is the right primitive.
# One lock per source (not a single global lock) so refreshing 'codex' never
# blocks a concurrent request for 'claude'.
_quota_locks: dict = {}
_quota_locks_guard = threading.Lock()


def _lock_for(source: str) -> threading.Lock:
    with _quota_locks_guard:
        lock = _quota_locks.get(source)
        if lock is None:
            lock = _quota_locks[source] = threading.Lock()
        return lock


# How stale a persisted snapshot may be before the UI should say so. Three
# poll intervals: one missed cycle is normal jitter, three is a real problem.
_STALE_AFTER_SECONDS = 1800


def _is_live_result(raw) -> bool:
    """True only for a fetch that actually produced quota data.

    A hard `error` is a failure. So is `quota_error`, which means the plan was
    readable but the quota read itself failed -- useful to display, but not a
    successful live reading and never cacheable as one.
    """
    if not isinstance(raw, dict) or not raw:
        return False
    return 'error' not in raw and 'quota_error' not in raw


def _get_cached_quota(source: str, fetcher, force: bool = False,
                      min_interval: float = None):
    """Fetch a source's raw quota, memoized for _QUOTA_TTL_SECONDS.

    Returns `(raw, live)`. A failed fetch is never written to the cache: doing
    so would pin an error in front of good data for the whole TTL, and would
    make the next forced refresh a no-op.

    A forced refresh skips the TTL but not `min_interval`: within that floor of
    the last attempt it serves what it already has rather than collecting
    again. Recently cached data is still returned as live -- it is at most
    `min_interval` old -- so a user pressing Refresh twice sees real data, not
    an error.
    """
    if min_interval is None:
        min_interval = _FORCE_MIN_INTERVAL_SECONDS
    now = time.time()
    cached = _quota_cache.get(source)
    if not force and cached and (now - cached[0]) < _QUOTA_TTL_SECONDS:
        return cached[1], True

    # Cache stampede guard: on expiry, every concurrent request for this
    # source would otherwise run the (slow: subprocess/network) fetcher and
    # block for tens of seconds. Only the first thread through the lock
    # fetches; the rest wait and then re-read the now-fresh cache.
    lock = _lock_for(source)
    with lock:
        cached = _quota_cache.get(source)
        if not force and cached and (time.time() - cached[0]) < _QUOTA_TTL_SECONDS:
            return cached[1], True

        # Throttle floor. Checked inside the lock so queued concurrent forced
        # requests see the attempt the winner just made.
        since_attempt = time.time() - _last_fetch_attempt.get(source, 0.0)
        if force and since_attempt < min_interval:
            if cached:
                return cached[1], True
            return {'error': 'refresh rate limited',
                    'error_category': 'rate_limited'}, False

        _last_fetch_attempt[source] = time.time()
        try:
            raw = fetcher()
        except Exception:
            raw = None
        if raw is None:
            raw = {'error': 'fetch failed'}
        if _is_live_result(raw):
            _quota_cache[source] = (time.time(), raw)
            return raw, True
        return raw, False


def _error_category(raw) -> str | None:
    """The collector's own safe failure category, if it supplied one."""
    if not isinstance(raw, dict):
        return None
    category = raw.get('error_category')
    if category:
        return str(category)
    if 'error' in raw or 'quota_error' in raw:
        return 'unavailable'
    return None


@contextmanager
def _db(db_path: str):
    conn = _db_connect(db_path)
    try:
        yield conn
    finally:
        conn.close()


def _persist_forced_quota(db_path: str, cfg, source: str, normalized: dict) -> None:
    """Store a manually forced reading so it survives the next page load.

    Persists normalized quota buckets (remaining_pct, refreshes_in_seconds,
    reset_at, _plan). Best-effort: a write failure here must not turn a
    successful live read into an API error, since the caller already has the
    data in hand.
    """
    try:
        from db import record_quota
        # Snap to the poller's cycle grid so a forced read updates the current
        # cycle's row instead of littering quota_snapshots with off-grid ones.
        interval = max(1, cfg.poll_interval)
        cycle_ts = (int(time.time()) // interval) * interval
        with _db(db_path) as conn:
            record_quota(conn, source, cycle_ts, normalized)
    except Exception:
        pass


def _observed_at(source_data) -> int:
    """Newest cycle_ts among a stored source's limit rows, or 0."""
    newest = 0
    if not isinstance(source_data, dict):
        return newest
    for key, group in source_data.items():
        if isinstance(key, str) and key.startswith('_'):
            continue
        if not isinstance(group, dict):
            continue
        for row in group.values():
            if isinstance(row, dict):
                try:
                    newest = max(newest, int(row.get('cycle_ts') or 0))
                except (TypeError, ValueError):
                    continue
    return newest


def _annotate(source_data: dict, live: bool, error_category: str = None) -> dict:
    """Attach the freshness envelope the frontend uses to explain a card.

    Kept under an underscore-prefixed key so it travels with the source it
    describes without being mistaken for a quota group. Renderers and the DB
    writer both skip `_`-prefixed keys.
    """
    if not isinstance(source_data, dict):
        return source_data
    # A live reading was observed now; a stored one carries its cycle.
    observed_at = int(time.time()) if live else _observed_at(source_data)
    age = max(0, int(time.time()) - observed_at) if observed_at else None
    status = {
        'live': bool(live),
        'observed_at': observed_at or None,
        'age_seconds': age,
        'stale': bool(not live and (age is None or age > _STALE_AFTER_SECONDS)),
    }
    if error_category:
        status['error_category'] = error_category
    source_data['_status'] = status
    return source_data


_RANGE_SECONDS = {
    '1h': 3600,
    '6h': 21600,
    '1d': 86400,
    '1w': 604800,
    '1m': 2592000,
    '3m': 7776000,
}


def _resolve_start_ts(conn, range_str: str, source: str = None) -> int | None:
    if range_str == 'all':
        return None
    duration = _RANGE_SECONDS.get(range_str)
    if not duration:
        return None
    cursor = conn.cursor()
    if source:
        cursor.execute("SELECT MAX(cycle_ts) FROM usage_history WHERE source=?", (source,))
    else:
        cursor.execute("SELECT MAX(cycle_ts) FROM usage_history")
    row = cursor.fetchone()
    max_ts = row[0] if row else None
    return (max_ts - duration) if max_ts else None


def _apply_forced_quota(db_path: str, cfg, result: dict, entries: dict,
                        empty_on_missing: bool = False) -> None:
    """Collect forced live quotas for `entries`, persist successes, and update `result`."""
    if not entries:
        return
    if len(entries) == 1:
        src, entry = next(iter(entries.items()))
        collected = {
            src: _get_cached_quota(src, entry.quota_collector, True, cfg.force_min_interval)
        }
    else:
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=len(entries)) as executor:
            futures = {
                src: executor.submit(
                    _get_cached_quota, src, entry.quota_collector, True, cfg.force_min_interval
                )
                for src, entry in entries.items()
            }
            collected = {src: fut.result() for src, fut in futures.items()}

    for src, (raw, live) in collected.items():
        entry = entries[src]
        norm = entry.quota_normalizer(raw) if (entry and entry.quota_normalizer and raw) else None
        # A failed refresh must never replace good persisted data with an empty
        # object; the stored snapshot stands, marked stale, rather than blanking.
        if norm and live:
            _persist_forced_quota(db_path, cfg, src, norm)
            result[src] = _annotate(norm, True)
        elif src in result:
            _annotate(result[src], False, _error_category(raw))
        elif empty_on_missing:
            result[src] = _annotate({}, False, _error_category(raw))


def create_app(cfg=None, poller=None) -> FastAPI:
    """Build the API.

    `cfg` is the single source of truth for configuration. It stays optional
    so the zero-arg form keeps working (app.py, tests), but the database path
    is taken from it and closed over here rather than read from a module-level
    global -- the global was frozen at import time, so a caller pointing at a
    temp database could still hit the real one.

    `poller`, when given, is owned by the app's lifespan: started on startup
    and stopped on shutdown. That is the whole point -- the poller used to be
    stopped from a SIGTERM handler installed in main(), which uvicorn then
    replaced with its own during startup, so the handler never ran and the
    poller was killed mid-cycle instead of being asked to stop.
    """
    if cfg is None:
        from config import load_config
        cfg = load_config()
    db_path = cfg.db_path

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        if poller is not None:
            warm_caches(db_path)
            poller.start()
        try:
            yield
        finally:
            if poller is not None:
                poller.stop()

    app = FastAPI(title="Model Usage Dashboard API", docs_url=None, redoc_url=None,
                  lifespan=lifespan)
    app.add_middleware(GZipMiddleware, minimum_size=1024, compresslevel=5)

    with _db(db_path) as conn:
        init_schema(conn)

    @app.middleware("http")
    async def add_csp_header(request, call_next):
        if request.method not in ("GET", "HEAD", "OPTIONS"):
            return error_response("method_not_allowed", "Method not allowed", 405)
        response = await call_next(request)
        # TODO(security): Local-only bind (127.0.0.1) omits auth/CSRF; style-src
        # permits 'unsafe-inline' for dynamic source theme CSS & progress-bar widths.
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data:; font-src 'self'; connect-src 'self'; "
            "frame-ancestors 'none'; object-src 'none'; base-uri 'self'"
        )
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
        path = request.url.path
        if path.startswith("/static"):
            if path.startswith("/static/js/") or path in ("/static/index.html", "/static/index.css"):
                response.headers["Cache-Control"] = "no-cache"
            else:
                response.headers["Cache-Control"] = "public, max-age=3600, must-revalidate"
        elif path.startswith("/api") or path in ("/metrics", "/ready"):
            response.headers["Cache-Control"] = "no-store"
        return response

    async def not_found(request, exc):
        return error_response("not_found", "The requested resource was not found", 404)

    async def internal_error(request, exc):
        return error_response("internal", "An unexpected error occurred", 500)

    app.add_exception_handler(404, not_found)
    app.add_exception_handler(500, internal_error)

    @app.get("/api/sources")
    def api_sources():
        from source_registry import get_all_sources
        return [
            {
                "name": entry.name,
                "display_name": entry.display_name,
                "color": getattr(entry, 'color', None),
                "has_quota": getattr(entry, 'has_quota', bool(entry.quota_collector)),
            }
            for entry in get_all_sources().values()
        ]

    def _cadence_meta(result: dict) -> dict:
        """Read-only cadence facts for the header's cycle strip.

        Additive and derived: the newest cycle_ts already present in `result`
        plus the configured poll interval. Nothing here changes what is polled
        or stored. Keyed under `_meta` so it can never collide with a source
        name (sources are the only other top-level keys).
        """
        interval = cfg.poll_interval
        cycles = [row.get('cycle_ts') for row in result.values()
                  if isinstance(row, dict) and row.get('cycle_ts')]
        latest = max(cycles) if cycles else None
        return {
            "poll_interval_s": interval,
            "latest_cycle_ts": latest,
            "next_cycle_ts": (latest + interval) if latest else None,
        }

    def _unknown_source(source: str):
        return error_response("source_unknown", f"Unknown source: {source}", 404)

    def _usage_latest(source: str | None, deltas: bool):
        with _db(db_path) as conn:
            result = latest_usage(conn, source=source, include_model_deltas=deltas)
        result['_meta'] = _cadence_meta(result)
        return result

    def _usage_summary(source: str | None, range_str: str):
        duration = None if range_str == 'all' else _RANGE_SECONDS.get(range_str, 86400)
        with _db(db_path) as conn:
            return window_summary(conn, source=source, range_seconds=duration)

    @app.get("/api/usage/latest")
    def api_usage_latest(deltas: bool = Query(False)):
        return _usage_latest(None, deltas)

    @app.get("/api/usage/{source}/latest")
    def api_usage_source_latest(source: str, deltas: bool = Query(False)):
        return _usage_latest(source, deltas) if is_valid_source(source) else _unknown_source(source)

    @app.get("/api/usage/summary")
    def api_usage_summary(range: str = Query('1d')):
        return _usage_summary(None, range)

    @app.get("/api/usage/{source}/summary")
    def api_usage_source_summary(source: str, range: str = Query('1d')):
        return _usage_summary(source, range) if is_valid_source(source) else _unknown_source(source)

    @app.get("/api/usage/{source}/history")
    def api_usage_source_history(
        source: str,
        range: str = Query('all'),
        with_models: bool = Query(False),
        max_points: int = Query(0, ge=0, le=50000),
    ):
        if not is_valid_source(source):
            return _unknown_source(source)
        with _db(db_path) as conn:
            start_ts = _resolve_start_ts(conn, range, source=source)
            return history(
                conn, source=source, with_models=with_models,
                start_ts=start_ts, max_points=max_points,
            )

    @app.get("/api/usage/history")
    def api_history(
        range: str = Query('all'),
        with_models: bool = Query(False),
        by_source: bool = Query(False),
        max_points: int = Query(0, ge=0, le=50000),
    ):
        with _db(db_path) as conn:
            start_ts = _resolve_start_ts(conn, range, source=None)
            if by_source:
                return history_by_source(
                    conn,
                    with_models=with_models,
                    start_ts=start_ts,
                    max_points=max_points,
                    poll_interval=cfg.poll_interval,
                )
            rows = history(conn, source=None, with_models=with_models, start_ts=start_ts)
            if max_points > 0:
                rows = downsample_history(rows, max_points=max_points, floor_ts=start_ts)
            return rows

    def _quota_response(source: str | None, force: bool, empty_on_missing: bool):
        with _db(db_path) as conn:
            result = latest_quota(conn, source=source) or {}
        if force:
            from source_registry import get_all_sources, get_source
            if source is None:
                entries = {
                    src: entry for src, entry in get_all_sources().items()
                    if entry.quota_collector
                }
            else:
                entry = get_source(source)
                entries = {source: entry} if (entry and entry.quota_collector) else {}
            _apply_forced_quota(db_path, cfg, result, entries, empty_on_missing=empty_on_missing)
        for data in result.values():
            if isinstance(data, dict) and '_status' not in data:
                _annotate(data, False)
        return result

    @app.get("/api/quota/latest")
    def api_quota_latest(force: bool = False):
        return _quota_response(None, force, empty_on_missing=False)

    @app.get("/api/quota/{source}/latest")
    def api_quota_source_latest(source: str, force: bool = False):
        if not is_valid_source(source):
            return _unknown_source(source)
        return _quota_response(source, force, empty_on_missing=True)

    @app.get("/health")
    def health():
        return {"status": "ok"}

    @app.get("/ready")
    def ready():
        with _db(db_path) as conn:
            row = conn.execute("SELECT COUNT(*) as cnt FROM collection_status WHERE ok=1").fetchone()
            if row and row[0] > 0:
                return {"status": "ready"}
            return JSONResponse(status_code=503, content={"status": "not_ready"})

    @app.get("/metrics")
    def get_metrics():
        from integrity import check_integrity
        with _db(db_path) as conn:
            result = metrics(conn)
            since_cycle = int(time.time()) - 2 * 86400
            result['integrity'] = check_integrity(conn, cfg.poll_interval, since_cycle=since_cycle)
            return result

    frontend_dir = os.path.join(os.path.dirname(__file__), '..', 'frontend')
    app.mount("/static", StaticFiles(directory=frontend_dir), name="static")

    @app.api_route("/favicon.ico", methods=["GET", "HEAD"], include_in_schema=False)
    def favicon():
        return FileResponse(
            os.path.join(frontend_dir, 'favicon.ico'),
            media_type='image/x-icon',
            headers={'Cache-Control': 'public, max-age=86400'},
        )

    @app.get("/")
    def read_root():
        return RedirectResponse(url='/static/index.html')

    return app
