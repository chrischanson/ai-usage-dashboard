"""
Parser for Antigravity (agy) IDE & CLI usage data.
Reads conversation SQLite databases across Antigravity CLI, IDE, and desktop
directories, using incremental gen_metadata rowid/idx watermarks so growing
active sessions only parse newly appended turns.
"""
import glob
import os
import sqlite3
import time
import unicodedata

from .base import Parser, ParserResult, ModelUsage, SourceUnavailable

AGY_CONV_DIR = os.path.expanduser('~/.gemini/antigravity-cli/conversations')
AGY_IDE_CONV_DIR = os.path.expanduser('~/.gemini/antigravity-ide/conversations')
AGY_APP_CONV_DIR = os.path.expanduser('~/.gemini/antigravity/conversations')

_MODEL_KEYWORDS = ['gemini', 'claude', 'flash', 'pro', 'sonnet', 'opus',
                   'gpt', 'ultra', 'haiku', 'mistral', 'llama']

# Module-level cache keyed by configured dirs tuple -> {db_path: (fingerprint, usage_or_None)}
_DB_CACHE: dict = {}

# Per-database incremental row watermark cache:
# db_path -> {
#   'ino': int, 'max_rowid': int, 'max_idx': int, 'count': int,
#   'last_model': str | None, 'per_model': dict,
#   'totals': [messages, input_tokens, output_tokens, cache_read]
# }
_ROW_WATERMARK_CACHE: dict[str, dict] = {}


def _sidecar_fingerprint(path: str):
    try:
        st = os.stat(path)
        return (st.st_mtime, st.st_size)
    except OSError:
        return None


def _db_fingerprint(db_path: str):
    """(mtime, size) of the main file plus its -wal/-shm sidecars."""
    try:
        st = os.stat(db_path)
    except OSError:
        return None
    return (
        (st.st_mtime, st.st_size),
        _sidecar_fingerprint(db_path + '-wal'),
        _sidecar_fingerprint(db_path + '-shm'),
    )


def normalize_model_name(name: str) -> str:
    if not name or not isinstance(name, str):
        return 'Claude 3.5 Sonnet'
    s = name.strip()
    sl = s.lower()

    if sl.startswith(('used_', 'use_', 'enable-', 'disable-')) or sl in ('used_claude', 'used_non_gemini_model', 'unknown'):
        if '3.7' in sl or '3_7' in sl:
            return 'Claude 3.7 Sonnet'
        if 'opus' in sl:
            return 'Claude 3 Opus'
        if 'haiku' in sl:
            return 'Claude 3 Haiku'
        if 'gemini' in sl:
            if 'pro' in sl:
                return 'Gemini 1.5 Pro'
            return 'Gemini 2.5 Flash'
        return 'Claude 3.5 Sonnet'

    return s


def _accumulate_turn_rows(by_idx: dict, per_model: dict, totals: list, last_model: str | None) -> str | None:
    """Fold decoded gen_metadata blobs (ordered by idx) into per_model and totals."""
    for idx in sorted(by_idx):
        f = AgyParser._scan_fields(by_idx[idx])
        t_in = max(f['1.4.2']) if f.get('1.4.2') else 0
        t_out = max(f['1.4.3']) if f.get('1.4.3') else 0
        t_cr = max(f['1.4.5']) if f.get('1.4.5') else 0

        extracted = AgyParser._extract_model_name(f)
        if extracted:
            last_model = extracted

        if t_in == 0 and t_out == 0:
            continue

        m_name = extracted or last_model or 'unknown'
        bucket = per_model.get(m_name)
        if bucket is None:
            bucket = {'messages': 0, 'input_tokens': 0, 'output_tokens': 0, 'cache_read': 0}
            per_model[m_name] = bucket
        bucket['messages'] += 1
        bucket['input_tokens'] += t_in
        bucket['output_tokens'] += t_out
        bucket['cache_read'] += t_cr

        totals[0] += 1
        totals[1] += t_in
        totals[2] += t_out
        totals[3] += t_cr
    return last_model


def _is_telemetry_tag(val: str) -> bool:
    vl = val.lower()
    return vl.startswith(('used_', 'use_', 'enable-', 'disable-')) or 'used_claude' in vl or 'used_non_gemini' in vl


def _add_agy_model(dst_map: dict, model: str, m_data: dict) -> None:
    dst = dst_map.setdefault(model, {
        'messages': 0, 'input_tokens': 0, 'output_tokens': 0, 'cache_read': 0,
    })
    dst['messages'] += m_data['messages']
    dst['input_tokens'] += m_data['input_tokens']
    dst['output_tokens'] += m_data['output_tokens']
    dst['cache_read'] += m_data['cache_read']


