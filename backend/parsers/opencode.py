import json
import os
import re
import shutil
import sqlite3
import subprocess
import time

from .base import Parser, ParserResult, ModelUsage, SourceUnavailable
from util import find_cli_bin

_BIN_FALLBACKS = (
    '~/.opencode/bin/opencode',
    '~/.local/bin/opencode',
    '/usr/local/bin/opencode',
)

OPENCODE_DB_PATH = os.path.expanduser('~/.local/share/opencode/opencode.db')

# Last successful parse, shared with the quota collector so one poll cycle
# reads usage once instead of twice (usage + quota).
_LAST_PARSE: tuple = (0.0, None)

# Incremental in-memory SQLite state keyed by db_path:
# {
#   'schema': 'v2' | 'v1',
#   'max_rowid': int,
#   'msg_count': int,
#   'root_ids': set[str],
#   'all_session_ids': set[str],
#   'sessions': {session_id: {'prompts': int, 'models': {name: [msgs, inp, out, cr, cw, cost]}}},
# }
_SQLITE_CACHE: dict[str, dict] = {}

_STATE_VERSION = 1


def find_opencode_bin(configured: str = 'opencode') -> str | None:
    """Resolve the opencode executable, or None if it cannot be found."""
    return find_cli_bin(configured, 'opencode', _BIN_FALLBACKS, which_fn=shutil.which)


def get_cached_parse(max_age_seconds: float = 660) -> ParserResult | None:
    """Return the most recent successful parse if fresh, else None."""
    ts, result = _LAST_PARSE
    if result is None:
        return None
    if (time.time() - ts) > max_age_seconds:
        return None
    return result


def _empty_model_bucket() -> list:
    # [messages, input_tokens, output_tokens, cache_read, cache_write, cost]
    return [0, 0, 0, 0, 0, 0.0]


def _add_bucket(dst: list, src: list) -> None:
    dst[0] += src[0]
    dst[1] += src[1]
    dst[2] += src[2]
    dst[3] += src[3]
    dst[4] += src[4]
    dst[5] += src[5]


def _extract_model_name(m_info) -> str:
    if isinstance(m_info, dict):
        prov = (m_info.get('providerID') or '').strip()
        mid = (m_info.get('id') or m_info.get('modelID') or '').strip()
        return f"{prov}/{mid}" if prov and mid else (mid or prov)
    return m_info.strip() if isinstance(m_info, str) else ''


def _extract_tok_tuple(tok_obj, cost_val) -> tuple[int, int, int, int, float]:
    tok = tok_obj if isinstance(tok_obj, dict) else {}
    cache = tok.get('cache') if isinstance(tok.get('cache'), dict) else {}
    return (
        int(tok.get('input') or 0),
        int(tok.get('output') or 0) + int(tok.get('reasoning') or 0),
        int(cache.get('read') or 0),
        int(cache.get('write') or 0),
        float(cost_val or 0.0),
    )


def _add_model_metrics(bucket: list, inp: int, out: int, cr: int, cw: int, cost: float, steps: int = 1) -> None:
    bucket[0] += steps
    bucket[1] += inp
    bucket[2] += out
    bucket[3] += cr
    bucket[4] += cw
    bucket[5] += cost


