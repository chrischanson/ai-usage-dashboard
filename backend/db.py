"""SQLite layer for the AI Usage Dashboard.

Data model (schema v3): the database stores *raw observations only*.

- usage_history / model_usage hold, per (source, cycle_ts), the lifetime
  counters exactly as each parser reported them. Parsers read local tool
  state (Codex's threads table, AGY's conversation DBs, opencode's stats
  command, Claude's transcripts), which is a machine-wide lifetime record —
  not scoped to when this dashboard started watching.
- Everything displayed is derived at read time: the per-cycle delta is
  max(0, raw - previous raw) and the cumulative total is the running sum of
  those deltas. The first observation of a source contributes zero, so a
  tool's pre-existing history never shows up as a giant new event.

Storing raw readings instead of accumulated totals means a bad row corrupts
only its own delta (not every row after it), and history can always be
re-derived or audited against the tools themselves.

One amendment to "exactly as reported": the counters these parsers read are
files on disk, and wiping/archiving those files (e.g. codex sessions moved
to ~/.codex/archived_sessions) collapses the tool's own numbers even though
no usage un-happened. The write path treats a hard drop (a counter falling
below half its previous reading) as such a state loss and carries the old
baseline forward via a per-source offset persisted in meta, so the stored
series stays cumulative across tool resets. Gentle declines (agy's
conversation dir shrinking a few percent as old files age out) are below
the threshold and still stored verbatim — the read-time clamp handles them.
"""
from array import array
from bisect import bisect_left
import json
import math
import os
import os.path
import shutil
import sqlite3
import threading
from datetime import datetime, timezone, timedelta

def default_db_path() -> str:
    """Database path for callers that have no Config to hand.

    Deliberately a function, not a module constant. The constant was read at
    import time, so anything that set USAGE_DB_PATH afterwards -- a test, a
    fixture -- kept silently talking to the real database. Config is the
    source of truth; this is the fallback for the few callers outside it.
    """
    return os.getenv('USAGE_DB_PATH') or os.path.join(os.path.dirname(__file__), "usage.db")

_USAGE_FIELDS = ('sessions', 'messages', 'input_tokens', 'output_tokens', 'cache_read', 'cache_write')
_MODEL_FIELDS = ('messages', 'input_tokens', 'output_tokens', 'cache_read', 'cache_write')


def connect(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=5000")
    conn.row_factory = sqlite3.Row
    return conn


def init_schema(conn: sqlite3.Connection) -> None:
    cursor = conn.cursor()

    cursor.execute('''
        CREATE TABLE IF NOT EXISTS meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )
    ''')

    cursor.execute('''
        CREATE TABLE IF NOT EXISTS usage_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            source TEXT NOT NULL DEFAULT 'opencode',
            cycle_ts INTEGER DEFAULT 0,
            timestamp TEXT,
            sessions INTEGER,
            messages INTEGER,
            input_tokens INTEGER,
            output_tokens INTEGER,
            cache_read INTEGER,
            cache_write INTEGER,
            UNIQUE(source, cycle_ts)
        )
    ''')

    cursor.execute('''
        CREATE TABLE IF NOT EXISTS model_usage (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            source TEXT NOT NULL DEFAULT 'opencode',
            cycle_ts INTEGER DEFAULT 0,
            timestamp TEXT,
            model_name TEXT NOT NULL,
            messages INTEGER,
            input_tokens INTEGER,
            output_tokens INTEGER,
            cache_read INTEGER,
            cache_write INTEGER,
            cost REAL,
            UNIQUE(source, cycle_ts, model_name)
        )
    ''')

    cursor.execute('''
        CREATE TABLE IF NOT EXISTS quota_snapshots (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            source TEXT NOT NULL DEFAULT 'agy',
            cycle_ts INTEGER DEFAULT 0,
            timestamp TEXT,
            model_group TEXT NOT NULL,
            limit_type TEXT NOT NULL,
            used REAL,
            total REAL,
            remaining_pct REAL,
            refreshes_in_seconds INTEGER,
            -- v6. `refreshes_in_seconds` is a duration captured at write time,
            -- so it is already wrong by the time it is read back; `reset_at`
            -- is the absolute truth the UI counts down from. window_minutes
            -- and limit_label describe which bucket the row belongs to, which
            -- a source reporting several windows needs to stay distinguishable.
            reset_at INTEGER,
            window_minutes INTEGER,
            limit_label TEXT,
            UNIQUE(source, cycle_ts, model_group, limit_type)
        )
    ''')

    # The plan/tier a source reports alongside its quota (e.g. "Claude Pro").
    # It is a per-cycle observation like any other, but it is a scalar, so it
    # cannot live in quota_snapshots' model_group/limit_type grid.
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS quota_plans (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            source TEXT NOT NULL,
            cycle_ts INTEGER DEFAULT 0,
            timestamp TEXT,
            plan TEXT,
            UNIQUE(source, cycle_ts)
        )
    ''')

    cursor.execute('''
        CREATE TABLE IF NOT EXISTS collection_status (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            source TEXT NOT NULL,
            kind TEXT NOT NULL DEFAULT 'usage',
            cycle_ts INTEGER DEFAULT 0,
            timestamp TEXT,
            ok INTEGER NOT NULL,
            error TEXT,
            duration_ms REAL,
            UNIQUE(source, kind, cycle_ts)
        )
    ''')

    cursor.execute('CREATE INDEX IF NOT EXISTS idx_usage_history_cycle_ts ON usage_history(cycle_ts)')
    cursor.execute('CREATE INDEX IF NOT EXISTS idx_model_usage_cycle_ts ON model_usage(cycle_ts)')
    cursor.execute('CREATE INDEX IF NOT EXISTS idx_quota_snapshots_cycle_ts ON quota_snapshots(cycle_ts)')

    cursor.execute('CREATE INDEX IF NOT EXISTS idx_usage_history_source_ts ON usage_history(source, cycle_ts)')
    cursor.execute('CREATE INDEX IF NOT EXISTS idx_model_usage_source_ts ON model_usage(source, cycle_ts)')
    cursor.execute('CREATE INDEX IF NOT EXISTS idx_quota_snapshots_source_ts ON quota_snapshots(source, cycle_ts)')
    cursor.execute('CREATE INDEX IF NOT EXISTS idx_quota_ts ON quota_snapshots(cycle_ts)')
    cursor.execute('CREATE INDEX IF NOT EXISTS idx_model_usage_source_model_ts ON model_usage(source, model_name, cycle_ts)')
    cursor.execute('CREATE INDEX IF NOT EXISTS idx_quota_plans_source_ts ON quota_plans(source, cycle_ts)')

    cursor.execute(
        "INSERT OR IGNORE INTO meta (key, value) VALUES (?, ?)",
        ('schema_version', '6')
    )

    conn.commit()
    _migrate_schema(conn)


def _migrate_schema(conn: sqlite3.Connection) -> None:
    """Apply incremental schema migrations for existing databases."""
    cursor = conn.cursor()
    cursor.execute("SELECT value FROM meta WHERE key='schema_version'")
    row = cursor.fetchone()
    version = int(row['value']) if row else 0

    if version < 2:
        # Add 'kind' column and fix UNIQUE constraint.
        # SQLite cannot ALTER TABLE to drop constraints, so we recreate the table.
        cursor.execute("PRAGMA table_info(collection_status)")
        columns = {r[1] for r in cursor.fetchall()}
        if 'kind' not in columns:
            cursor.execute("PRAGMA foreign_keys=OFF")
            cursor.execute('''
                CREATE TABLE collection_status_new (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    source TEXT NOT NULL,
                    kind TEXT NOT NULL DEFAULT 'usage',
                    cycle_ts INTEGER DEFAULT 0,
                    timestamp TEXT,
                    ok INTEGER NOT NULL,
                    error TEXT,
                    duration_ms REAL,
                    UNIQUE(source, kind, cycle_ts)
                )
            ''')
            cursor.execute('''
                INSERT INTO collection_status_new (id, source, kind, cycle_ts, timestamp, ok, error, duration_ms)
                SELECT id, source, 'usage', cycle_ts, timestamp, ok, error, duration_ms FROM collection_status
            ''')
            cursor.execute("DROP TABLE collection_status")
            cursor.execute("ALTER TABLE collection_status_new RENAME TO collection_status")
            cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('schema_version', '2')")
        conn.commit()
        version = 2

    # v3 is detected by introspection, not by trusting the version number:
    # any connection may have stamped meta before the migration ran (e.g. a
    # fresh init_schema on an old file), so the presence of the v2 artifacts
    # themselves is what triggers — and re-running on a migrated DB is a no-op.
    cursor.execute("PRAGMA table_info(usage_history)")
    dead_columns = 'total_cost' in {r[1] for r in cursor.fetchall()}
    if (version < 3 or dead_columns
            or _table_exists(cursor, 'source_baselines')
            or _table_exists(cursor, 'model_baselines')):
        _migrate_to_v3(conn)
        version = 3

    if version < 4:
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_usage_history_source_ts ON usage_history(source, cycle_ts)')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_model_usage_source_ts ON model_usage(source, cycle_ts)')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_quota_snapshots_source_ts ON quota_snapshots(source, cycle_ts)')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_quota_ts ON quota_snapshots(cycle_ts)')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_model_usage_source_model_ts ON model_usage(source, model_name, cycle_ts)')
        cursor.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('schema_version', '4')")
        conn.commit()
        version = 4

    # v5 adds quota_plans. Purely additive, so it is safe to run against any
    # v4 database: the plan simply starts being recorded from the next poll.
    if version < 5 or not _table_exists(cursor, 'quota_plans'):
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS quota_plans (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source TEXT NOT NULL,
                cycle_ts INTEGER DEFAULT 0,
                timestamp TEXT,
                plan TEXT,
                UNIQUE(source, cycle_ts)
            )
        ''')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_quota_plans_source_ts ON quota_plans(source, cycle_ts)')
        cursor.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('schema_version', '5')")
        conn.commit()
        version = 5

    # v6 widens quota_snapshots with the absolute reset time and the window a
    # row describes. Purely additive: existing rows keep NULLs and stay
    # readable, and the columns fill in from the next poll onwards. Guarded by
    # introspection because init_schema already creates them on a fresh file.
    if version < 6:
        cursor.execute("PRAGMA table_info(quota_snapshots)")
        existing = {r[1] for r in cursor.fetchall()}
        for column, decl in (('reset_at', 'INTEGER'),
                             ('window_minutes', 'INTEGER'),
                             ('limit_label', 'TEXT')):
            if column not in existing:
                cursor.execute(f'ALTER TABLE quota_snapshots ADD COLUMN {column} {decl}')
        cursor.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('schema_version', '6')")
        conn.commit()
        version = 6


def _table_exists(cursor, name: str) -> bool:
    cursor.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,))
    return cursor.fetchone() is not None