def _build_parser_result(sessions: int, model_totals: dict, state: dict | None = None) -> ParserResult:
    total_messages = total_input = total_output = total_cache = 0
    models = []
    for model, data in sorted(model_totals.items(), key=lambda x: -x[1]['input_tokens']):
        msgs = data['messages']
        inp = data['input_tokens']
        out = data['output_tokens']
        cr = data['cache_read']
        total_messages += msgs
        total_input += inp
        total_output += out
        total_cache += cr
        models.append(ModelUsage(
            model_name=model,
            messages=msgs,
            input_tokens=inp,
            output_tokens=out,
            cache_read=cr,
            cache_write=0,
            cost=0.0,
        ))
    res = ParserResult(
        sessions=sessions,
        messages=total_messages,
        input_tokens=total_input,
        output_tokens=total_output,
        cache_read=total_cache,
        cache_write=0,
        models=models,
    )
    if state is not None:
        res.state = state
    return res


class AgyParser(Parser):
    def __init__(self, conv_dir: str = AGY_CONV_DIR, ide_conv_dir: str = AGY_IDE_CONV_DIR,
                 db_path: str = None, state: dict = None, app_conv_dir: str | None = None):
        self.conv_dir = conv_dir
        self.ide_conv_dir = ide_conv_dir
        if app_conv_dir is None:
            # Include ~/.gemini/antigravity/conversations in production defaults while
            # keeping custom temp-dir unit tests strictly isolated.
            app_conv_dir = AGY_APP_CONV_DIR if (conv_dir == AGY_CONV_DIR and ide_conv_dir == AGY_IDE_CONV_DIR) else ''
        self.app_conv_dir = app_conv_dir
        self.db_path = db_path
        self.state = state

    @staticmethod
    def _read_varint(data: bytes, pos: int):
        result, shift = 0, 0
        while pos < len(data):
            b = data[pos]
            pos += 1
            result |= (b & 0x7F) << shift
            if not (b & 0x80):
                break
            shift += 7
        return result, pos

    @staticmethod
    def _scan_fields(data: bytes, depth: int = 0, prefix: str = '') -> dict:
        pos, results = 0, {}
        while pos < len(data):
            try:
                tag, pos = AgyParser._read_varint(data, pos)
                field = tag >> 3
                wtype = tag & 0x7
                if field == 0 and wtype == 0:
                    break
                key = f'{prefix}{field}'
                if wtype == 0:
                    val, pos = AgyParser._read_varint(data, pos)
                    results.setdefault(key, []).append(val)
                elif wtype == 2:
                    length, pos = AgyParser._read_varint(data, pos)
                    payload = data[pos:pos + length]
                    pos += length
                    is_text = False
                    if length <= 256:
                        try:
                            text = payload.decode('utf-8')
                            # C-level printable check avoids per-char unicodedata lookups
                            if text.isprintable() or not any(
                                unicodedata.category(c).startswith('C') and c not in '\t\n\r'
                                for c in text
                            ):
                                results.setdefault(key, []).append(text)
                                is_text = True
                        except Exception:
                            pass

                    if not is_text and depth < 3 and (depth > 0 or field in (1, 3)):
                        sub = AgyParser._scan_fields(payload, depth + 1, prefix=f'{key}.')
                        for k, v in sub.items():
                            results.setdefault(k, []).extend(v)
                elif wtype == 1:
                    pos += 8
                elif wtype == 5:
                    pos += 4
                else:
                    break
            except Exception:
                break
        return results

    @staticmethod
    def _extract_model_name(fields: dict) -> str | None:
        for field_key in ('1.21', '1.19', '3.28'):
            for v in fields.get(field_key, []):
                if isinstance(v, str) and any(k in v.lower() for k in _MODEL_KEYWORDS) and '\n' not in v:
                    if not _is_telemetry_tag(v):
                        return normalize_model_name(v)

        candidates = [
            v for vals in fields.values() for v in vals
            if isinstance(v, str) and 3 <= len(v) < 60 and '\n' not in v
            and any(k in v.lower() for k in _MODEL_KEYWORDS)
        ]
        if candidates:
            clean_candidates = [c for c in candidates if not _is_telemetry_tag(c)]
            best = min(clean_candidates or candidates, key=len)
            return normalize_model_name(best)

        return None

    @staticmethod
    def _file_by_model(entry: dict) -> dict:
        by_model = entry.get('by_model')
        if isinstance(by_model, dict) and by_model:
            return by_model
        model = entry.get('model') or 'unknown'
        return {
            model: {
                'messages': entry.get('messages', 1),
                'input_tokens': entry.get('input_tokens', 0),
                'output_tokens': entry.get('output_tokens', 0),
                'cache_read': entry.get('cache_read', 0),
            }
        }

    @staticmethod
    def _extract_conv_usage(db_path: str) -> dict | None:
        """Read per-turn token counts and model attribution from one AGY .db,
        incrementally parsing only newly appended gen_metadata rows when possible."""
        try:
            st = os.stat(db_path)
        except OSError:
            _ROW_WATERMARK_CACHE.pop(db_path, None)
            return None

        prev = _ROW_WATERMARK_CACHE.get(db_path)
        rows = None
        incremental_ok = False
        new_count = 0
        new_max_rowid = 0
        new_max_idx = -1

        try:
            conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
            try:
                meta_row = conn.execute(
                    "SELECT COUNT(*), COALESCE(MAX(rowid), 0), COALESCE(MAX(idx), -1) FROM gen_metadata"
                ).fetchone()
                new_count, new_max_rowid, new_max_idx = meta_row[0], meta_row[1], meta_row[2]

                if (prev is not None
                        and prev['ino'] == st.st_ino
                        and prev['max_rowid'] > 0
                        and new_count >= prev['count']
                        and new_max_rowid >= prev['max_rowid']):
                    if new_max_rowid == prev['max_rowid'] and new_count == prev['count']:
                        totals = prev['totals']
                        if totals[1] == 0 and totals[2] == 0:
                            return None
                        return {
                            'messages': totals[0],
                            'input_tokens': totals[1],
                            'output_tokens': totals[2],
                            'cache_read': totals[3],
                            'model': prev['last_model'] or 'unknown',
                            'by_model': {k: dict(v) for k, v in prev['per_model'].items()},
                        }
                    min_new_idx = conn.execute(
                        "SELECT MIN(idx) FROM gen_metadata WHERE rowid > ?",
                        (prev['max_rowid'],),
                    ).fetchone()[0]
                    if min_new_idx is not None and min_new_idx > prev['max_idx']:
                        rows = conn.execute(
                            "SELECT idx, data FROM gen_metadata WHERE rowid > ? ORDER BY idx",
                            (prev['max_rowid'],),
                        ).fetchall()
                        incremental_ok = True

                if not incremental_ok:
                    rows = conn.execute("SELECT idx, data FROM gen_metadata ORDER BY idx").fetchall()
            except Exception:
                row = conn.execute("SELECT f FROM key_value WHERE k='conversation.state'").fetchone()
                if row and row[0]:
                    rows = [(0, row[0])]
                new_max_rowid = 0
            finally:
                conn.close()
        except Exception:
            return None

        if incremental_ok and prev is not None:
            per_model = {k: dict(v) for k, v in prev['per_model'].items()}
            totals = list(prev['totals'])
            last_model = prev['last_model']
        else:
            if not rows:
                return None
            per_model = {}
            totals = [0, 0, 0, 0]
            last_model = None

        by_idx = {}
        for idx, data in (rows or ()):
            if data:
                by_idx[idx] = data

        if by_idx:
            last_model = _accumulate_turn_rows(by_idx, per_model, totals, last_model)

        if new_max_rowid > 0:
            _ROW_WATERMARK_CACHE[db_path] = {
                'ino': st.st_ino,
                'max_rowid': new_max_rowid,
                'max_idx': new_max_idx,
                'count': new_count,
                'last_model': last_model,
                'per_model': {k: dict(v) for k, v in per_model.items()},
                'totals': list(totals),
            }

        if totals[1] == 0 and totals[2] == 0:
            return None

        return {
            'messages': totals[0],
            'input_tokens': totals[1],
            'output_tokens': totals[2],
            'cache_read': totals[3],
            'model': last_model or 'unknown',
            'by_model': per_model,
        }

    def parse(self, state: dict = None) -> ParserResult:
        candidate_dirs = [d for d in (self.conv_dir, self.ide_conv_dir, self.app_conv_dir) if d and os.path.isdir(d)]
        seen_dir_ids = set()
        unique_dirs = []
        for d in candidate_dirs:
            try:
                st = os.stat(d)
                dir_id = (st.st_dev, st.st_ino)
            except OSError:
                continue
            if dir_id not in seen_dir_ids:
                seen_dir_ids.add(dir_id)
                unique_dirs.append(d)

        # Deduplicate conversation DBs by basename if the same <uuid>.db appears
        # across CLI and desktop dirs (preferring the first/primary directory).
        db_files = []
        seen_basenames = set()
        for d in unique_dirs:
            for p in glob.glob(os.path.join(d, '*.db')):
                bn = os.path.basename(p)
                if bn not in seen_basenames:
                    seen_basenames.add(bn)
                    db_files.append(p)

        if not db_files:
            raise SourceUnavailable("No AGY conversation databases found")

        cache_key = (self.conv_dir, self.ide_conv_dir, self.app_conv_dir)
        db_cache = _DB_CACHE.setdefault(cache_key, {})

        for stale_path in set(db_cache) - set(db_files):
            del db_cache[stale_path]
            _ROW_WATERMARK_CACHE.pop(stale_path, None)

        for db_path in db_files:
            fingerprint = _db_fingerprint(db_path)
            cached = db_cache.get(db_path)
            if cached is not None and cached[0] == fingerprint:
                continue
            usage = self._extract_conv_usage(db_path)
            # Re-stat AFTER sqlite3 closes: opening a WAL-mode DB in mode=ro
            # touches its -shm sidecar mtime on close, which otherwise caused
            # the pre-open fingerprint to self-invalidate on the very next poll!
            post_fp = _db_fingerprint(db_path) or fingerprint
            db_cache[db_path] = (post_fp, usage)

        current_files = {}
        for path in db_files:
            usage = db_cache[path][1]
            if usage:
                current_files[path] = usage

        active_state = state if state is not None else self.state
        if active_state is None and self.db_path is None:
            model_totals = {}
            sessions = 0
            for usage in current_files.values():
                sessions += 1
                for model, m_data in self._file_by_model(usage).items():
                    _add_agy_model(model_totals, model, m_data)

            return _build_parser_result(sessions, model_totals)

        if active_state is None:
            files_with_seen = {}
            for path, usage in current_files.items():
                files_with_seen[path] = {
                    **usage,
                    'by_model': {k: dict(v) for k, v in self._file_by_model(usage).items()},
                    'seen': 1,
                }
            cum_models_init = {}
            for usage in current_files.values():
                for model, m_data in self._file_by_model(usage).items():
                    _add_agy_model(cum_models_init, model, m_data)
            active_state = {
                'schema': 3,
                'files': files_with_seen,
                'cumulative': {
                    'sessions': len(current_files),
                    'messages': sum(v['messages'] for v in cum_models_init.values()),
                    'input_tokens': sum(v['input_tokens'] for v in cum_models_init.values()),
                    'output_tokens': sum(v['output_tokens'] for v in cum_models_init.values()),
                    'cache_read': sum(v['cache_read'] for v in cum_models_init.values()),
                    'models': cum_models_init,
                }
            }

        prev_files = active_state.get('files', {})
        cum = active_state.get('cumulative', {})

        cur_schema = active_state.get('schema')
        if cur_schema not in (2, 3):
            for path, usage in current_files.items():
                if path in prev_files and usage.get('messages', 1) > 1:
                    seen_prev = prev_files[path].get('seen', 999999)
                    prev_files[path] = {
                        **usage,
                        'by_model': {k: dict(v) for k, v in self._file_by_model(usage).items()},
                        'seen': seen_prev,
                    }
            cur_schema = 2

        # Seamless v2 -> v3 state upgrade when adding ~/.gemini/antigravity/conversations:
        # pre-baseline historical (>1h old) files from the newly added app_conv_dir so
        # archival conversations don't spike today's Rate chart, while brand-new (<1h)
        # conversations still count normally.
        if cur_schema == 2:
            if self.app_conv_dir:
                now_s = time.time()
                app_prefix = os.path.abspath(self.app_conv_dir) + os.sep
                for path, usage in current_files.items():
                    if path not in prev_files and os.path.abspath(path).startswith(app_prefix):
                        try:
                            age_s = now_s - os.stat(path).st_mtime
                        except OSError:
                            age_s = 0
                        if age_s > 3600:
                            prev_files[path] = {
                                **usage,
                                'by_model': {k: dict(v) for k, v in self._file_by_model(usage).items()},
                                'seen': 2,
                            }
            active_state['schema'] = 3

        cum_models = cum.get('models', {})
        stale_keys = [k for k in cum_models if k.startswith(('used_', 'use_', 'enable-', 'disable-')) or 'used_claude' in k]
        stale_files = [f for f, v in prev_files.items() if v.get('model', '').startswith(('used_', 'use_', 'enable-', 'disable-')) or 'used_claude' in v.get('model', '')]
        if stale_keys or stale_files:
            for fval in prev_files.values():
                m = fval.get('model', '')
                if m.startswith(('used_', 'use_', 'enable-', 'disable-')) or 'used_claude' in m:
                    fval['model'] = 'Gemini 3.5 Flash (Low)'
            target = 'Gemini 3.5 Flash (Low)'
            for bad_key in stale_keys:
                dst = cum['models'].setdefault(target, {'messages': 0, 'input_tokens': 0, 'output_tokens': 0, 'cache_read': 0})
                for f in ('messages', 'input_tokens', 'output_tokens', 'cache_read'):
                    dst[f] += cum['models'][bad_key][f]
                del cum['models'][bad_key]

        for path, prev in prev_files.items():
            if path not in current_files:
                seen_count = prev.get('seen', 999999)
                if seen_count < 2:
                    prev_msgs = prev.get('messages', 1)
                    cum['sessions'] = max(0, cum['sessions'] - 1)
                    cum['messages'] = max(0, cum['messages'] - prev_msgs)
                    cum['input_tokens'] = max(0, cum['input_tokens'] - prev.get('input_tokens', 0))
                    cum['output_tokens'] = max(0, cum['output_tokens'] - prev.get('output_tokens', 0))
                    cum['cache_read'] = max(0, cum['cache_read'] - prev.get('cache_read', 0))

                    for model, pm in self._file_by_model(prev).items():
                        if model in cum['models']:
                            cum['models'][model]['messages'] = max(0, cum['models'][model]['messages'] - pm.get('messages', 1))
                            cum['models'][model]['input_tokens'] = max(0, cum['models'][model]['input_tokens'] - pm.get('input_tokens', 0))
                            cum['models'][model]['output_tokens'] = max(0, cum['models'][model]['output_tokens'] - pm.get('output_tokens', 0))
                            cum['models'][model]['cache_read'] = max(0, cum['models'][model]['cache_read'] - pm.get('cache_read', 0))

        delta_sessions = 0
        delta_messages = 0
        delta_input = 0
        delta_output = 0
        delta_cache = 0
        model_deltas = {}

        for path, usage in current_files.items():
            prev_entry = prev_files.get(path)
            if prev_entry is not None:
                # Fast skip when total messages & tokens for this file are unchanged
                if (prev_entry.get('messages') == usage['messages']
                        and prev_entry.get('input_tokens') == usage['input_tokens']
                        and prev_entry.get('output_tokens') == usage['output_tokens']
                        and prev_entry.get('cache_read') == usage['cache_read']):
                    continue
                prev_by_model = self._file_by_model(prev_entry)
            else:
                delta_sessions += 1
                prev_by_model = {}

            cur_by_model = self._file_by_model(usage)
            for model, cur_m in cur_by_model.items():
                prev_m = prev_by_model.get(model, {})
                dm = max(0, cur_m['messages'] - prev_m.get('messages', 0))
                di = max(0, cur_m['input_tokens'] - prev_m.get('input_tokens', 0))
                do = max(0, cur_m['output_tokens'] - prev_m.get('output_tokens', 0))
                dc = max(0, cur_m['cache_read'] - prev_m.get('cache_read', 0))

                if dm == 0 and di == 0 and do == 0 and dc == 0:
                    continue

                delta_messages += dm
                delta_input += di
                delta_output += do
                delta_cache += dc

                md = model_deltas.setdefault(model, {
                    'messages': 0, 'input_tokens': 0, 'output_tokens': 0, 'cache_read': 0
                })
                md['messages'] += dm
                md['input_tokens'] += di
                md['output_tokens'] += do
                md['cache_read'] += dc

        cum['sessions'] += delta_sessions
        cum['messages'] += delta_messages
        cum['input_tokens'] += delta_input
        cum['output_tokens'] += delta_output
        cum['cache_read'] += delta_cache

        for model, md in model_deltas.items():
            _add_agy_model(cum['models'], model, md)

        files_with_seen = {}
        for path, usage in current_files.items():
            prev_entry = prev_files.get(path)
            if (prev_entry is not None
                    and 'seen' in prev_entry
                    and 'by_model' in prev_entry
                    and prev_entry.get('messages') == usage['messages']
                    and prev_entry.get('input_tokens') == usage['input_tokens']
                    and prev_entry.get('output_tokens') == usage['output_tokens']):
                prev_entry['seen'] = prev_entry['seen'] + 1
                files_with_seen[path] = prev_entry
            else:
                files_with_seen[path] = {
                    **usage,
                    'by_model': {k: dict(v) for k, v in self._file_by_model(usage).items()},
                    'seen': (prev_entry['seen'] + 1) if (prev_entry and 'seen' in prev_entry) else 1,
                }
        active_state['files'] = files_with_seen

        self.state = active_state
        return _build_parser_result(cum['sessions'], cum['models'], state=active_state)
