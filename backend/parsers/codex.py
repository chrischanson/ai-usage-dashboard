"""
Parser for OpenAI Codex CLI usage data.
Reads session threads from Codex's SQLite state DB and extracts exact
input / cached-input / output token splits and turn counts from each
thread's append-only rollout JSONL transcript when present.
"""
from contextlib import closing
import glob
import json
import os
import re
import sqlite3
import time

from .base import Parser, ParserResult, ModelUsage, SourceUnavailable
from pricing import estimate_codex_cost


def _add_model_usage(per_model: dict[str, dict], model_name: str,
                     messages: int = 0, input_tokens: int = 0,
                     output_tokens: int = 0, cache_read: int = 0,
                     cache_write: int = 0) -> None:
    dst = per_model.setdefault(model_name, {
        'messages': 0, 'input_tokens': 0, 'output_tokens': 0,
        'cache_read': 0, 'cache_write': 0,
    })
    dst['messages'] += messages
    dst['input_tokens'] += input_tokens
    dst['output_tokens'] += output_tokens
    dst['cache_read'] += cache_read
    dst['cache_write'] += cache_write

CODEX_STATE_PATTERN = os.path.expanduser('~/.codex/state_*.sqlite')
CODEX_LOGS_PATTERN = os.path.expanduser('~/.codex/logs_*.sqlite')
# Last-known-good fallbacks when no versioned DB exists yet (first run).
CODEX_STATE_DB = os.path.expanduser('~/.codex/state_5.sqlite')
CODEX_LOGS_DB = os.path.expanduser('~/.codex/logs_2.sqlite')

# Per-cycle cache shared with codex_quota._get_token_stats so one poll
# cycle reads state_*.sqlite once instead of twice (usage + quota).
_THREAD_STATS_CACHE: tuple = (0.0, '', None)
_THREAD_STATS_TTL = 660

# Incremental rollout transcript cache:
# rollout_path -> {
#   'ino': int, 'offset': int, 'mtime': float,
#   'current_model': str | None, 'last_totals': dict, 'by_model': dict
# }
_ROLLOUT_CACHE: dict[str, dict] = {}

_DB_VERSION_RE = re.compile(r'_(\d+)\.sqlite$')


def _version_sort_key(path: str) -> tuple[int, str]:
    m = _DB_VERSION_RE.search(os.path.basename(path))
    return (int(m.group(1)) if m else -1, path)


def resolve_state_db(explicit: str | None = None) -> str:
    """Newest state_*.sqlite, honouring an explicit override (tests/config)."""
    if explicit and explicit not in (CODEX_STATE_DB, CODEX_LOGS_DB):
        return explicit
    candidates = sorted(glob.glob(CODEX_STATE_PATTERN), key=_version_sort_key, reverse=True)
    for path in candidates:
        if os.path.isfile(path):
            return path
    if explicit and os.path.isfile(explicit):
        return explicit
    return explicit or CODEX_STATE_DB


def resolve_logs_db(explicit: str | None = None) -> str:
    if explicit and explicit not in (CODEX_STATE_DB, CODEX_LOGS_DB):
        return explicit
    candidates = sorted(glob.glob(CODEX_LOGS_PATTERN), key=_version_sort_key, reverse=True)
    for path in candidates:
        if os.path.isfile(path):
            return path
    if explicit and os.path.isfile(explicit):
        return explicit
    return explicit or CODEX_LOGS_DB


def get_thread_stats(state_db: str | None = None):
    """Single-query thread totals, cached per DB path for one poll cycle.

    Returns (rows, total_sessions, total_tokens) where rows is
    [(model, sessions, tokens), ...] ordered by tokens DESC.
    Raises SourceUnavailable when the DB is missing/unreadable/empty.
    """
    global _THREAD_STATS_CACHE
    db_path = resolve_state_db(state_db)
    now = time.time()
    ts, cached_path, cached = _THREAD_STATS_CACHE
    if cached is not None and cached_path == db_path and (now - ts) < _THREAD_STATS_TTL:
        return cached

    if not os.path.isfile(db_path):
        raise SourceUnavailable(f"Codex state DB not found at {db_path}")

    try:
        with closing(sqlite3.connect(f'file:{db_path}?mode=ro', uri=True)) as conn:
            rows = conn.execute('''
                SELECT model, COUNT(*) as sessions,
                       COALESCE(SUM(tokens_used), 0) as total_tokens
                FROM threads
                WHERE tokens_used > 0
                GROUP BY model
                ORDER BY total_tokens DESC
            ''').fetchall()
    except Exception as e:
        raise SourceUnavailable(f"Failed to read Codex state DB: {e}")

    if not rows:
        raise SourceUnavailable("No Codex usage data found")

    total_sessions = sum(r[1] for r in rows)
    total_tokens = sum(r[2] for r in rows)
    result = (rows, total_sessions, total_tokens)
    _THREAD_STATS_CACHE = (now, db_path, result)
    return result