def _migrate_to_v3(conn: sqlite3.Connection) -> None:
    """v2 stored *accumulated* totals in usage_history/model_usage, tracking
    each parser's last raw reading in source_baselines/model_baselines. v3
    stores the raw readings themselves and derives totals at read time.

    Conversion: shift each source's stored series by a constant so its last
    row equals the last raw reading recorded in the baselines. A uniform
    per-source shift preserves every delta (and therefore every derived
    total), while landing the series in raw space so the next poll's raw
    reading continues it seamlessly. Rows written before delta tracking
    existed were raw readings already (no baseline row -> shift of zero).
    """
    cursor = conn.cursor()

    # Back up the database file before a destructive migration.
    cursor.execute("PRAGMA database_list")
    db_file = cursor.fetchone()[2]
    if db_file and os.path.exists(db_file):
        backup = db_file + '.pre-v3.bak'
        if not os.path.exists(backup):
            shutil.copy2(db_file, backup)

    if _table_exists(cursor, 'source_baselines'):
        cursor.execute("SELECT * FROM source_baselines")
        for baseline in cursor.fetchall():
            src = baseline['source']
            cursor.execute(
                "SELECT * FROM usage_history WHERE source=? ORDER BY cycle_ts DESC LIMIT 1", (src,))
            last = cursor.fetchone()
            if not last:
                continue
            sets = ', '.join(f"{f} = {f} + ?" for f in _USAGE_FIELDS)
            offsets = [(baseline[f] or 0) - (last[f] or 0) for f in _USAGE_FIELDS]
            cursor.execute(f"UPDATE usage_history SET {sets} WHERE source=?", offsets + [src])
        cursor.execute("DROP TABLE source_baselines")

    if _table_exists(cursor, 'model_baselines'):
        cursor.execute("SELECT * FROM model_baselines")
        for baseline in cursor.fetchall():
            src, model = baseline['source'], baseline['model_name']
            cursor.execute(
                "SELECT * FROM model_usage WHERE source=? AND model_name=? ORDER BY cycle_ts DESC LIMIT 1",
                (src, model))
            last = cursor.fetchone()
            if not last:
                continue
            sets = ', '.join(f"{f} = {f} + ?" for f in _MODEL_FIELDS)
            offsets = [(baseline[f] or 0) - (last[f] or 0) for f in _MODEL_FIELDS]
            cursor.execute(
                f"UPDATE model_usage SET {sets} WHERE source=? AND model_name=?",
                offsets + [src, model])
        cursor.execute("DROP TABLE model_baselines")

    # Rebuild usage_history without the long-dead derived columns
    # (days, total_cost, avg_cost_per_day, avg_tokens_per_session, median_tokens_per_session).
    cursor.execute("PRAGMA table_info(usage_history)")
    columns = {r[1] for r in cursor.fetchall()}
    if 'total_cost' in columns:
        cursor.execute("PRAGMA foreign_keys=OFF")
        cursor.execute('''
            CREATE TABLE usage_history_new (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source TEXT NOT NULL DEFAULT 'opencode',
                cycle_ts INTEGER DEFAULT 0,
                timestamp TEXT,
                sessions INTEGER,
                messages INTEGER,
                input_tokens INTEGER,
                output_tokens INTEGER,
                cache_read INTEGER,
                cache_write INTEGER,
                UNIQUE(source, cycle_ts)
            )
        ''')
        cursor.execute('''
            INSERT INTO usage_history_new (id, source, cycle_ts, timestamp, sessions, messages,
                                           input_tokens, output_tokens, cache_read, cache_write)
            SELECT id, source, cycle_ts, timestamp, sessions, messages,
                   input_tokens, output_tokens, cache_read, cache_write
            FROM usage_history
        ''')
        cursor.execute("DROP TABLE usage_history")
        cursor.execute("ALTER TABLE usage_history_new RENAME TO usage_history")
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_usage_history_cycle_ts ON usage_history(cycle_ts)')
        cursor.execute("PRAGMA foreign_keys=ON")

    # Backfill the status-pairing invariant for legacy rows written before
    # the write layer enforced it.
    cursor.execute('''
        INSERT OR IGNORE INTO collection_status (source, kind, cycle_ts, timestamp, ok, error, duration_ms)
        SELECT source, 'usage', cycle_ts, timestamp, 1, NULL, 0.0 FROM usage_history
    ''')

    # Cycles up to this point predate raw-observation storage; integrity
    # checks that assume clean raw data (monotonicity, model sums) skip them.
    cursor.execute("SELECT MAX(cycle_ts) FROM usage_history")
    newest = cursor.fetchone()[0] or 0
    cursor.execute(
        "INSERT OR IGNORE INTO meta (key, value) VALUES ('v3_migrated_after_cycle', ?)",
        (str(newest),))

    cursor.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('schema_version', '3')")
    conn.commit()
    _clean_legacy_telemetry_models(conn)


def _clean_legacy_telemetry_models(conn: sqlite3.Connection) -> None:
    """One-time repair: purge stale telemetry keys (e.g. 'used_claude') from agy_conv_states
    and model_usage, re-scanning conversation DBs for their true model names and consolidating
    legacy model names into clean display names across historical records."""
    from parsers.agy import AgyParser
    cursor = conn.cursor()
    try:
        cursor.execute(
            "DELETE FROM model_usage WHERE source='agy' AND ("
            "model_name LIKE 'used_%' OR model_name LIKE 'use_%' "
            "OR model_name LIKE 'enable-%' OR model_name LIKE 'disable-%' OR model_name = 'unknown')"
        )

        # Consolidate legacy AGY model names in historical model_usage rows
        cursor.execute("""
            CREATE TEMP TABLE IF NOT EXISTS tmp_model_usage AS
            SELECT cycle_ts, timestamp, source,
                CASE
                    WHEN source='agy' AND model_name IN (
                        'gemini-3-flash-a', 'gemini-3-flash-b', 'gemini-3.6-flash',
                        'gemini-3.6-flash-tiered', 'Gemini 3.6 Flash (High)'
                    ) THEN 'Gemini 3.6 Flash (High)'
                    WHEN source='agy' AND model_name IN (
                        'gemini-default', 'gemini-3.5-flash', 'Gemini 3.5 Flash (Low)'
                    ) THEN 'Gemini 3.5 Flash (Low)'
                    WHEN source='agy' AND model_name IN ('used_claude', 'used_non_gemini_model')
                        THEN 'Gemini 3.6 Flash (High)'
                    ELSE model_name
                END AS target_model_name,
                messages, input_tokens, output_tokens, cache_read, cache_write, cost
            FROM model_usage
        """)
        cursor.execute("DELETE FROM model_usage")
        cursor.execute("""
            INSERT INTO model_usage (
                cycle_ts, timestamp, source, model_name, messages,
                input_tokens, output_tokens, cache_read, cache_write, cost
            )
            SELECT cycle_ts, MAX(timestamp), source, target_model_name,
                   SUM(messages), SUM(input_tokens), SUM(output_tokens),
                   SUM(cache_read), SUM(cache_write), SUM(cost)
            FROM tmp_model_usage
            GROUP BY source, cycle_ts, target_model_name
        """)
        cursor.execute("DROP TABLE IF EXISTS tmp_model_usage")

        row = cursor.execute("SELECT value FROM meta WHERE key='agy_conv_states'").fetchone()
        if row:
            state = json.loads(row['value'] if isinstance(row, sqlite3.Row) else row[0])
            files = state.get('files', {})
            for fpath, fval in list(files.items()):
                m = fval.get('model', '')
                if m.startswith(('used_', 'use_', 'enable-', 'disable-')) or 'used_claude' in m or 'used_non_gemini' in m or m == 'unknown':
                    real_model = 'Gemini 3.5 Flash (Low)'
                    if os.path.exists(fpath):
                        try:
                            c = sqlite3.connect(f'file:{fpath}?mode=ro', uri=True)
                            try:
                                rws = c.execute('SELECT data FROM gen_metadata ORDER BY idx').fetchall()
                            finally:
                                c.close()
                            for (d,) in rws:
                                if not d:
                                    continue
                                extracted = AgyParser._extract_model_name(AgyParser._scan_fields(d))
                                if extracted and not extracted.startswith(('used_', 'use_', 'enable-', 'disable-')):
                                    real_model = extracted
                                    break
                        except Exception:
                            pass
                    fval['model'] = real_model

            new_cum_models = {}
            for fval in files.values():
                m_entry = new_cum_models.setdefault(
                    fval.get('model', 'Gemini 3.5 Flash (Low)'),
                    {'messages': 0, 'input_tokens': 0, 'output_tokens': 0, 'cache_read': 0},
                )
                m_entry['input_tokens'] += fval.get('input_tokens', 0)
                m_entry['output_tokens'] += fval.get('output_tokens', 0)
                m_entry['cache_read'] += fval.get('cache_read', 0)
                m_entry['messages'] += fval.get('messages', 1)

            state['cumulative']['models'] = new_cum_models
            cursor.execute("UPDATE meta SET value = ? WHERE key='agy_conv_states'", (json.dumps(state),))
        conn.commit()
        clear_caches()
    except Exception:
        pass


def rebase_reset_history(conn: sqlite3.Connection, source: str) -> dict:
    """One-time repair: replay one source's stored history through the same
    reset-rebase rule _do_insert_usage now applies at write time, rewriting
    rows in place and leaving the accumulated offsets in meta so the next
    live write continues the rebased series seamlessly.

    Only rows after the v3 migration floor are touched (earlier rows are
    migrated display data, not raw readings). Run with the poller stopped —
    a raw write landing mid-replay would be skipped by it.

    Ghost promotion is deferred by one cycle: a poller restart can leave a
    reset cycle holding the union of pre- and post-reset model rows (same
    bucket written twice via INSERT OR REPLACE), so "missing at the reset
    cycle itself" is unreliable; a model is frozen when it is still absent
    at the first cycle after the reset."""
    cursor = conn.cursor()
    cursor.execute("SELECT value FROM meta WHERE key='v3_migrated_after_cycle'")
    row = cursor.fetchone()
    floor = int(row[0]) if row else 0

    offsets = _load_reset_offsets(conn, source)
    src_off, model_off = offsets['source'], offsets['models']

    cursor.execute(
        'SELECT * FROM usage_history WHERE source=? AND cycle_ts>=? ORDER BY cycle_ts ASC',
        (source, floor))
    rows = cursor.fetchall()
    cursor.execute(
        'SELECT * FROM model_usage WHERE source=? AND cycle_ts>=? ORDER BY cycle_ts ASC',
        (source, floor))
    models_by_cycle: dict = {}
    for r in cursor.fetchall():
        models_by_cycle.setdefault(r['cycle_ts'], {})[r['model_name']] = r

    summary = {'source_resets': 0, 'rows_rebased': 0, 'model_rows_rebased': 0,
               'ghost_rows_added': 0, 'ghost_models': []}
    # Unlike _do_insert_usage (which re-reads the previous row from the DB on
    # every call, so it always sees a value some earlier call already baked
    # an offset into), this walks one static snapshot fetched up front: none
    # of these historical rows have ever had an offset applied. So resets are
    # detected by comparing literal stored readings to each other (exactly
    # like integrity.py's monotonicity check does), and the running offset
    # is only ever added when writing a row back — never subtracted back out
    # of a reading to "recover" a raw value that was never adjusted to begin
    # with.
    prev_stored = None
    last_model_stored: dict = {}
    pending_ghosts: dict = {}
    for idx, r in enumerate(rows):
        cycle = r['cycle_ts']
        stored = {f: (r[f] or 0) for f in _USAGE_FIELDS}
        cur_models = models_by_cycle.get(cycle, {})

        for name, ghost in list(pending_ghosts.items()):
            if name not in cur_models:
                model_off[name] = ghost
                summary['ghost_models'].append(name)
            del pending_ghosts[name]

        source_reset = False
        if prev_stored is not None:
            for f in _USAGE_FIELDS:
                if _is_reset(stored[f], prev_stored[f]):
                    src_off[f] = src_off.get(f, 0) + prev_stored[f]
                    source_reset = True
        if source_reset:
            summary['source_resets'] += 1
            prev_cycle_models = models_by_cycle.get(
                rows[idx - 1]['cycle_ts'], {}) if idx else {}
            for name, prev_row in prev_cycle_models.items():
                # Freeze at the last *stored* value (offset already baked
                # in), not the raw reading — a model that already carried
                # its own offset from an earlier reset must keep it.
                pending_ghosts[name] = {f: (prev_row[f] or 0) for f in _MODEL_REBASE_FIELDS}
        if any(src_off.get(f, 0) for f in _USAGE_FIELDS):
            sets = ', '.join(f'{f}=?' for f in _USAGE_FIELDS)
            conn.execute(
                f'UPDATE usage_history SET {sets} WHERE id=?',
                tuple(stored[f] + src_off.get(f, 0) for f in _USAGE_FIELDS) + (r['id'],))
            summary['rows_rebased'] += 1

        for name, mr in cur_models.items():
            off = model_off.get(name, {})
            m_stored = {f: (mr[f] or 0) for f in _MODEL_REBASE_FIELDS}
            prev_m = last_model_stored.get(name)
            if prev_m is not None:
                for f in _MODEL_REBASE_FIELDS:
                    if source_reset and _is_reset(m_stored[f], prev_m[f]):
                        off[f] = off.get(f, 0) + prev_m[f]
                        model_off[name] = off
            if any(off.get(f, 0) for f in _MODEL_REBASE_FIELDS):
                sets = ', '.join(f'{f}=?' for f in _MODEL_REBASE_FIELDS)
                conn.execute(
                    f'UPDATE model_usage SET {sets} WHERE id=?',
                    tuple(m_stored[f] + off.get(f, 0) for f in _MODEL_REBASE_FIELDS) + (mr['id'],))
                summary['model_rows_rebased'] += 1
            last_model_stored[name] = m_stored

        # Once deferred ghosts have settled, keep source offsets in lockstep
        # with per-model offsets whenever raw model sums match the source row,
        # mirroring _do_insert_usage so partial resets never drift apart.
        if not pending_ghosts and (cur_models or model_off):
            if _reconcile_source_offsets(stored, cur_models, model_off, src_off):
                sets = ', '.join(f'{f}=?' for f in _USAGE_FIELDS)
                conn.execute(
                    f'UPDATE usage_history SET {sets} WHERE id=?',
                    tuple(stored[f] + src_off.get(f, 0) for f in _USAGE_FIELDS) + (r['id'],))

        for name, off in model_off.items():
            if name in cur_models:
                continue
            conn.execute('''
                INSERT OR IGNORE INTO model_usage (
                    timestamp, source, cycle_ts, model_name, messages,
                    input_tokens, output_tokens, cache_read, cache_write, cost
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ''', (r['timestamp'], source, cycle, name) + tuple(
                off.get(f, 0) for f in _MODEL_REBASE_FIELDS))
            summary['ghost_rows_added'] += 1
            # A ghost cycle contributes zero raw usage for this model (same
            # as a live ghost row _do_insert_usage would read back), so a
            # model that later reappears is compared against 0, not its
            # stale pre-ghost reading — otherwise a genuine resumed count
            # would misfire as another reset.
            last_model_stored[name] = {f: 0 for f in _MODEL_REBASE_FIELDS}

        prev_stored = stored

    if src_off or model_off:
        _save_reset_offsets(conn, source, offsets)
    conn.commit()
    clear_caches()
    return summary