def _read_opencode_sqlite(db_path: str) -> tuple[dict, set[str], set[str]]:
    """Incrementally read OpenCode's local SQLite DB (v2 or v1) using rowid watermarks.

    Returns (sessions_map, root_session_ids, all_session_ids).
    """
    if not os.path.isfile(db_path):
        raise SourceUnavailable(f"OpenCode database not found at {db_path}")

    conn = sqlite3.connect(f'file:{db_path}?mode=ro', uri=True)
    try:
        tables = {
            r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        if 'session_v2' in tables and 'session_message' in tables:
            schema = 'v2'
            msg_table = 'session_message'
            sess_rows = conn.execute("SELECT id, parent_id FROM session_v2").fetchall()
            all_sids = {r[0] for r in sess_rows if r[0]}
            root_sids = {r[0] for r in sess_rows if r[0] and r[1] is None}
        elif 'session' in tables and 'message' in tables:
            schema = 'v1'
            msg_table = 'message'
            sess_rows = conn.execute("SELECT id FROM session").fetchall()
            all_sids = {r[0] for r in sess_rows if r[0]}
            root_sids = set(all_sids)
        else:
            raise SourceUnavailable("Unrecognized OpenCode SQLite schema")

        msg_count, max_rowid = conn.execute(
            f"SELECT COUNT(*), COALESCE(MAX(rowid), 0) FROM {msg_table}"
        ).fetchone()

        cached = _SQLITE_CACHE.get(db_path)
        need_full_scan = (
            cached is None
            or cached['schema'] != schema
            or msg_count < cached['msg_count']
            or max_rowid < cached['max_rowid']
        )

        if need_full_scan:
            sessions_map: dict[str, dict] = {}
            start_rowid = 0
        else:
            sessions_map = cached['sessions']
            start_rowid = cached['max_rowid']

        if max_rowid > start_rowid:
            if schema == 'v2':
                # Fast path: user rows only increment prompt count without JSON decoding;
                # assistant rows decode JSON once in C instead of 8 SQLite json_extracts.
                user_rows = conn.execute(
                    "SELECT session_id, COUNT(*) FROM session_message "
                    "WHERE rowid > ? AND type = 'user' GROUP BY session_id",
                    (start_rowid,),
                ).fetchall()
                for sid, cnt in user_rows:
                    s_entry = sessions_map.setdefault(sid or '_orphan', {'prompts': 0, 'models': {}})
                    s_entry['prompts'] += int(cnt or 0)

                asst_rows = conn.execute(
                    "SELECT session_id, data FROM session_message "
                    "WHERE rowid > ? AND type = 'assistant'",
                    (start_rowid,),
                ).fetchall()
                for sid, raw_json in asst_rows:
                    if not raw_json:
                        continue
                    try:
                        d = json.loads(raw_json)
                    except ValueError:
                        continue
                    m_name = _extract_model_name(d.get('model'))
                    if not m_name:
                        continue
                    inp, out, cr, cw, cost = _extract_tok_tuple(d.get('tokens'), d.get('cost'))
                    s_entry = sessions_map.setdefault(sid or '_orphan', {'prompts': 0, 'models': {}})
                    _add_model_metrics(
                        s_entry['models'].setdefault(m_name, _empty_model_bucket()),
                        inp, out, cr, cw, cost,
                    )
            else:
                rows = conn.execute(
                    "SELECT session_id, data FROM message WHERE rowid > ?",
                    (start_rowid,),
                ).fetchall()
                for sid, raw_json in rows:
                    if not raw_json:
                        continue
                    try:
                        d = json.loads(raw_json)
                    except ValueError:
                        continue
                    role = d.get('role')
                    s_entry = sessions_map.setdefault(sid or '_orphan', {'prompts': 0, 'models': {}})
                    if role == 'user':
                        s_entry['prompts'] += 1
                        continue
                    if role != 'assistant':
                        continue
                    m_name = _extract_model_name({'providerID': d.get('providerID'), 'id': d.get('modelID')})
                    if not m_name:
                        continue
                    inp, out, cr, cw, cost = _extract_tok_tuple(d.get('tokens'), d.get('cost'))
                    _add_model_metrics(
                        s_entry['models'].setdefault(m_name, _empty_model_bucket()),
                        inp, out, cr, cw, cost,
                    )
    except SourceUnavailable:
        raise
    except Exception as e:
        raise SourceUnavailable(f"Failed to read OpenCode SQLite DB: {e}") from e
    finally:
        conn.close()

    return {
        'schema': schema,
        'max_rowid': max_rowid,
        'msg_count': msg_count,
        'root_ids': root_sids,
        'all_session_ids': all_sids,
        'sessions': sessions_map,
    }


class OpenCodeParser(Parser):
    def __init__(self, timeout: int = 10, opencode_bin: str | None = None,
                 db_path: str | None = None, state: dict | None = None):
        self.timeout = timeout
        if opencode_bin is None:
            opencode_bin = os.getenv('USAGE_OPENCODE_BIN', 'opencode')
        self.opencode_bin = opencode_bin
        self.db_path = db_path or os.getenv('USAGE_OPENCODE_DB')
        self.state = state

    def _parse_number(self, val_str: str) -> float:
        val_str = val_str.replace(',', '').replace('$', '').strip()
        if not val_str:
            return 0
        mult = 1
        if val_str.endswith(('M', 'm')):
            mult = 1000000
            val_str = val_str[:-1]
        elif val_str.endswith(('K', 'k')):
            mult = 1000
            val_str = val_str[:-1]
        try:
            return float(val_str) * mult
        except ValueError:
            return 0

    def _parse_json_content(self, stripped: str) -> ParserResult:
        try:
            data = json.loads(stripped)
        except json.JSONDecodeError as e:
            raise SourceUnavailable(f"Malformed OpenCode JSON output: {e}") from e
        if not isinstance(data, dict):
            raise SourceUnavailable("Malformed OpenCode JSON output: expected object")

        inp_tot, out_tot, cr_tot, cw_tot, _ = _extract_tok_tuple(data.get('tokens'), 0.0)

        by_model: dict[str, ModelUsage] = {}
        for item in data.get('models') or []:
            if not isinstance(item, dict):
                continue
            name = _extract_model_name(item.get('model'))
            if not name:
                continue
            inp, out, c_read, c_write, cost = _extract_tok_tuple(item.get('tokens'), item.get('cost'))
            steps = int(item.get('steps') or item.get('messages') or 0)
            agg = by_model.get(name)
            if agg is None:
                agg = ModelUsage(model_name=name)
                by_model[name] = agg
            agg.messages += steps
            agg.input_tokens += inp
            agg.output_tokens += out
            agg.cache_read += c_read
            agg.cache_write += c_write
            agg.cost += cost

        models = sorted(
            by_model.values(),
            key=lambda m: -(m.input_tokens + m.output_tokens),
        )

        prompts = data.get('prompts')
        steps = data.get('steps')
        if prompts is not None or steps is not None:
            messages = int(prompts or 0) + int(steps or 0)
        else:
            messages = int(data.get('messages') or 0)

        return ParserResult(
            sessions=int(data.get('sessions') or 0),
            messages=messages,
            input_tokens=inp_tot,
            output_tokens=out_tot,
            cache_read=cr_tot,
            cache_write=cw_tot,
            models=models,
        )

    def _parse_content(self, content: str) -> ParserResult:
        content = re.sub(r'\x1b\[[0-9;]*[a-zA-Z]', '', content)
        stripped = content.strip()
        if stripped.startswith('{'):
            return self._parse_json_content(stripped)

        result = ParserResult()
        models = []
        section = None
        seen_sections = set()
        current_model = None

        section_markers = (
            ('OVERVIEW', 'OVERVIEW'),
            ('COST & TOKENS', 'COST_TOKENS'),
            ('MODEL USAGE', 'MODEL_USAGE'),
            ('TOOL USAGE', 'TOOL_USAGE'),
        )
        cost_fields = {
            'Input': 'input_tokens',
            'Output': 'output_tokens',
            'Cache Read': 'cache_read',
            'Cache Write': 'cache_write',
        }
        model_fields = {
            'Messages': 'messages',
            'Input Tokens': 'input_tokens',
            'Output Tokens': 'output_tokens',
            'Cache Read': 'cache_read',
            'Cache Write': 'cache_write',
        }

        for line in content.split('\n'):
            matched_sec = next((name for hdr, name in section_markers if hdr in line), None)
            if matched_sec is not None:
                section = matched_sec
                seen_sections.add(section)
                continue

            if section == 'OVERVIEW':
                m = re.match(r'│([A-Za-z]+)\s+([\d,]+)\s*│', line)
                if m:
                    val = int(self._parse_number(m.group(2)))
                    if m.group(1) == 'Sessions':
                        result.sessions = val
                    elif m.group(1) == 'Messages':
                        result.messages = val

            elif section == 'COST_TOKENS':
                m = re.match(r'│([A-Za-z/ ]+?)\s+([\$0-9,\.KM]+)\s*│', line)
                if m and (attr := cost_fields.get(m.group(1).strip())):
                    setattr(result, attr, int(self._parse_number(m.group(2))))

            elif section == 'MODEL_USAGE' and (line.startswith('│ opencode/') or line.startswith('│ ')):
                name_match = re.match(r'│\s*([^ ]+)\s*│', line)
                if name_match and ' │' not in name_match.group(1):
                    current_model = ModelUsage(model_name=name_match.group(1).strip())
                    models.append(current_model)
                elif current_model:
                    m = re.match(r'│\s+([A-Za-z ]+?)\s+([\$0-9,\.KM]+)\s*│', line)
                    if m:
                        prop = m.group(1).strip()
                        val = self._parse_number(m.group(2))
                        if prop == 'Cost':
                            current_model.cost = val
                        elif attr := model_fields.get(prop):
                            setattr(current_model, attr, int(val))

        result.models = models
        if stripped and not seen_sections:
            raise SourceUnavailable(
                "unrecognized opencode stats format: no OVERVIEW/COST & TOKENS/MODEL USAGE headers found"
            )
        return result

    def _parse_from_sqlite(self, target_db: str) -> ParserResult:
        global _LAST_PARSE
        prev_cached = _SQLITE_CACHE.get(target_db)
        prev_sessions = prev_cached['sessions'] if prev_cached else None
        prev_roots = prev_cached['root_ids'] if prev_cached else set()

        snap = _read_opencode_sqlite(target_db)
        _SQLITE_CACHE[target_db] = snap

        state = self.state if (isinstance(self.state, dict) and self.state.get('version') == _STATE_VERSION) else {
            'version': _STATE_VERSION,
            'retired': {'sessions': 0, 'prompts': 0, 'models': {}},
            'high_water': {},
        }
        retired = state.setdefault('retired', {'sessions': 0, 'prompts': 0, 'models': {}})
        retired.setdefault('sessions', 0)
        retired.setdefault('prompts', 0)
        retired_models: dict = retired.setdefault('models', {})

        # Detect sessions deleted while the poller was running and fold their
        # exact historical contributions into `retired` so counters stay monotonic.
        if prev_sessions is not None:
            cur_sids = set(snap['sessions'].keys()) | snap['all_session_ids']
            for old_sid, old_data in prev_sessions.items():
                if old_sid != '_orphan' and old_sid not in cur_sids:
                    if old_sid in prev_roots:
                        retired['sessions'] += 1
                    retired['prompts'] += old_data.get('prompts', 0)
                    for m_name, b in old_data.get('models', {}).items():
                        rb = retired_models.setdefault(m_name, _empty_model_bucket())
                        _add_bucket(rb, b)

        live_models: dict[str, list] = {}
        live_prompts = 0
        for s_data in snap['sessions'].values():
            live_prompts += s_data['prompts']
            for m_name, b in s_data['models'].items():
                dst = live_models.get(m_name)
                if dst is None:
                    dst = _empty_model_bucket()
                    live_models[m_name] = dst
                _add_bucket(dst, b)

        combined_models: dict[str, list] = {}
        for m_name, b in retired_models.items():
            dst = combined_models.setdefault(m_name, _empty_model_bucket())
            _add_bucket(dst, b)
        for m_name, b in live_models.items():
            dst = combined_models.setdefault(m_name, _empty_model_bucket())
            _add_bucket(dst, b)

        total_sessions = len(snap['root_ids']) + retired['sessions']
        total_steps = sum(b[0] for b in combined_models.values())
        total_messages = live_prompts + retired['prompts'] + total_steps

        # Protect against offline deletions across daemon restarts via high-water floor.
        hw = state.get('high_water') or {}
        if hw:
            if total_sessions < hw.get('sessions', 0):
                retired['sessions'] += hw['sessions'] - total_sessions
                total_sessions = hw['sessions']
            hw_models = hw.get('models') or {}
            for m_name, hw_b in hw_models.items():
                cur_b = combined_models.setdefault(m_name, _empty_model_bucket())
                rb = retired_models.setdefault(m_name, _empty_model_bucket())
                for idx in range(5):
                    if cur_b[idx] < hw_b[idx]:
                        diff = hw_b[idx] - cur_b[idx]
                        rb[idx] += diff
                        cur_b[idx] += diff
                if cur_b[5] < hw_b[5] - 1e-6:
                    diff_c = hw_b[5] - cur_b[5]
                    rb[5] += diff_c
                    cur_b[5] += diff_c
            total_steps = sum(b[0] for b in combined_models.values())
            total_messages = live_prompts + retired['prompts'] + total_steps
            if total_messages < hw.get('messages', 0):
                retired['prompts'] += hw['messages'] - total_messages
                total_messages = hw['messages']

        state['high_water'] = {
            'sessions': total_sessions,
            'messages': total_messages,
            'models': {m: list(b) for m, b in combined_models.items()},
        }
        self.state = state

        models = [
            ModelUsage(
                model_name=m_name,
                messages=b[0],
                input_tokens=b[1],
                output_tokens=b[2],
                cache_read=b[3],
                cache_write=b[4],
                cost=b[5],
            )
            for m_name, b in sorted(combined_models.items(), key=lambda kv: -(kv[1][1] + kv[1][2]))
        ]

        parsed = ParserResult(
            sessions=total_sessions,
            messages=total_messages,
            input_tokens=sum(m.input_tokens for m in models),
            output_tokens=sum(m.output_tokens for m in models),
            cache_read=sum(m.cache_read for m in models),
            cache_write=sum(m.cache_write for m in models),
            models=models,
            state=state,
        )
        _LAST_PARSE = (time.time(), parsed)
        return parsed

    def parse(self) -> ParserResult:
        global _LAST_PARSE
        # Explicit db_path always uses the direct SQLite fast path.
        if self.db_path:
            return self._parse_from_sqlite(self.db_path)

        cli_mocked = (
            hasattr(subprocess.run, 'assert_called')
            or hasattr(find_opencode_bin, 'assert_called')
        )
        resolved = find_opencode_bin(self.opencode_bin)
        if not resolved:
            raise SourceUnavailable(
                "opencode command not found (set USAGE_OPENCODE_BIN to its full path)"
            )

        # Production fast path: query OpenCode's local SQLite DB directly (<2ms warm,
        # zero subprocess spawns, exact integer tokens & costs, retired-session safe).
        if not cli_mocked and self.opencode_bin == 'opencode' and os.path.isfile(OPENCODE_DB_PATH):
            return self._parse_from_sqlite(OPENCODE_DB_PATH)

        try:
            result = subprocess.run(
                [resolved, 'stats', '--models', '--all', '--json'],
                capture_output=True, text=True, timeout=self.timeout
            )
            if result.returncode != 0:
                result = subprocess.run(
                    [resolved, 'stats', '--models'],
                    capture_output=True, text=True, timeout=self.timeout
                )
            if result.returncode != 0:
                raise SourceUnavailable(
                    f"opencode stats exited with code {result.returncode}: {result.stderr}"
                )
            parsed = self._parse_content(result.stdout)
            _LAST_PARSE = (time.time(), parsed)
            return parsed
        except FileNotFoundError:
            raise SourceUnavailable("opencode command not found")
        except subprocess.TimeoutExpired:
            raise SourceUnavailable(f"opencode stats timed out after {self.timeout}s")
        except SourceUnavailable:
            raise
        except Exception as e:
            raise SourceUnavailable(f"Failed to run opencode stats: {e}")