def _parse_rollout_incremental(path: str, fallback_model: str) -> dict | None:
    """Incrementally parse a Codex rollout JSONL file using byte-offset seeking.

    Returns per-model dict: {model: {messages, input_tokens, output_tokens, cache_read, cache_write}}
    and total_tokens, or None if the file cannot be read or contains no token_count events.
    """
    try:
        st = os.stat(path)
    except OSError:
        _ROLLOUT_CACHE.pop(path, None)
        return None

    entry = _ROLLOUT_CACHE.get(path)
    if (entry is not None
            and entry['ino'] == st.st_ino
            and entry['offset'] == st.st_size
            and entry['mtime'] == st.st_mtime):
        return entry if entry['total_tokens'] > 0 else None

    if entry is None or entry['ino'] != st.st_ino or st.st_size < entry['offset']:
        entry = {
            'ino': st.st_ino,
            'offset': 0,
            'mtime': st.st_mtime,
            'current_model': fallback_model or 'unknown',
            'last_totals': {
                'input_tokens': 0,
                'cached_input_tokens': 0,
                'cache_write_input_tokens': 0,
                'output_tokens': 0,
                'total_tokens': 0,
            },
            'by_model': {},
            'total_tokens': 0,
        }

    try:
        with open(path, 'rb') as f:
            f.seek(entry['offset'])
            chunk = f.read()
    except OSError:
        return entry if entry['total_tokens'] > 0 else None

    if not chunk:
        entry['mtime'] = st.st_mtime
        _ROLLOUT_CACHE[path] = entry
        return entry if entry['total_tokens'] > 0 else None

    # Only advance offset up to the last complete newline so a partial write
    # mid-append is re-read cleanly on the next poll cycle.
    last_nl = chunk.rfind(b'\n')
    if last_nl == -1:
        return entry if entry['total_tokens'] > 0 else None
    complete = chunk[:last_nl + 1]
    entry['offset'] += len(complete)
    entry['mtime'] = st.st_mtime

    cur_model = entry['current_model'] or fallback_model or 'unknown'
    prev = entry['last_totals']
    by_model = entry['by_model']

    for raw_line in complete.splitlines():
        if b'"turn_context"' not in raw_line and b'"token_count"' not in raw_line:
            continue
        try:
            obj = json.loads(raw_line)
        except ValueError:
            continue
        typ = obj.get('type')
        payload = obj.get('payload')
        if not isinstance(payload, dict):
            continue
        if typ == 'turn_context':
            m = payload.get('model')
            if isinstance(m, str) and m.strip():
                cur_model = m.strip()
        elif typ == 'event_msg' and payload.get('type') == 'token_count':
            info = payload.get('info')
            if not isinstance(info, dict):
                continue
            tot = info.get('total_token_usage')
            if not isinstance(tot, dict):
                continue
            new_in = int(tot.get('input_tokens') or 0)
            new_cached = int(tot.get('cached_input_tokens') or 0)
            new_cw = int(tot.get('cache_write_input_tokens') or 0)
            new_out = int(tot.get('output_tokens') or 0)
            new_tot = int(tot.get('total_tokens') or (new_in + new_out))

            d_in_all = max(0, new_in - prev['input_tokens'])
            d_cached = max(0, new_cached - prev['cached_input_tokens'])
            d_cw = max(0, new_cw - prev['cache_write_input_tokens'])
            d_out = max(0, new_out - prev['output_tokens'])

            if d_in_all == 0 and d_out == 0 and d_cw == 0:
                continue

            prev['input_tokens'] = max(prev['input_tokens'], new_in)
            prev['cached_input_tokens'] = max(prev['cached_input_tokens'], new_cached)
            prev['cache_write_input_tokens'] = max(prev['cache_write_input_tokens'], new_cw)
            prev['output_tokens'] = max(prev['output_tokens'], new_out)
            prev['total_tokens'] = max(prev['total_tokens'], new_tot)

            # OpenAI's input_tokens includes cached_input_tokens; separate them so
            # input_tokens + cache_read + output_tokens == total_tokens with no overlap.
            d_uncached_in = max(0, d_in_all - d_cached)
            m_key = cur_model or fallback_model or 'unknown'
            bucket = by_model.setdefault(m_key, {
                'messages': 0,
                'input_tokens': 0,
                'output_tokens': 0,
                'cache_read': 0,
                'cache_write': 0,
            })
            bucket['messages'] += 1
            bucket['input_tokens'] += d_uncached_in
            bucket['output_tokens'] += d_out
            bucket['cache_read'] += d_cached
            bucket['cache_write'] += d_cw

    entry['current_model'] = cur_model
    entry['total_tokens'] = prev['total_tokens']
    _ROLLOUT_CACHE[path] = entry
    return entry if entry['total_tokens'] > 0 else None


