import sys
import os

sys.path.insert(0, os.path.dirname(__file__))

from concurrent.futures import ThreadPoolExecutor
import fcntl
import logging
import threading
import time
from config import Config
from db import (
    connect, init_schema, record_observation, record_quota,
    record_status, prune, warm_caches, get_source_state, set_source_state,
)
from source_registry import get_all_sources, get_source

logger = logging.getLogger(__name__)

# Quota failure categories that mean "this source isn't there right now",
# rather than "something is broken". Antigravity and the Codex CLI are
# user-facing tools, not services, so their local endpoints are legitimately
# absent much of the time. These are logged at info level however often they
# recur; the collection_status row records the failure regardless.
_EXPECTED_UNAVAILABLE = frozenset({
    'not_running',
    'rpc_port_unavailable',
    'binary_not_found',
})


class Poller:
    """The only writer of usage data. Each cycle it hands every parser's
    reading to db.record_observation, which stores it verbatim unless the
    reading looks like tool-state loss (a counter dropping below half its
    previous value), in which case the previous baseline is carried forward
    so the stored series stays cumulative across the reset — see the db.py
    module docstring. All delta/total logic still happens at read time.

    start() takes an exclusive flock on a lockfile next to the DB so that a
    second Poller against the same db_path (e.g. a second app instance, or
    uvicorn workers>1) never runs alongside this one and double-writes."""

    def __init__(self, cfg: Config):
        self.cfg = cfg
        self._stop = threading.Event()
        self._thread = None
        self._lock_fd = None
        # Consecutive quota-poll failure counts per source.
        # Used to downgrade the log level for transient boot-time errors
        # (e.g. AGY language server not yet started) vs. persistent failures.
        self._quota_fail_counts: dict[str, int] = {}

    def _acquire_lock(self) -> bool:
        """Exclusive, non-blocking guard: at most one poller may write a
        given DB at a time. Fails open (returns True with no lock held) for
        ':memory:' DBs and any environment where the lockfile can't even be
        created — an unguarded poller is safer than refusing to start the
        whole app over a lockfile problem in, e.g., a read-only tmp test dir."""
        db_path = self.cfg.db_path
        if db_path == ':memory:':
            return True
        lock_path = db_path + '.poller.lock'
        try:
            os.makedirs(os.path.dirname(os.path.abspath(lock_path)), exist_ok=True)
            fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self._lock_fd = fd
            return True
        except (BlockingIOError, OSError) as e:
            if isinstance(e, BlockingIOError):
                logger.warning(
                    "another poller already holds the lock for db_path=%s; not "
                    "starting the polling thread here (this process will still serve "
                    "the API off the existing DB)", self.cfg.db_path
                )
                self._lock_fd = None
                return False
            else:
                logger.warning(
                    "could not create poller lockfile %s (%s); starting without the "
                    "single-poller guard", lock_path, e
                )
                self._lock_fd = None
                return True

    def start(self) -> None:
        if self._thread is not None:
            return
        if not self._acquire_lock():
            return

        conn = connect(self.cfg.db_path)
        init_schema(conn)
        conn.close()
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None
        if self._lock_fd is not None:
            try:
                fcntl.flock(self._lock_fd, fcntl.LOCK_UN)
                os.close(self._lock_fd)
            except OSError:
                pass
            self._lock_fd = None

    def run_once(self, conn):
        now = time.time()
        cycle_ts = (int(now) // self.cfg.poll_interval) * self.cfg.poll_interval
        try:
            ver = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
        except Exception:
            ver = None
        if not ver or ver[0] != '6':
            init_schema(conn)

        sources = get_all_sources()

        # Phase 1: usage parsers run concurrently (populating per-cycle caches
        # used by Phase 2 quota collectors), then SQLite writes land serially.
        usage_items = [(name, entry) for name, entry in sources.items() if entry.parser]
        if usage_items:
            states = {name: get_source_state(conn, name) for name, _ in usage_items}
            if len(usage_items) == 1:
                name, entry = usage_items[0]
                usage_results = {name: self._collect_one_usage(cycle_ts, name, entry, states[name])}
            else:
                with ThreadPoolExecutor(max_workers=len(usage_items)) as pool:
                    futures = {
                        name: pool.submit(self._collect_one_usage, cycle_ts, name, entry, states[name])
                        for name, entry in usage_items
                    }
                    usage_results = {name: fut.result() for name, fut in futures.items()}
            for name, _ in usage_items:
                self._persist_usage_result(conn, cycle_ts, name, *usage_results[name])

        # Phase 2: quota collectors run concurrently after usage caches warm.
        quota_items = [(name, entry.quota_collector) for name, entry in sources.items() if entry.quota_collector]
        if quota_items:
            if len(quota_items) == 1:
                name, collector = quota_items[0]
                quota_results = {name: self._collect_one_quota(cycle_ts, name, collector)}
            else:
                with ThreadPoolExecutor(max_workers=len(quota_items)) as pool:
                    futures = {
                        name: pool.submit(self._collect_one_quota, cycle_ts, name, collector)
                        for name, collector in quota_items
                    }
                    quota_results = {name: fut.result() for name, fut in futures.items()}
            for name, _ in quota_items:
                self._persist_quota_result(conn, cycle_ts, name, *quota_results[name])

        # Keep the 'Unattributed' series continuous for any source that already
        # carries one. Totals are derived as deltas, so a row that appears on
        # some cycles and not others produces a phantom spike where it appears
        # and a clamped drop where it vanishes.
        try:
            from integrity import backfill_unattributed, sources_with_attribution_series
            existing = sources_with_attribution_series(conn)
            if existing:
                backfill_unattributed(conn, sources=existing, cycle_ts=cycle_ts)
        except Exception:
            logger.exception("attribution upkeep failed", extra={'cycle_ts': cycle_ts})

        prune(conn, self.cfg.retention_days)

    def _loop(self):
        while not self._stop.is_set():
            conn = connect(self.cfg.db_path)
            try:
                self.run_once(conn)
            except Exception:
                logger.exception("poll cycle failed")
            finally:
                conn.close()
            if not self._stop.is_set():
                warm_caches(self.cfg.db_path)
            interval = max(1, self.cfg.poll_interval)
            now = time.time()
            next_boundary = ((int(now) // interval) + 1) * interval
            self._stop.wait(max(1.0, next_boundary - now))

    def _collect_one_usage(self, cycle_ts, source, entry, state):
        start = time.time()
        try:
            parser = entry.parser()
            if hasattr(parser, 'state'):
                parser.state = state
            return True, parser.parse(), (time.time() - start) * 1000
        except Exception as e:
            dur = (time.time() - start) * 1000
            logger.exception("usage poll failed", extra={
                'source': source, 'kind': 'usage', 'cycle_ts': cycle_ts, 'duration_ms': dur,
            })
            return False, type(e).__name__, dur

    def _persist_usage_result(self, conn, cycle_ts, source, ok_call, payload, duration_ms):
        if not ok_call:
            record_status(conn, source, 'usage', cycle_ts, False, payload, duration_ms)
            return
        res_state = getattr(payload, 'state', None)
        if isinstance(res_state, dict):
            set_source_state(conn, source, res_state)
        if payload and (payload.sessions or payload.messages):
            record_observation(conn, source, cycle_ts, payload, duration_ms=duration_ms)
        else:
            record_status(conn, source, 'usage', cycle_ts, False, 'empty result', duration_ms)

    def _poll_usage(self, conn, cycle_ts, source, entry):
        state = get_source_state(conn, source)
        self._persist_usage_result(conn, cycle_ts, source, *self._collect_one_usage(cycle_ts, source, entry, state))

    def _collect_one_quota(self, cycle_ts, source, collector):
        start = time.time()
        try:
            return True, collector(), (time.time() - start) * 1000
        except Exception as e:
            dur = (time.time() - start) * 1000
            logger.exception("quota poll failed", extra={
                'source': source, 'kind': 'quota', 'cycle_ts': cycle_ts, 'duration_ms': dur,
            })
            return False, type(e).__name__, dur

    def _persist_quota_result(self, conn, cycle_ts, source, ok_call, payload, duration_ms):
        if not ok_call:
            record_status(conn, source, 'quota', cycle_ts, False, payload, duration_ms)
            return
        quota = payload
        partial_error = quota.get('quota_error') if isinstance(quota, dict) else None
        category = quota.get('error_category') if isinstance(quota, dict) else None
        if quota and 'error' not in quota:
            entry = get_source(source)
            normalized = entry.quota_normalizer(quota) if (entry and entry.quota_normalizer) else quota
            if partial_error:
                self._quota_fail_counts[source] = self._quota_fail_counts.get(source, 0) + 1
                if category in _EXPECTED_UNAVAILABLE:
                    logger.info("quota unavailable: %s", partial_error,
                                extra={'source': source, 'kind': 'quota',
                                       'cycle_ts': cycle_ts, 'error_category': category})
                else:
                    logger.warning("quota poll degraded: %s", partial_error,
                                   extra={'source': source, 'kind': 'quota',
                                          'cycle_ts': cycle_ts, 'error_category': category})
                record_quota(conn, source, cycle_ts, normalized, ok=False,
                             error=category or 'fetch failed', duration_ms=duration_ms)
            else:
                self._quota_fail_counts[source] = 0
                record_quota(conn, source, cycle_ts, normalized, ok=True,
                             error=None, duration_ms=duration_ms)
            return

        raw_error = quota.get('error', 'empty result') if quota else 'empty result'
        fail_count = self._quota_fail_counts.get(source, 0) + 1
        self._quota_fail_counts[source] = fail_count
        _TRANSIENT_THRESHOLD = 2
        if fail_count <= _TRANSIENT_THRESHOLD:
            logger.info(
                "quota poll for source=%s not yet available (attempt %d/%d): %s",
                source, fail_count, _TRANSIENT_THRESHOLD, raw_error,
            )
        else:
            logger.warning("quota poll failed: %s", raw_error,
                           extra={'source': source, 'kind': 'quota', 'cycle_ts': cycle_ts})
        status_error = category or ('empty result' if raw_error == 'empty result' else 'fetch failed')
        record_status(conn, source, 'quota', cycle_ts, False, status_error, duration_ms)

    def _poll_quota_source(self, conn, cycle_ts, source, collector):
        self._persist_quota_result(conn, cycle_ts, source, *self._collect_one_quota(cycle_ts, source, collector))

    def _collect_agy_quota(self):
        from quota_parser import fetch_agy_quota
        return fetch_agy_quota(network_timeout=self.cfg.network_timeout)

    def _collect_opencode_cost(self):
        from opencode_quota import fetch_opencode_cost
        return fetch_opencode_cost(subprocess_timeout=self.cfg.subprocess_timeout,
                                   opencode_bin=self.cfg.opencode_bin)

    def _collect_codex_quota(self):
        from codex_quota import fetch_codex_quota
        return fetch_codex_quota(codex_bin=self.cfg.codex_bin,
                                 timeout=self.cfg.network_timeout)

    def _collect_claude_quota(self):
        from claude_quota import fetch_claude_quota
        return fetch_claude_quota(network_timeout=self.cfg.network_timeout)