def init_db():
    conn = connect(default_db_path())
    init_schema(conn)
    conn.close()


# --- Writers (the poller is the only intended caller) ---

def record_observation(conn: sqlite3.Connection, source: str, cycle_ts: int, result,
                       duration_ms: float = 0.0) -> None:
    """Store a parser's reading. `result` is a ParserResult (or anything
    with the same attributes). Readings are stored verbatim except across a
    tool-state reset (see the module docstring), where the pre-reset
    baseline is carried forward so the stored series stays cumulative."""
    _do_insert_usage(conn, source, cycle_ts,
                     result.sessions, result.messages,
                     result.input_tokens, result.output_tokens,
                     result.cache_read, result.cache_write,
                     result.models, duration_ms=duration_ms)


def record_quota(conn: sqlite3.Connection, source: str, cycle_ts: int, data, plan=None,
                 ok: bool = True, error: str | None = None, duration_ms: float = 0.0) -> None:
    """`data` may be the normalized dict (plan carried as `_plan`) or a flat
    list of limit rows, in which case pass `plan` explicitly."""
    _do_insert_quota(conn, source, cycle_ts, data, plan=plan,
                     ok=ok, error=error, duration_ms=duration_ms)


def record_status(conn: sqlite3.Connection, source: str, kind: str, cycle_ts: int,
                  ok: bool, error: str | None, duration_ms: float = 0.0) -> None:
    ts_str = datetime.fromtimestamp(cycle_ts, tz=timezone.utc).strftime('%Y-%m-%d %H:%M:%S')

    conn.execute('''
        INSERT OR REPLACE INTO collection_status (source, kind, cycle_ts, timestamp, ok, error, duration_ms)
        VALUES (?, ?, ?, ?, ?, ?, ?)
    ''', (source, kind, cycle_ts, ts_str, 1 if ok else 0, error, duration_ms))
    conn.commit()


def _model_to_dict(m) -> dict | None:
    if hasattr(m, 'model_name'):
        return {
            'model_name': m.model_name, 'messages': m.messages,
            'input_tokens': m.input_tokens, 'output_tokens': m.output_tokens,
            'cache_read': m.cache_read, 'cache_write': m.cache_write, 'cost': m.cost,
        }
    if isinstance(m, dict):
        name = m.get('name') or m.get('model_name')
        if not name:
            return None
        return {
            'model_name': name,
            'messages': m.get('Messages', m.get('messages', 0)),
            'input_tokens': m.get('Input Tokens', m.get('input_tokens', 0)),
            'output_tokens': m.get('Output Tokens', m.get('output_tokens', 0)),
            'cache_read': m.get('Cache Read', m.get('cache_read', 0)),
            'cache_write': m.get('Cache Write', m.get('cache_write', 0)),
            'cost': m.get('Cost', m.get('cost', 0.0)),
        }
    return None


# A counter falling below this fraction of its previous reading is treated
# as tool state loss (reinstall, sessions archived/deleted) rather than the
# normal jitter of a windowed source, whose on-disk data shrinks by a few
# percent as old files age out.
_RESET_DROP_RATIO = 0.5

_MODEL_REBASE_FIELDS = _MODEL_FIELDS + ('cost',)


def _is_reset(raw, last_raw) -> bool:
    return last_raw > 0 and raw < last_raw * _RESET_DROP_RATIO


def _load_reset_offsets(conn, source: str) -> dict:
    """Per-source rebase state persisted in meta: {'source': {field: offset},
    'models': {model_name: {field: offset}}}. An offset is the cumulative
    count a tool had reached before wiping its own state; stored values are
    the tool's current reading plus the offset. A model entry whose model no
    longer appears in the parse doubles as a frozen ('ghost') row — see
    _do_insert_usage."""
    row = conn.execute(
        "SELECT value FROM meta WHERE key=?", (f'reset_offsets:{source}',)).fetchone()
    data = json.loads(row['value']) if row else {}
    data.setdefault('source', {})
    data.setdefault('models', {})
    return data


def _save_reset_offsets(conn, source: str, offsets: dict) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
        (f'reset_offsets:{source}', json.dumps(offsets)))


def _reconcile_source_offsets(base_vals: dict, models_map: dict,
                              model_off: dict, src_off: dict) -> bool:
    """Keep source offsets in lockstep with per-model offsets when raw model sums match."""
    reconciled = False
    for f in _MODEL_FIELDS:
        model_raw_sum = sum((row[f] or 0) for row in models_map.values())
        if base_vals[f] == model_raw_sum:
            total_off = sum(off.get(f, 0) for off in model_off.values())
            if src_off.get(f, 0) != total_off:
                if total_off:
                    src_off[f] = total_off
                else:
                    src_off.pop(f, None)
                reconciled = True
    return reconciled