class CodexParser(Parser):
    def __init__(self, state_db: str = None, logs_db: str = None):
        self.state_db = resolve_state_db(state_db)
        self.logs_db = resolve_logs_db(logs_db)

    def parse(self) -> ParserResult:
        if not os.path.isfile(self.state_db):
            raise SourceUnavailable(f"Codex state DB not found at {self.state_db}")

        try:
            with closing(sqlite3.connect(f'file:{self.state_db}?mode=ro', uri=True)) as conn:
                cols = {r[1] for r in conn.execute("PRAGMA table_info(threads)").fetchall()}
                has_rollout_col = 'rollout_path' in cols
                if has_rollout_col:
                    thread_rows = conn.execute('''
                        SELECT model, COALESCE(tokens_used, 0) AS tokens_used, rollout_path
                        FROM threads
                        WHERE tokens_used > 0
                    ''').fetchall()
                else:
                    thread_rows = None
        except Exception as e:
            raise SourceUnavailable(f"Failed to read Codex state DB: {e}")

        # Legacy/test schema without rollout_path column: delegate to get_thread_stats.
        if not has_rollout_col:
            rows, total_sessions, total_tokens = get_thread_stats(self.state_db)
            return ParserResult(
                sessions=total_sessions,
                messages=total_sessions,
                input_tokens=total_tokens,
                output_tokens=0,
                cache_read=0,
                cache_write=0,
                models=[
                    ModelUsage(
                        model_name=model,
                        messages=sessions,
                        input_tokens=tokens,
                        output_tokens=0,
                        cache_read=0,
                        cache_write=0,
                        cost=estimate_codex_cost(model, tokens, 0),
                    )
                    for model, sessions, tokens in rows
                ],
            )

        if not thread_rows:
            raise SourceUnavailable("No Codex usage data found")

        # Populate _THREAD_STATS_CACHE from thread_rows so codex_quota._get_token_stats()
        # does not re-open state_*.sqlite later in the same poll cycle.
        by_db_model: dict[str, list[int]] = {}
        total_db_tokens = 0
        for db_m, db_tok, _ in thread_rows:
            entry = by_db_model.setdefault(db_m, [0, 0])
            entry[0] += 1
            entry[1] += db_tok
            total_db_tokens += db_tok
        grouped_stats = sorted(
            ((m, cnt, toks) for m, (cnt, toks) in by_db_model.items()),
            key=lambda r: -r[2],
        )
        global _THREAD_STATS_CACHE
        _THREAD_STATS_CACHE = (
            time.time(), resolve_state_db(self.state_db),
            (grouped_stats, len(thread_rows), total_db_tokens),
        )

        live_paths = set()
        per_model: dict[str, dict] = {}
        total_sessions = len(thread_rows)

        for db_model, db_tokens, rollout_path in thread_rows:
            fallback_model = db_model or 'unknown'
            parsed = None
            if rollout_path and isinstance(rollout_path, str):
                live_paths.add(rollout_path)
                parsed = _parse_rollout_incremental(rollout_path, fallback_model)

            if parsed and parsed['by_model']:
                for m_name, m_vals in parsed['by_model'].items():
                    _add_model_usage(
                        per_model, m_name, m_vals['messages'],
                        m_vals['input_tokens'], m_vals['output_tokens'],
                        m_vals['cache_read'], m_vals['cache_write'],
                    )
                # Reconcile any unlogged remainder if state DB counter exceeds rollout sum
                unaccounted = db_tokens - parsed['total_tokens']
                if unaccounted > 0:
                    _add_model_usage(per_model, fallback_model, input_tokens=unaccounted)
            else:
                _add_model_usage(per_model, fallback_model, messages=1, input_tokens=db_tokens)

        # Evict deleted rollout files from cache so memory stays bounded.
        for cached_p in set(_ROLLOUT_CACHE) - live_paths:
            _ROLLOUT_CACHE.pop(cached_p, None)

        models = [
            ModelUsage(
                model_name=m_name,
                messages=vals['messages'],
                input_tokens=vals['input_tokens'],
                output_tokens=vals['output_tokens'],
                cache_read=vals['cache_read'],
                cache_write=vals['cache_write'],
                cost=estimate_codex_cost(
                    m_name, vals['input_tokens'], vals['output_tokens'],
                    vals['cache_read'], vals['cache_write'],
                ),
            )
            for m_name, vals in sorted(
                per_model.items(),
                key=lambda kv: -(kv[1]['input_tokens'] + kv[1]['output_tokens'] + kv[1]['cache_read']),
            )
        ]

        return ParserResult(
            sessions=total_sessions,
            messages=sum(m.messages for m in models),
            input_tokens=sum(m.input_tokens for m in models),
            output_tokens=sum(m.output_tokens for m in models),
            cache_read=sum(m.cache_read for m in models),
            cache_write=sum(m.cache_write for m in models),
            models=models,
        )