def _do_insert_usage(conn, source, cycle_ts, sessions, messages, input_tokens,
                     output_tokens, cache_read, cache_write, models, duration_ms: float = 0.0):
    ts_str = datetime.fromtimestamp(cycle_ts, tz=timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
    raw = dict(zip(_USAGE_FIELDS, (
        sessions or 0, messages or 0, input_tokens or 0,
        output_tokens or 0, cache_read or 0, cache_write or 0)))

    # Reset rebase: compare against the last *earlier* cycle (a same-cycle
    # INSERT OR REPLACE rewrite must not compare a reading against itself).
    # last stored - offset recovers the tool's own previous reading.
    offsets = _load_reset_offsets(conn, source)
    src_off = offsets['source']
    model_off = offsets['models']
    prev = conn.execute(
        'SELECT * FROM usage_history WHERE source=? AND cycle_ts<? '
        'ORDER BY cycle_ts DESC LIMIT 1', (source, cycle_ts)).fetchone()

    parsed = {}
    for m in models or []:
        md = _model_to_dict(m)
        if md is not None:
            parsed[md['model_name']] = md

    source_reset = False
    if prev is not None:
        for f in _USAGE_FIELDS:
            last_raw = (prev[f] or 0) - src_off.get(f, 0)
            if _is_reset(raw[f], last_raw):
                src_off[f] = src_off.get(f, 0) + last_raw
                source_reset = True

    if source_reset and prev is not None:
        # Models the tool reported last cycle but no longer knows about were
        # wiped with the rest of its state; freeze each at its last stored
        # value so per-cycle model sums keep matching the rebased source row.
        for r in conn.execute(
                'SELECT * FROM model_usage WHERE source=? AND cycle_ts=?',
                (source, prev['cycle_ts'])):
            if r['model_name'] not in parsed:
                model_off[r['model_name']] = {
                    f: (r[f] or 0) for f in _MODEL_REBASE_FIELDS}

        for name, md in parsed.items():
            off = model_off.get(name, {})
            prev_m = conn.execute(
                'SELECT * FROM model_usage WHERE source=? AND model_name=? AND cycle_ts<? '
                'ORDER BY cycle_ts DESC LIMIT 1', (source, name, cycle_ts)).fetchone()
            if prev_m is not None:
                for f in _MODEL_REBASE_FIELDS:
                    last_raw = (prev_m[f] or 0) - off.get(f, 0)
                    if _is_reset(md[f] or 0, last_raw):
                        off[f] = off.get(f, 0) + last_raw
                        model_off[name] = off

        # Keep source offsets in lockstep with per-model offsets for any field
        # attributed across models so partial resets (some models wiped while
        # others survive) never double-count surviving models in usage_history.
        if parsed or model_off:
            _reconcile_source_offsets(raw, parsed, model_off, src_off)

    conn.execute('''
        INSERT OR REPLACE INTO usage_history (
            timestamp, source, cycle_ts, sessions, messages,
            input_tokens, output_tokens, cache_read, cache_write
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
    ''', (ts_str, source, cycle_ts) + tuple(
        raw[f] + src_off.get(f, 0) for f in _USAGE_FIELDS))

    for name, md in parsed.items():
        off = model_off.get(name, {})
        conn.execute('''
            INSERT OR REPLACE INTO model_usage (
                timestamp, source, cycle_ts, model_name, messages,
                input_tokens, output_tokens, cache_read, cache_write, cost
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ''', (ts_str, source, cycle_ts, name) + tuple(
            (md[f] or 0) + off.get(f, 0) for f in _MODEL_REBASE_FIELDS))

    # Ghost rows: a model frozen at a reset keeps one row per cycle so it
    # stays in the per-model breakdown and in the model-sum invariant.
    for name, off in model_off.items():
        if name in parsed:
            continue
        conn.execute('''
            INSERT OR REPLACE INTO model_usage (
                timestamp, source, cycle_ts, model_name, messages,
                input_tokens, output_tokens, cache_read, cache_write, cost
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ''', (ts_str, source, cycle_ts, name) + tuple(
            off.get(f, 0) for f in _MODEL_REBASE_FIELDS))

    if src_off or model_off:
        _save_reset_offsets(conn, source, offsets)

    # Invariant: every usage_history write is paired with a collection_status
    # row, enforced here (not by caller discipline) so no future caller —
    # poller, test, or one-off script — can silently create ungoverned data.
    conn.execute('''
        INSERT OR REPLACE INTO collection_status (source, kind, cycle_ts, timestamp, ok, error, duration_ms)
        VALUES (?, 'usage', ?, ?, 1, NULL, ?)
    ''', (source, cycle_ts, ts_str, duration_ms))

    conn.commit()


# --- Read-time derivation ---

def _source_deltas_map(u_rows: list) -> tuple:
    """Return `(source_min_ts, {cycle_ts: (dm, din, dout, dcr, dcw)})` from derived source rows."""
    if not u_rows:
        return None, {}
    min_ts = u_rows[0]['cycle_ts']
    deltas = {
        r['cycle_ts']: (
            r['delta_messages'],
            r['delta_input_tokens'],
            r['delta_output_tokens'],
            r['delta_cache_read'],
            r['delta_cache_write'],
        )
        for r in u_rows
    }
    return min_ts, deltas


def _make_model_dict(source: str, cts: int, ts_str: str, name: str,
                     tot_m: int, tot_in: int, tot_out: int, tot_cr: int, tot_cw: int, tot_cost: float,
                     dm: int, din: int, dout: int, dcr: int, dcw: int, dcost: float,
                     row_id: int | None = None) -> dict:
    d = {
        'source': source,
        'cycle_ts': cts,
        'timestamp': ts_str,
        'model_name': name,
        'messages': tot_m,
        'input_tokens': tot_in,
        'output_tokens': tot_out,
        'cache_read': tot_cr,
        'cache_write': tot_cw,
        'cost': tot_cost,
        'delta_messages': dm,
        'delta_input_tokens': din,
        'delta_output_tokens': dout,
        'delta_cache_read': dcr,
        'delta_cache_write': dcw,
        'delta_cost': dcost,
    }
    if row_id is not None:
        d['id'] = row_id
    return d


def _models_by_cycle_from_tracks(by_model: dict, source: str, cycle_timestamps: dict,
                                 start_ts: int | None = None, only_cycle: int | None = None) -> dict:
    """Reconstruct per-cycle model breakdown dicts from compact cached `array` tracks."""
    by_cycle: dict = {}
    for name, track in by_model.items():
        ts_arr = track['ts']
        if not ts_arr:
            continue
        if only_cycle is not None:
            i = bisect_left(ts_arr, only_cycle)
            if i >= len(ts_arr) or ts_arr[i] != only_cycle:
                continue
            lo, hi = i, i + 1
        elif start_ts is not None:
            lo, hi = bisect_left(ts_arr, start_ts), len(ts_arr)
        else:
            lo, hi = 0, len(ts_arr)

        msgs, inps, outs, crs, cws, costs = (
            track['msg'], track['inp'], track['out'], track['cr'], track['cw'], track['cost']
        )
        for i in range(lo, hi):
            cts = ts_arr[i]
            tot_m, tot_in, tot_out, tot_cr, tot_cw, tot_cost = (
                msgs[i], inps[i], outs[i], crs[i], cws[i], costs[i]
            )
            if i == 0:
                dm, din, dout, dcr, dcw, dcost = tot_m, tot_in, tot_out, tot_cr, tot_cw, tot_cost
            else:
                dm = tot_m - msgs[i - 1]
                din = tot_in - inps[i - 1]
                dout = tot_out - outs[i - 1]
                dcr = tot_cr - crs[i - 1]
                dcw = tot_cw - cws[i - 1]
                dcost = max(0.0, tot_cost - costs[i - 1])
            ts_str = cycle_timestamps.get(cts)
            if ts_str is None:
                ts_str = datetime.fromtimestamp(cts, tz=timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
            by_cycle.setdefault(cts, []).append(_make_model_dict(
                source, cts, ts_str, name,
                tot_m, tot_in, tot_out, tot_cr, tot_cw, tot_cost,
                dm, din, dout, dcr, dcw, dcost,
            ))
    for models in by_cycle.values():
        models.sort(key=lambda m: (-m['input_tokens'], m['model_name']))
    return by_cycle


# In-memory incremental series caches keyed inside `_latest_cache` by
# `(db_file, source, 'usage' | 'models')`. Keeping both inside `_latest_cache`
# preserves compatibility with existing callers/tests that clear `_latest_cache`
# directly. In-memory (`:memory:`) databases are never cached because distinct
# connections share the same empty db_file string.
_cache_lock = threading.Lock()
_latest_cache: dict = {}
_series_locks: dict = {}
_series_locks_guard = threading.Lock()


def _series_lock_for(cache_key: tuple) -> threading.Lock:
    """Per-(db_file, source, kind) lock preventing concurrent cold rebuild stampedes."""
    with _series_locks_guard:
        lock = _series_locks.get(cache_key)
        if lock is None:
            lock = _series_locks[cache_key] = threading.Lock()
        return lock


def clear_caches() -> None:
    """Clear all cached derived usage and model series."""
    with _cache_lock:
        _latest_cache.clear()


def _db_file_for_conn(conn: sqlite3.Connection) -> str:
    row = conn.execute("PRAGMA database_list").fetchone()
    return row[2] if row and len(row) > 2 else ''


def _derive_usage_tuples(raw_tuples: list, prev_raw=None, totals=None):
    if totals is None:
        tot_s = tot_m = tot_in = tot_out = tot_cr = tot_cw = 0
    else:
        tot_s, tot_m, tot_in, tot_out, tot_cr, tot_cw = totals

    ts_arr = array('q')
    derived = []
    for row_id, src, cts, ts_str, r_s, r_m, r_in, r_out, r_cr, r_cw in raw_tuples:
        s = r_s or 0
        m = r_m or 0
        inp = r_in or 0
        out = r_out or 0
        cr = r_cr or 0
        cw = r_cw or 0
        if prev_raw is None:
            ds = dm = din = dout = dcr = dcw = 0
        else:
            ps, pm, pin, pout, pcr, pcw = prev_raw
            ds = s - ps if s > ps else 0
            dm = m - pm if m > pm else 0
            din = inp - pin if inp > pin else 0
            dout = out - pout if out > pout else 0
            dcr = cr - pcr if cr > pcr else 0
            dcw = cw - pcw if cw > pcw else 0
        tot_s += ds
        tot_m += dm
        tot_in += din
        tot_out += dout
        tot_cr += dcr
        tot_cw += dcw
        prev_raw = (s, m, inp, out, cr, cw)
        cts_i = cts or 0
        ts_arr.append(cts_i)
        derived.append({
            'id': row_id,
            'source': src,
            'cycle_ts': cts_i,
            'timestamp': ts_str,
            'sessions': tot_s,
            'messages': tot_m,
            'input_tokens': tot_in,
            'output_tokens': tot_out,
            'cache_read': tot_cr,
            'cache_write': tot_cw,
            'delta_sessions': ds,
            'delta_messages': dm,
            'delta_input_tokens': din,
            'delta_output_tokens': dout,
            'delta_cache_read': dcr,
            'delta_cache_write': dcw,
        })
    return ts_arr, derived, prev_raw, (tot_s, tot_m, tot_in, tot_out, tot_cr, tot_cw)


_USAGE_COLS_SQL = (
    "id, source, cycle_ts, timestamp, sessions, messages, "
    "input_tokens, output_tokens, cache_read, cache_write"
)


def _get_usage_series(conn: sqlite3.Connection, source: str, db_file: str = None) -> dict:
    """Return `{ 'ts': array('q'), 'rows': list[dict] }` for `source`, using
    O(1) B-tree endpoint + primary-key-tail checks and incremental poll appends."""
    if db_file is None:
        db_file = _db_file_for_conn(conn)
    cur = conn.cursor()
    cur.row_factory = None

    if not db_file:
        cur.execute(
            f"SELECT {_USAGE_COLS_SQL} FROM usage_history WHERE source=? ORDER BY cycle_ts ASC",
            (source,),
        )
        ts_arr, derived, _, _ = _derive_usage_tuples(cur.fetchall())
        return {'ts': ts_arr, 'rows': derived}

    head = cur.execute(
        f"SELECT {_USAGE_COLS_SQL} FROM usage_history WHERE source=? ORDER BY cycle_ts ASC LIMIT 1",
        (source,),
    ).fetchone()
    if head is None:
        return {'ts': array('q'), 'rows': []}

    tail = cur.execute(
        f"SELECT {_USAGE_COLS_SQL} FROM usage_history WHERE source=? ORDER BY cycle_ts DESC LIMIT 1",
        (source,),
    ).fetchone()
    uh_max_id = cur.execute("SELECT MAX(id) FROM usage_history").fetchone()[0] or 0

    cache_key = (db_file, source, 'usage')
    with _cache_lock:
        cached = _latest_cache.get(cache_key)
    if (
        cached is not None
        and head == cached['head']
        and tail == cached['tail']
        and uh_max_id == cached['checked_max_id']
    ):
        return cached

    with _series_lock_for(cache_key):
        with _cache_lock:
            cached = _latest_cache.get(cache_key)

        if cached is not None and head == cached['head']:
            if tail == cached['tail']:
                if uh_max_id == cached['checked_max_id']:
                    return cached
                if uh_max_id > cached['checked_max_id']:
                    has_mid = cur.execute(
                        "SELECT 1 FROM usage_history WHERE id > ? AND source=? LIMIT 1",
                        (cached['checked_max_id'], source),
                    ).fetchone()
                    if has_mid is None:
                        updated = {**cached, 'checked_max_id': uh_max_id}
                        with _cache_lock:
                            _latest_cache[cache_key] = updated
                        return updated
            elif tail[2] > cached['max_ts'] and uh_max_id > cached['checked_max_id']:
                prev_tail = cur.execute(
                    f"SELECT {_USAGE_COLS_SQL} FROM usage_history WHERE source=? AND cycle_ts=?",
                    (source, cached['max_ts']),
                ).fetchone()
                if prev_tail == cached['tail']:
                    add_raw = cur.execute(
                        f"SELECT {_USAGE_COLS_SQL} FROM usage_history "
                        "WHERE id > ? AND source=? ORDER BY cycle_ts ASC",
                        (cached['checked_max_id'], source),
                    ).fetchall()
                    if add_raw and add_raw[0][2] > cached['max_ts'] and add_raw[-1] == tail:
                        add_ts, add_rows, prev_raw, totals = _derive_usage_tuples(
                            add_raw, prev_raw=cached['prev_raw'], totals=cached['totals']
                        )
                        new_ts = array('q', cached['ts'])
                        new_ts.extend(add_ts)
                        new_entry = {
                            'checked_max_id': uh_max_id,
                            'head': head,
                            'tail': tail,
                            'max_ts': tail[2],
                            'prev_raw': prev_raw,
                            'totals': totals,
                            'ts': new_ts,
                            'rows': cached['rows'] + add_rows,
                        }
                        with _cache_lock:
                            _latest_cache[cache_key] = new_entry
                        return new_entry

        all_raw = cur.execute(
            f"SELECT {_USAGE_COLS_SQL} FROM usage_history WHERE source=? ORDER BY cycle_ts ASC",
            (source,),
        ).fetchall()
        if not all_raw:
            return {'ts': array('q'), 'rows': []}
        rebuilt_max_id = cur.execute("SELECT MAX(id) FROM usage_history").fetchone()[0] or 0
        ts_arr, derived, prev_raw, totals = _derive_usage_tuples(all_raw)
        new_entry = {
            'checked_max_id': rebuilt_max_id,
            'head': all_raw[0],
            'tail': all_raw[-1],
            'max_ts': all_raw[-1][2],
            'prev_raw': prev_raw,
            'totals': totals,
            'ts': ts_arr,
            'rows': derived,
        }
        with _cache_lock:
            _latest_cache[cache_key] = new_entry
        return new_entry


def _model_fp_rows(cur, source: str, cycle_ts: int) -> tuple:
    cur.execute(
        "SELECT id, model_name, messages, input_tokens, output_tokens, "
        "cache_read, cache_write, ROUND(COALESCE(cost, 0.0), 8) "
        "FROM model_usage WHERE source=? AND cycle_ts=? ORDER BY model_name ASC",
        (source, cycle_ts),
    )
    return tuple(cur.fetchall())


def _append_model_tuples(raw_rows: list, source: str, max_ts: int,
                         by_model: dict = None, clone_touched: bool = False,
                         source_min_ts: int = None, source_deltas: dict = None):
    tracks = {} if by_model is None else dict(by_model)
    cloned = set()
    latest_models = []
    src_deltas = source_deltas or {}
    max_ts_str = (
        datetime.fromtimestamp(max_ts, tz=timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
        if max_ts else ''
    )

    # Mutable per-model accumulator + bound array.append methods so existing-model
    # rows (~99.95% of scans) avoid per-row tuple/dict unpacking & allocation.
    fast: dict[str, list] = {}

    def _get_fast(name: str) -> list:
        st = fast.get(name)
        if st is not None:
            return st
        track = tracks[name]
        if clone_touched and name not in cloned:
            track = {
                'ts': array('q', track['ts']),
                'msg': array('q', track['msg']),
                'inp': array('q', track['inp']),
                'out': array('q', track['out']),
                'cr': array('q', track['cr']),
                'cw': array('q', track['cw']),
                'cost': array('d', track['cost']),
                'prev_raw': track['prev_raw'],
                'totals': track['totals'],
            }
            tracks[name] = track
            cloned.add(name)
        pm, pin, pout, pcr, pcw, pcost = track['prev_raw']
        tm, tin, tout, tcr, tcw, tcost = track['totals']
        st = [
            pm, pin, pout, pcr, pcw, pcost,
            tm, tin, tout, tcr, tcw, tcost,
            track['ts'].append, track['msg'].append, track['inp'].append,
            track['out'].append, track['cr'].append, track['cw'].append,
            track['cost'].append,
        ]
        fast[name] = st
        return st

    n = len(raw_rows)
    idx = 0
    while idx < n:
        cts_first = raw_rows[idx][1] or 0
        end = idx + 1
        while end < n and (raw_rows[end][1] or 0) == cts_first:
            end += 1

        all_known = True
        for k in range(idx, end):
            if raw_rows[k][2] not in tracks:
                all_known = False
                break

        if all_known:
            for k in range(idx, end):
                row_id, cts, name, r_m, r_in, r_out, r_cr, r_cw, r_cost = raw_rows[k]
                m = r_m or 0
                inp = r_in or 0
                out = r_out or 0
                cr = r_cr or 0
                cw = r_cw or 0
                cost = float(r_cost or 0.0)
                cts_i = cts or 0

                st = _get_fast(name)
                dm = m - st[0] if m > st[0] else 0
                din = inp - st[1] if inp > st[1] else 0
                dout = out - st[2] if out > st[2] else 0
                dcr = cr - st[3] if cr > st[3] else 0
                dcw = cw - st[4] if cw > st[4] else 0
                dcost = cost - st[5] if cost > st[5] else 0.0
                st[0] = m; st[1] = inp; st[2] = out; st[3] = cr; st[4] = cw; st[5] = cost
                tot_m = st[6] + dm
                tot_in = st[7] + din
                tot_out = st[8] + dout
                tot_cr = st[9] + dcr
                tot_cw = st[10] + dcw
                tot_cost = st[11] + dcost
                st[6] = tot_m; st[7] = tot_in; st[8] = tot_out
                st[9] = tot_cr; st[10] = tot_cw; st[11] = tot_cost
                st[12](cts_i); st[13](tot_m); st[14](tot_in); st[15](tot_out)
                st[16](tot_cr); st[17](tot_cw); st[18](tot_cost)

                if cts_i == max_ts:
                    latest_models.append(_make_model_dict(
                        source, cts_i, max_ts_str, name,
                        tot_m, tot_in, tot_out, tot_cr, tot_cw, tot_cost,
                        dm, din, dout, dcr, dcw, dcost, row_id=row_id,
                    ))
            idx = end
            continue

        batch = raw_rows[idx:end]
        idx = end
        existing_batch = []
        new_batch = []
        for row in batch:
            (existing_batch if row[2] in tracks else new_batch).append(row)

        ex_dm = ex_din = ex_dout = ex_dcr = ex_dcw = 0

        for row_id, cts, name, r_m, r_in, r_out, r_cr, r_cw, r_cost in existing_batch:
            m = r_m or 0
            inp = r_in or 0
            out = r_out or 0
            cr = r_cr or 0
            cw = r_cw or 0
            cost = float(r_cost or 0.0)
            cts_i = cts or 0

            st = _get_fast(name)
            dm = m - st[0] if m > st[0] else 0
            din = inp - st[1] if inp > st[1] else 0
            dout = out - st[2] if out > st[2] else 0
            dcr = cr - st[3] if cr > st[3] else 0
            dcw = cw - st[4] if cw > st[4] else 0
            dcost = cost - st[5] if cost > st[5] else 0.0
            ex_dm += dm
            ex_din += din
            ex_dout += dout
            ex_dcr += dcr
            ex_dcw += dcw
            st[0] = m; st[1] = inp; st[2] = out; st[3] = cr; st[4] = cw; st[5] = cost
            tot_m = st[6] + dm
            tot_in = st[7] + din
            tot_out = st[8] + dout
            tot_cr = st[9] + dcr
            tot_cw = st[10] + dcw
            tot_cost = st[11] + dcost
            st[6] = tot_m; st[7] = tot_in; st[8] = tot_out
            st[9] = tot_cr; st[10] = tot_cw; st[11] = tot_cost
            st[12](cts_i); st[13](tot_m); st[14](tot_in); st[15](tot_out)
            st[16](tot_cr); st[17](tot_cw); st[18](tot_cost)

            if cts_i == max_ts:
                latest_models.append(_make_model_dict(
                    source, cts_i, max_ts_str, name,
                    tot_m, tot_in, tot_out, tot_cr, tot_cw, tot_cost,
                    dm, din, dout, dcr, dcw, dcost, row_id=row_id,
                ))

        can_claim = (
            source_min_ts is not None
            and cts_first > source_min_ts
            and cts_first in src_deltas
        )
        if can_claim:
            s_dm, s_din, s_dout, s_dcr, s_dcw = src_deltas[cts_first]
            rem_dm = max(0, s_dm - ex_dm)
            rem_din = max(0, s_din - ex_din)
            rem_dout = max(0, s_dout - ex_dout)
            rem_dcr = max(0, s_dcr - ex_dcr)
            rem_dcw = max(0, s_dcw - ex_dcw)
        else:
            rem_dm = rem_din = rem_dout = rem_dcr = rem_dcw = 0

        for row_id, cts, name, r_m, r_in, r_out, r_cr, r_cw, r_cost in new_batch:
            m = r_m or 0
            inp = r_in or 0
            out = r_out or 0
            cr = r_cr or 0
            cw = r_cw or 0
            cost = float(r_cost or 0.0)
            cts_i = cts or 0

            if can_claim and name != 'Unattributed':
                dm = min(m, rem_dm); rem_dm -= dm
                din = min(inp, rem_din); rem_din -= din
                dout = min(out, rem_dout); rem_dout -= dout
                dcr = min(cr, rem_dcr); rem_dcr -= dcr
                dcw = min(cw, rem_dcw); rem_dcw -= dcw
                raw_tok = inp + out
                if raw_tok > 0:
                    dcost = cost * ((din + dout) / raw_tok)
                elif m > 0:
                    dcost = cost * (dm / m)
                else:
                    dcost = 0.0
            else:
                dm = din = dout = dcr = dcw = 0
                dcost = 0.0

            tot_m, tot_in, tot_out, tot_cr, tot_cw, tot_cost = dm, din, dout, dcr, dcw, dcost
            track = {
                'ts': array('q', [cts_i]),
                'msg': array('q', [tot_m]),
                'inp': array('q', [tot_in]),
                'out': array('q', [tot_out]),
                'cr': array('q', [tot_cr]),
                'cw': array('q', [tot_cw]),
                'cost': array('d', [tot_cost]),
                'prev_raw': (m, inp, out, cr, cw, cost),
                'totals': (tot_m, tot_in, tot_out, tot_cr, tot_cw, tot_cost),
            }
            tracks[name] = track
            cloned.add(name)

            if cts_i == max_ts:
                latest_models.append(_make_model_dict(
                    source, cts_i, max_ts_str, name,
                    tot_m, tot_in, tot_out, tot_cr, tot_cw, tot_cost,
                    dm, din, dout, dcr, dcw, dcost, row_id=row_id,
                ))

    for name, st in fast.items():
        tr = tracks[name]
        tr['prev_raw'] = tuple(st[:6])
        tr['totals'] = tuple(st[6:12])

    latest_models.sort(key=lambda d: (-d['input_tokens'], d['model_name']))
    return tracks, latest_models


_MODEL_COLS_SQL = (
    "id, cycle_ts, model_name, messages, input_tokens, "
    "output_tokens, cache_read, cache_write, cost"
)


def _get_model_series(conn: sqlite3.Connection, source: str, db_file: str = None,
                      u_series: dict = None) -> dict:
    """Return compact per-model `array` series + derived `latest_models` for `source`."""
    if db_file is None:
        db_file = _db_file_for_conn(conn)
    cur = conn.cursor()
    cur.row_factory = None

    if not db_file:
        cur.execute(
            f"SELECT {_MODEL_COLS_SQL} FROM model_usage WHERE source=? "
            "ORDER BY cycle_ts ASC, model_name ASC",
            (source,),
        )
        all_raw = cur.fetchall()
        if not all_raw:
            return {'max_ts': None, 'by_model': {}, 'latest_models': []}
        max_ts = all_raw[-1][1]
        if u_series is None:
            u_series = _get_usage_series(conn, source, db_file=db_file)
        src_min_ts, src_deltas = _source_deltas_map(u_series['rows'])
        tracks, latest_models = _append_model_tuples(
            all_raw, source, max_ts,
            source_min_ts=src_min_ts, source_deltas=src_deltas,
        )
        return {'max_ts': max_ts, 'by_model': tracks, 'latest_models': latest_models}

    min_ts, max_ts, mu_max_id = cur.execute(
        "SELECT "
        "(SELECT cycle_ts FROM model_usage WHERE source=? ORDER BY cycle_ts ASC LIMIT 1), "
        "(SELECT cycle_ts FROM model_usage WHERE source=? ORDER BY cycle_ts DESC LIMIT 1), "
        "(SELECT COALESCE(MAX(id), 0) FROM model_usage)",
        (source, source),
    ).fetchone()
    if min_ts is None:
        return {'max_ts': None, 'by_model': {}, 'latest_models': []}

    head = _model_fp_rows(cur, source, min_ts)
    tail = _model_fp_rows(cur, source, max_ts) if max_ts != min_ts else head

    cache_key = (db_file, source, 'models')
    with _cache_lock:
        cached = _latest_cache.get(cache_key)
    if (
        cached is not None
        and head == cached['head']
        and tail == cached['tail']
        and max_ts == cached['max_ts']
        and mu_max_id == cached['checked_max_id']
    ):
        return cached

    with _series_lock_for(cache_key):
        with _cache_lock:
            cached = _latest_cache.get(cache_key)

        if cached is not None and head == cached['head']:
            if tail == cached['tail'] and max_ts == cached['max_ts']:
                if mu_max_id == cached['checked_max_id']:
                    return cached
                if mu_max_id > cached['checked_max_id']:
                    has_mid = cur.execute(
                        "SELECT 1 FROM model_usage WHERE id > ? AND source=? LIMIT 1",
                        (cached['checked_max_id'], source),
                    ).fetchone()
                    if has_mid is None:
                        updated = {**cached, 'checked_max_id': mu_max_id}
                        with _cache_lock:
                            _latest_cache[cache_key] = updated
                        return updated
            elif max_ts > cached['max_ts'] and mu_max_id > cached['checked_max_id']:
                prev_tail = _model_fp_rows(cur, source, cached['max_ts'])
                if prev_tail == cached['tail']:
                    add_raw = cur.execute(
                        f"SELECT {_MODEL_COLS_SQL} FROM model_usage "
                        "WHERE id > ? AND source=? ORDER BY cycle_ts ASC, model_name ASC",
                        (cached['checked_max_id'], source),
                    ).fetchall()
                    if add_raw and add_raw[0][1] > cached['max_ts']:
                        added_tail = tuple(
                            (r[0], r[2], r[3], r[4], r[5], r[6], r[7], round(float(r[8] or 0.0), 8))
                            for r in add_raw if r[1] == max_ts
                        )
                        if added_tail == tail:
                            if u_series is None:
                                u_series = _get_usage_series(conn, source, db_file=db_file)
                            u_rows = u_series['rows']
                            src_min_ts = u_rows[0]['cycle_ts'] if u_rows else None
                            tail_start = bisect_left(u_series['ts'], add_raw[0][1]) if u_rows else 0
                            _, tail_deltas = _source_deltas_map(u_rows[tail_start:])
                            tracks, latest_models = _append_model_tuples(
                                add_raw, source, max_ts,
                                by_model=cached['by_model'], clone_touched=True,
                                source_min_ts=src_min_ts, source_deltas=tail_deltas,
                            )
                            new_entry = {
                                'checked_max_id': mu_max_id,
                                'head': head,
                                'tail': tail,
                                'max_ts': max_ts,
                                'by_model': tracks,
                                'latest_models': latest_models,
                            }
                            with _cache_lock:
                                _latest_cache[cache_key] = new_entry
                            return new_entry

        all_raw = cur.execute(
            f"SELECT {_MODEL_COLS_SQL} FROM model_usage WHERE source=? "
            "ORDER BY cycle_ts ASC, model_name ASC",
            (source,),
        ).fetchall()
        if not all_raw:
            return {'max_ts': None, 'by_model': {}, 'latest_models': []}
        rebuilt_max_id = cur.execute("SELECT MAX(id) FROM model_usage").fetchone()[0] or 0
        r_min_ts = all_raw[0][1]
        r_max_ts = all_raw[-1][1]
        rebuilt_head = _model_fp_rows(cur, source, r_min_ts)
        rebuilt_tail = _model_fp_rows(cur, source, r_max_ts) if r_max_ts != r_min_ts else rebuilt_head
        if u_series is None:
            u_series = _get_usage_series(conn, source, db_file=db_file)
        src_min_ts, src_deltas = _source_deltas_map(u_series['rows'])
        tracks, latest_models = _append_model_tuples(
            all_raw, source, r_max_ts,
            source_min_ts=src_min_ts, source_deltas=src_deltas,
        )
        new_entry = {
            'checked_max_id': rebuilt_max_id,
            'head': rebuilt_head,
            'tail': rebuilt_tail,
            'max_ts': r_max_ts,
            'by_model': tracks,
            'latest_models': latest_models,
        }
        with _cache_lock:
            _latest_cache[cache_key] = new_entry
        return new_entry


def warm_caches(db_path: str) -> None:
    """Pre-populate derived usage and model series caches for all sources."""
    if not db_path or db_path == ':memory:':
        return
    try:
        from source_registry import get_all_names
        conn = connect(db_path)
        try:
            db_file = _db_file_for_conn(conn)
            if not db_file:
                return
            for src in get_all_names():
                u_series = _get_usage_series(conn, src, db_file=db_file)
                _get_model_series(conn, src, db_file=db_file, u_series=u_series)
        finally:
            conn.close()
    except Exception:
        pass


def _derived_source_history(conn: sqlite3.Connection, source: str, with_models: bool = True,
                            latest_only: bool = False, start_ts: int = None,
                            db_file: str = None, max_points: int = 0) -> list:
    u_series = _get_usage_series(conn, source, db_file=db_file)
    all_u_rows = u_series['rows']
    if not all_u_rows:
        return []

    if not with_models:
        if latest_only:
            last = all_u_rows[-1]
            if start_ts is not None and last['cycle_ts'] < start_ts:
                return []
            return [dict(last)]
        sliced = all_u_rows[bisect_left(u_series['ts'], start_ts):] if start_ts is not None else all_u_rows
        if max_points and max_points > 0 and len(sliced) > max_points:
            return downsample_history(sliced, max_points=max_points, floor_ts=start_ts)
        return [dict(r) for r in sliced]

    if latest_only:
        last_u = dict(all_u_rows[-1])
        if start_ts is not None and last_u['cycle_ts'] < start_ts:
            return []
        last_cts = last_u['cycle_ts']
        m_series = _get_model_series(conn, source, db_file=db_file, u_series=u_series)
        if m_series['max_ts'] == last_cts:
            last_u['models'] = [dict(m) for m in m_series['latest_models']]
        elif m_series['max_ts'] is None or m_series['max_ts'] < last_cts:
            last_u['models'] = []
        else:
            models_by_cycle = _models_by_cycle_from_tracks(
                m_series['by_model'], source, {last_cts: last_u['timestamp']}, only_cycle=last_cts,
            )
            last_u['models'] = models_by_cycle.get(last_cts, [])
        return [last_u]

    sliced = all_u_rows[bisect_left(u_series['ts'], start_ts):] if start_ts is not None else all_u_rows
    rows = [dict(r) for r in sliced]
    if rows:
        m_series = _get_model_series(conn, source, db_file=db_file, u_series=u_series)
        cycle_ts = {r['cycle_ts']: r['timestamp'] for r in rows}
        models_by_cycle = _models_by_cycle_from_tracks(
            m_series['by_model'], source, cycle_ts, start_ts=start_ts,
        )
        for r in rows:
            r['models'] = models_by_cycle.get(r['cycle_ts'], [])
    return rows


def _latest_source_row(conn: sqlite3.Connection, source: str, db_file: str = None):
    rows = _derived_source_history(conn, source, with_models=True, latest_only=True, db_file=db_file)
    return rows[-1] if rows else None


_BUCKET_STEPS = (1200, 1800, 3600, 7200, 10800, 14400, 21600, 43200, 86400)
_RAW_TAIL_POINTS = 12


def _choose_bucket_step(min_ts: int, max_ts: int, budget: int) -> int:
    budget = max(1, budget)
    for step in _BUCKET_STEPS:
        if (max_ts // step) - (min_ts // step) + 1 <= budget:
            return step
    if budget == 1:
        return max(86400, max_ts + 1)
    span = max(0, max_ts - min_ts)
    raw_step = math.ceil((span + 1) / (budget - 1))
    step = max(86400, ((raw_step + 86399) // 86400) * 86400)
    while (max_ts // step) - (min_ts // step) + 1 > budget:
        step *= 2
    return step


def _bucket_head_rows(head_rows: list, step: int, floor_ts: int = None) -> list:
    if not head_rows:
        return []
    out = []
    cur_bucket = None
    group = []

    def _flush(b_ts: int, grp: list) -> dict:
        last = grp[-1]
        b = {
            'id': last.get('id'),
            'source': last.get('source'),
            'cycle_ts': b_ts,
            'timestamp': datetime.fromtimestamp(b_ts, tz=timezone.utc).strftime('%Y-%m-%d %H:%M:%S'),
            'bucket_cycles': len(grp),
        }
        for f in _USAGE_FIELDS:
            b[f] = last[f]
            b[f'delta_{f}'] = sum(r[f'delta_{f}'] for r in grp)
        if 'models' in last:
            delta_map = {}
            for r in grp:
                for m in r.get('models', ()):
                    acc = delta_map.setdefault(m['model_name'], {
                        'delta_messages': 0,
                        'delta_input_tokens': 0,
                        'delta_output_tokens': 0,
                        'delta_cache_read': 0,
                        'delta_cache_write': 0,
                        'delta_cost': 0.0,
                    })
                    acc['delta_messages'] += m.get('delta_messages', 0)
                    acc['delta_input_tokens'] += m.get('delta_input_tokens', 0)
                    acc['delta_output_tokens'] += m.get('delta_output_tokens', 0)
                    acc['delta_cache_read'] += m.get('delta_cache_read', 0)
                    acc['delta_cache_write'] += m.get('delta_cache_write', 0)
                    acc['delta_cost'] += m.get('delta_cost', 0.0)
            b['models'] = [
                {**dict(m), **delta_map.get(m['model_name'], {})}
                for m in last['models']
            ]
        return b

    for r in head_rows:
        b_ts = (r['cycle_ts'] // step) * step
        if floor_ts is not None and b_ts < floor_ts:
            b_ts = floor_ts
        if cur_bucket is None or b_ts == cur_bucket:
            cur_bucket = b_ts
            group.append(r)
        else:
            out.append(_flush(cur_bucket, group))
            cur_bucket = b_ts
            group = [r]
    if group:
        out.append(_flush(cur_bucket, group))
    return out


def downsample_history(rows: list, max_points: int = 0, floor_ts: int = None) -> list:
    """Bucket older history onto a clean UTC time grid while preserving the
    newest 12 cycles at native resolution (so the header cycle strip and chart
    tail stay exact), summing `delta_*` inside buckets (no spike loss in Rate
    mode), and keeping bucket-end cumulative totals (exact Total mode)."""
    if not rows or not max_points or max_points <= 0 or len(rows) <= max_points:
        return rows

    tail_len = min(_RAW_TAIL_POINTS, max(1, max_points // 2)) if max_points <= 2 * _RAW_TAIL_POINTS else _RAW_TAIL_POINTS
    tail_len = min(tail_len, len(rows) - 1)
    head = rows[:-tail_len] if tail_len > 0 else rows
    tail = rows[-tail_len:] if tail_len > 0 else []
    budget = max(1, max_points - len(tail))
    step = _choose_bucket_step(head[0]['cycle_ts'], head[-1]['cycle_ts'], budget)
    return _bucket_head_rows(head, step, floor_ts=floor_ts) + [dict(r) for r in tail]


def history_by_source(conn: sqlite3.Connection, with_models: bool = False,
                      start_ts: int = None, max_points: int = 0,
                      poll_interval: int = 600) -> dict:
    """Return `{source: rows}` for all registered sources in one call, aligned
    to a single UTC bucket grid and raw tail cutoff when `max_points > 0`, and
    including a single pre-window carry-in anchor row when `start_ts` slices a
    source that has earlier history (so stacked Total charts carry forward
    paused sources without fetching their old series)."""
    from source_registry import get_all_names
    db_file = _db_file_for_conn(conn)
    sources = get_all_names()

    per_win: dict = {}
    per_anchor: dict = {}
    for src in sources:
        if not with_models:
            u_series = _get_usage_series(conn, src, db_file=db_file)
            all_rows = u_series['rows']
            if start_ts is not None and all_rows:
                idx = bisect_left(u_series['ts'], start_ts)
                per_win[src] = all_rows[idx:]
                per_anchor[src] = dict(all_rows[idx - 1]) if idx > 0 else None
            else:
                per_win[src] = all_rows
                per_anchor[src] = None
        else:
            all_rows = _derived_source_history(conn, src, with_models=True, start_ts=None, db_file=db_file)
            if start_ts is not None and all_rows:
                idx = bisect_left([r['cycle_ts'] for r in all_rows], start_ts)
                per_win[src] = all_rows[idx:]
                per_anchor[src] = all_rows[idx - 1] if idx > 0 else None
            else:
                per_win[src] = all_rows
                per_anchor[src] = None

    need_downsample = (
        max_points and max_points > 0 and any(
            len(per_win[s]) + (1 if per_anchor[s] is not None else 0) > max_points
            for s in sources
        )
    )
    downsampled_applied = False
    if need_downsample:
        non_empty = [rows for rows in per_win.values() if rows]
        if non_empty:
            global_max_ts = max(rows[-1]['cycle_ts'] for rows in non_empty)
            has_any_anchor = any(a is not None for a in per_anchor.values())
            eff_max = max(1, max_points - (1 if has_any_anchor and max_points > 1 else 0))
            tail_cap = min(_RAW_TAIL_POINTS, max(1, eff_max // 2)) if eff_max <= 2 * _RAW_TAIL_POINTS else _RAW_TAIL_POINTS
            interval = max(1, poll_interval or 600)
            tail_cutoff_ts = global_max_ts - (tail_cap - 1) * interval

            per_head = {}
            per_tail = {}
            max_tail_seen = 0
            for src in sources:
                w = per_win[src]
                if not w:
                    per_head[src] = []
                    per_tail[src] = []
                    continue
                split_idx = len(w)
                while (
                    split_idx > 0
                    and (len(w) - split_idx) < tail_cap
                    and w[split_idx - 1]['cycle_ts'] >= tail_cutoff_ts
                ):
                    split_idx -= 1
                per_head[src] = w[:split_idx]
                per_tail[src] = [dict(r) for r in w[split_idx:]]
                if len(per_tail[src]) > max_tail_seen:
                    max_tail_seen = len(per_tail[src])

            non_empty_heads = [h for h in per_head.values() if h]
            if non_empty_heads:
                head_min_ts = min(h[0]['cycle_ts'] for h in non_empty_heads)
                head_max_ts = max(h[-1]['cycle_ts'] for h in non_empty_heads)
                budget = max(1, eff_max - max_tail_seen)
                step = _choose_bucket_step(head_min_ts, head_max_ts, budget)
                for src in sources:
                    per_win[src] = _bucket_head_rows(per_head[src], step, floor_ts=start_ts) + per_tail[src]
                downsampled_applied = True

    out = {}
    for src in sources:
        win = per_win[src] if (downsampled_applied or with_models) else [dict(r) for r in per_win[src]]
        anchor = per_anchor[src]
        out[src] = ([anchor] + win) if anchor is not None else win
    return out


def _source_window_models(conn: sqlite3.Connection, source: str, db_file: str,
                          first_cycle_ts: int, last_cycle_ts: int,
                          tag_source: bool = False) -> list:
    m_series = _get_model_series(conn, source, db_file=db_file)
    by_model = m_series['by_model']
    if not by_model:
        return []
    deltas = []
    for model_name, track in by_model.items():
        m_ts = track['ts']
        if not m_ts:
            continue
        if m_ts[-1] == last_cycle_ts:
            last_i = len(m_ts) - 1
        else:
            last_i = bisect_left(m_ts, last_cycle_ts)
            if last_i >= len(m_ts) or m_ts[last_i] != last_cycle_ts:
                continue
        first_i = bisect_left(m_ts, first_cycle_ts)
        if first_i > last_i:
            continue
        if first_i == 0 and m_ts[0] > first_cycle_ts:
            base_msg = base_in = base_out = 0
            base_cost = 0.0
        else:
            base_msg = track['msg'][first_i]
            base_in = track['inp'][first_i]
            base_out = track['out'][first_i]
            base_cost = track['cost'][first_i]
        dm_msg = max(0, track['msg'][last_i] - base_msg)
        dm_in = max(0, track['inp'][last_i] - base_in)
        dm_out = max(0, track['out'][last_i] - base_out)
        dm_cost = max(0.0, track['cost'][last_i] - base_cost)
        if dm_msg > 0 or dm_in > 0 or dm_out > 0:
            entry = {
                'model_name': model_name,
                'messages': dm_msg,
                'input_tokens': dm_in,
                'output_tokens': dm_out,
                'cost': dm_cost,
            }
            if tag_source:
                entry['source'] = source
            deltas.append(entry)
    deltas.sort(key=lambda m: (m['input_tokens'] + m['output_tokens']), reverse=True)
    return deltas


_OVERVIEW_SUMMARY_FIELDS = ('sessions', 'messages', 'input_tokens', 'output_tokens', 'cache_read')


def window_summary(conn: sqlite3.Connection, source: str = None,
                   range_seconds: int = None) -> dict:
    """Compute `{ 'overview': dict | None, 'models': list[dict] }` for a time
    window (`range_seconds` before the newest observation, or all-time when
    `range_seconds is None`), matching `frontend/js/derive.js` without
    transferring per-cycle model histories over the wire."""
    if range_seconds is None:
        latest = latest_usage(conn, source=source)
        if not latest or (source is not None and source not in latest):
            return {'overview': None, 'models': []}
        overview = {f: 0 for f in _OVERVIEW_SUMMARY_FIELDS}
        models = []
        for src, src_data in latest.items():
            for f in _OVERVIEW_SUMMARY_FIELDS:
                overview[f] += (src_data.get(f) or 0)
            for m in src_data.get('models', ()):
                entry = {
                    'model_name': m['model_name'],
                    'messages': m.get('messages', 0),
                    'input_tokens': m.get('input_tokens', 0),
                    'output_tokens': m.get('output_tokens', 0),
                    'cost': m.get('cost', 0.0),
                }
                if source is None:
                    entry['source'] = src
                models.append(entry)
        models.sort(key=lambda m: (m['input_tokens'] + m['output_tokens']), reverse=True)
        return {'overview': overview, 'models': models}

    db_file = _db_file_for_conn(conn)
    if source is not None:
        sources = [source]
    else:
        from source_registry import get_all_names
        sources = get_all_names()

    u_map = {src: _get_usage_series(conn, src, db_file=db_file) for src in sources}
    end_candidates = [s['ts'][-1] for s in u_map.values() if s['ts']]
    if source is not None:
        if not end_candidates or len(u_map[source]['rows']) < 2:
            return {'overview': None, 'models': []}
    elif not end_candidates:
        return {'overview': {f: 0 for f in _OVERVIEW_SUMMARY_FIELDS}, 'models': []}

    cutoff_ts = max(end_candidates) - range_seconds
    overview = {f: 0 for f in _OVERVIEW_SUMMARY_FIELDS}
    models = []
    for src in sources:
        u_rows = u_map[src]['rows']
        u_ts = u_map[src]['ts']
        if len(u_rows) < 2:
            continue
        u_idx = bisect_left(u_ts, cutoff_ts)
        if len(u_rows) - u_idx < 2:
            if source is not None:
                return {'overview': None, 'models': []}
            continue
        first, last = u_rows[u_idx], u_rows[-1]
        for f in _OVERVIEW_SUMMARY_FIELDS:
            overview[f] += max(0, last[f] - first[f])
        models.extend(_source_window_models(
            conn, src, db_file, first['cycle_ts'], last['cycle_ts'], tag_source=(source is None),
        ))
    models.sort(key=lambda m: (m['input_tokens'] + m['output_tokens']), reverse=True)
    return {'overview': overview, 'models': models}


def history(conn: sqlite3.Connection, source: str = None, with_models: bool = True,
            start_ts: int = None, max_points: int = 0) -> list:
    if source is not None:
        rows = _derived_source_history(
            conn, source, with_models=with_models, start_ts=start_ts, max_points=max_points
        )
        if with_models and max_points and max_points > 0:
            rows = downsample_history(rows, max_points=max_points, floor_ts=start_ts)
        return rows

    # Aggregated view: derive each source, forward-fill cumulative totals
    # across the union of cycles (a source that skipped a cycle hasn't lost
    # usage, so its total carries forward rather than dipping to zero), then
    # sum. Deltas only count cycles where the source actually reported.
    from source_registry import get_all_names
    db_file = _db_file_for_conn(conn)
    per_source = {}
    last_totals = {}
    for src in get_all_names():
        if not with_models and start_ts is not None:
            u_series = _get_usage_series(conn, src, db_file=db_file)
            all_rows = u_series['rows']
            if not all_rows:
                continue
            idx = bisect_left(u_series['ts'], start_ts)
            rows = [dict(r) for r in all_rows[idx:]]
            init_tot = {f: all_rows[idx - 1][f] for f in _USAGE_FIELDS} if idx > 0 else {f: 0 for f in _USAGE_FIELDS}
            if rows:
                per_source[src] = {r['cycle_ts']: r for r in rows}
                last_totals[src] = init_tot
            elif idx > 0:
                per_source[src] = {}
                last_totals[src] = init_tot
        else:
            rows = _derived_source_history(conn, src, with_models=with_models, start_ts=start_ts, db_file=db_file)
            if rows:
                per_source[src] = {r['cycle_ts']: r for r in rows}
                last_totals[src] = {f: 0 for f in _USAGE_FIELDS}

    all_cycles = sorted({cts for rows in per_source.values() for cts in rows})
    out = []
    for cts in all_cycles:
        agg = {f: 0 for f in _USAGE_FIELDS}
        agg_delta = {f: 0 for f in _USAGE_FIELDS}
        for src, rows in per_source.items():
            row = rows.get(cts)
            if row:
                last_totals[src] = {f: row[f] for f in _USAGE_FIELDS}
                for f in _USAGE_FIELDS:
                    agg_delta[f] += row[f'delta_{f}']
            for f in _USAGE_FIELDS:
                agg[f] += last_totals[src][f]
        entry = {
            'cycle_ts': cts,
            'timestamp': datetime.fromtimestamp(cts, tz=timezone.utc).strftime('%Y-%m-%d %H:%M:%S'),
        }
        entry.update(agg)
        entry.update({f'delta_{f}': agg_delta[f] for f in _USAGE_FIELDS})
        if with_models:
            models_map = {}
            for src, rows in per_source.items():
                row = rows.get(cts)
                if row and 'models' in row:
                    for m in row['models']:
                        name = m['model_name']
                        if name not in models_map:
                            models_map[name] = {
                                'model_name': name,
                                'messages': 0,
                                'input_tokens': 0,
                                'output_tokens': 0,
                                'cache_read': 0,
                                'cache_write': 0,
                                'cost': 0.0,
                            }
                        for f in _MODEL_FIELDS:
                            models_map[name][f] += (m.get(f) or 0)
                        models_map[name]['cost'] += (m.get('cost') or 0.0)
            entry['models'] = sorted(models_map.values(), key=lambda m: m['input_tokens'], reverse=True)
        out.append(entry)
    return out


def latest_usage(conn: sqlite3.Connection, source: str = None, cycle_ts: int = None, include_model_deltas: bool = False) -> dict:
    if source is not None:
        sources = [source]
    else:
        from source_registry import get_all_names
        sources = get_all_names()

    db_file = _db_file_for_conn(conn) if cycle_ts is None else None
    result = {}
    for src in sources:
        if cycle_ts is None:
            row = _latest_source_row(conn, src, db_file=db_file)
        else:
            # Historical lookup: needs that cycle's derived row, so no
            # shortcut past the full materialization.
            rows = [r for r in _derived_source_history(conn, src)
                    if r['cycle_ts'] == cycle_ts]
            row = rows[-1] if rows else None
        if row is None:
            continue
        # Cached rows are shared across calls; hand out a copy so callers
        # (including the model_deltas augmentation below) never mutate them.
        row = dict(row)
        if include_model_deltas:
            # Per-model change during the latest cycle — already computed by
            # the derivation as delta_* on each model row.
            row['model_deltas'] = [
                {
                    'model_name': m['model_name'],
                    'messages': m['delta_messages'],
                    'input_tokens': m['delta_input_tokens'],
                    'output_tokens': m['delta_output_tokens'],
                    'cost': m.get('delta_cost', 0.0),
                }
                for m in row.get('models', [])
            ]
        result[src] = row
    return result


# --- Quota ---

def _do_insert_quota(conn, source, cycle_ts, data, plan=None,
                     ok: bool = True, error: str | None = None, duration_ms: float = 0.0):
    ts_str = datetime.fromtimestamp(cycle_ts, tz=timezone.utc).strftime('%Y-%m-%d %H:%M:%S')

    # `_plan` is a scalar sitting next to the nested limit groups, so the loop
    # below skips it (it is not a dict). Record it separately, or the plan a
    # source reports would only ever survive until the next restart.
    if plan is None and isinstance(data, dict):
        plan = data.get('_plan')
    if plan:
        conn.execute(
            "INSERT OR REPLACE INTO quota_plans (source, cycle_ts, timestamp, plan)"
            " VALUES (?, ?, ?, ?)",
            (source, cycle_ts, ts_str, str(plan))
        )

    if isinstance(data, dict):
        for key, val in data.items():
            # Underscore-prefixed keys are metadata (`_plan`, and the
            # freshness envelope the API adds), never quota groups.
            if isinstance(key, str) and key.startswith('_'):
                continue
            if not isinstance(val, dict):
                continue
            for subkey, subval in val.items():
                if isinstance(subval, dict):
                    has_deep_nesting = any(isinstance(leaf, dict) for leaf in subval.values())
                    if has_deep_nesting:
                        for limit_type, info in subval.items():
                            if isinstance(info, dict):
                                group = f"{key}.{subkey}" if key else subkey
                                _save_quota_row(conn, ts_str, source, cycle_ts, group, limit_type, info)
                    else:
                        _save_quota_row(conn, ts_str, source, cycle_ts, key, subkey, subval)
    elif isinstance(data, list):
        for r in data:
            if not isinstance(r, dict):
                continue
            _save_quota_row(conn, ts_str, source, cycle_ts,
                            r.get('model_group'), r.get('limit_type'), r)

    # Same invariant as _do_insert_usage: pair every quota write with a
    # collection_status row at the data layer, not by caller discipline.
    conn.execute('''
        INSERT OR REPLACE INTO collection_status (source, kind, cycle_ts, timestamp, ok, error, duration_ms)
        VALUES (?, 'quota', ?, ?, ?, ?, ?)
    ''', (source, cycle_ts, ts_str, 1 if ok else 0, error, duration_ms))

    conn.commit()


def _clean_int(value):
    """Non-negative integer, or None when the value is missing/unusable.

    A quota row with a nonsensical duration is stored as NULL rather than a
    bogus number: the UI can say "unknown" honestly, but it cannot un-invent a
    countdown that never existed.
    """
    if value is None:
        return None
    try:
        num = int(value)
    except (TypeError, ValueError):
        return None
    return num if num >= 0 else None


def _save_quota_row(conn, ts_str, source, cycle_ts, group_name, limit_type, info):
    used = info.get('used', 0.0)
    total = info.get('total', 0.0)
    remaining_pct = info.get('remaining_pct', 0.0)
    refreshes_in = info.get('refreshes_in_seconds', info.get('refreshes_in', 0))
    reset_at = _clean_int(info.get('reset_at'))
    window_minutes = _clean_int(info.get('window_minutes'))
    limit_label = info.get('limit_label') or None

    conn.execute('''
        INSERT OR REPLACE INTO quota_snapshots (
            timestamp, source, cycle_ts, model_group, limit_type,
            used, total, remaining_pct, refreshes_in_seconds,
            reset_at, window_minutes, limit_label
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    ''', (
        ts_str, source, cycle_ts, group_name, limit_type,
        used, total, remaining_pct, refreshes_in,
        reset_at, window_minutes, limit_label
    ))


def latest_quota(conn: sqlite3.Connection, source: str = None) -> dict:
    cursor = conn.cursor()
    if source is not None:
        sources = [source]
    else:
        from source_registry import get_all_names
        sources = get_all_names()
    if not sources:
        return {}

    result = {}
    snap_cycles = {}
    marks = ','.join('?' * len(sources))
    cursor.execute(f"""
        SELECT s.*
        FROM quota_snapshots s
        JOIN (
            SELECT source, MAX(cycle_ts) AS max_ts
            FROM quota_snapshots
            WHERE source IN ({marks})
            GROUP BY source
        ) latest ON s.source = latest.source AND s.cycle_ts = latest.max_ts
        ORDER BY s.source, s.model_group, s.limit_type
    """, tuple(sources))
    for r in cursor.fetchall():
        src = r['source']
        snap_cycles[src] = r['cycle_ts']
        result.setdefault(src, {}).setdefault(r['model_group'], {})[r['limit_type']] = dict(r)

    # Fetch each source's newest plan at or before its snapshot cycle (or newest
    # overall when no limit rows exist) in one index-backed roundtrip.
    plan_parts = []
    plan_params = []
    for src in sources:
        cts = snap_cycles.get(src)
        if cts is not None:
            plan_parts.append(
                "SELECT source, plan FROM ("
                "SELECT source, plan FROM quota_plans "
                "WHERE source=? AND cycle_ts<=? ORDER BY cycle_ts DESC LIMIT 1)"
            )
            plan_params.extend((src, cts))
        else:
            plan_parts.append(
                "SELECT source, plan FROM ("
                "SELECT source, plan FROM quota_plans "
                "WHERE source=? ORDER BY cycle_ts DESC LIMIT 1)"
            )
            plan_params.append(src)
    cursor.execute(" UNION ALL ".join(plan_parts), tuple(plan_params))
    for prow in cursor.fetchall():
        if prow['plan']:
            result.setdefault(prow['source'], {})['_plan'] = prow['plan']

    return result


# --- Maintenance ---

def metrics(conn: sqlite3.Connection) -> dict:
    cursor = conn.cursor()

    # "Newest two rows for this source" (the old approach) silently assumed
    # those two rows are one 'usage' and one 'quota' row. Two consecutive
    # same-kind rows make the other kind vanish from the report, so group by
    # (source, kind) instead. Two grouped-aggregate queries plus one row
    # fetch by id keeps this index-friendly rather than a full-table walk.
    cursor.execute("SELECT source, kind, MAX(id) AS newest_id FROM collection_status GROUP BY source, kind")
    newest_id_by_key = {(r['source'], r['kind']): r['newest_id'] for r in cursor.fetchall()}

    # Newest *successful* attempt per (source, kind), tracked separately from
    # the newest attempt overall: after a run of failures, last_success_at
    # must still be the time of the last real success, not None.
    cursor.execute(
        "SELECT source, kind, MAX(id) AS success_id FROM collection_status WHERE ok=1 GROUP BY source, kind")
    success_id_by_key = {(r['source'], r['kind']): r['success_id'] for r in cursor.fetchall()}

    wanted_ids = set(newest_id_by_key.values()) | set(success_id_by_key.values())
    rows_by_id = {}
    if wanted_ids:
        placeholders = ','.join('?' * len(wanted_ids))
        cursor.execute(
            f"SELECT id, timestamp, ok, error, duration_ms FROM collection_status WHERE id IN ({placeholders})",
            tuple(wanted_ids)
        )
        rows_by_id = {r['id']: r for r in cursor.fetchall()}

    per_source = {}
    for (src, kind), newest_id in newest_id_by_key.items():
        newest_row = rows_by_id[newest_id]
        success_id = success_id_by_key.get((src, kind))
        per_source.setdefault(src, {})[kind] = {
            'last_success_at': rows_by_id[success_id]['timestamp'] if success_id else None,
            'last_error': None if newest_row['ok'] else newest_row['error'],
            'last_duration_ms': newest_row['duration_ms'],
        }

    cursor.execute("SELECT COUNT(*) AS cnt FROM usage_history")
    total_polls = cursor.fetchone()['cnt']

    try:
        cursor.execute("PRAGMA database_list")
        db_list_row = cursor.fetchone()
        db_file = db_list_row[2] if db_list_row and len(db_list_row) > 2 else None
        db_size_bytes = os.path.getsize(db_file) if db_file and os.path.exists(db_file) else 0
    except OSError:
        db_size_bytes = 0

    return {
        'per_source': per_source,
        'total_polls': total_polls,
        'db_size_bytes': db_size_bytes,
    }


def prune(conn: sqlite3.Connection, retention_days: int) -> None:
    """Delete rows older than the retention window, but keep the newest
    pre-cutoff observation per source as an anchor: the first retained
    cycle's delta is still computed against a real prior reading instead of
    counting as a first observation (delta 0). Derived totals therefore mean
    "cumulative over the retention window"."""
    cutoff_time = datetime.now(timezone.utc) - timedelta(days=retention_days)
    cutoff_ts = int(cutoff_time.timestamp())

    c_uh = conn.execute('''
        DELETE FROM usage_history WHERE cycle_ts < :cut AND cycle_ts <> (
            SELECT MAX(cycle_ts) FROM usage_history AS h
            WHERE h.source = usage_history.source AND h.cycle_ts < :cut
        )
    ''', {'cut': cutoff_ts})
    c_mu = conn.execute('''
        DELETE FROM model_usage WHERE cycle_ts < :cut AND cycle_ts <> (
            SELECT MAX(cycle_ts) FROM model_usage AS m
            WHERE m.source = model_usage.source
              AND m.model_name = model_usage.model_name
              AND m.cycle_ts < :cut
        )
    ''', {'cut': cutoff_ts})
    conn.execute('''
        DELETE FROM quota_plans WHERE cycle_ts < :cut AND cycle_ts <> (
            SELECT MAX(cycle_ts) FROM quota_plans AS p
            WHERE p.source = quota_plans.source AND p.cycle_ts < :cut
        )
    ''', {'cut': cutoff_ts})
    conn.execute("DELETE FROM quota_snapshots WHERE cycle_ts < ?", (cutoff_ts,))
    conn.execute("DELETE FROM collection_status WHERE cycle_ts < ?", (cutoff_ts,))

    conn.commit()
    if (c_uh.rowcount or 0) > 0 or (c_mu.rowcount or 0) > 0:
        clear_caches()
    conn.execute("PRAGMA optimize")


def get_source_state(conn: sqlite3.Connection, source: str) -> dict | None:
    cursor = conn.cursor()
    key = 'agy_conv_states' if source == 'agy' else f'source_state_{source}'
    cursor.execute("SELECT value FROM meta WHERE key=?", (key,))
    row = cursor.fetchone()
    if row and row['value']:
        try:
            return json.loads(row['value'])
        except Exception:
            return None
    return None


def set_source_state(conn: sqlite3.Connection, source: str, state: dict) -> None:
    key = 'agy_conv_states' if source == 'agy' else f'source_state_{source}'
    conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (key, json.dumps(state)))
    conn.commit()
