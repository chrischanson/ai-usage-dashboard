"""
Parser for Claude (Claude Code) usage data.
Reads JSONL transcripts from ~/.claude/projects/**/*.jsonl.
Deduplicates on (message.id, requestId) to handle streaming rewrites, uses
C-speed byte pre-filtering plus (inode, byte_offset) seeking so active multi-MB
transcripts only parse newly appended lines, and tracks retired transcripts so
cleanupPeriodDays deletions never make cumulative counters go backwards.
"""
import glob
import json
import os
from collections import defaultdict

from .base import Parser, ParserResult, ModelUsage, SourceUnavailable
from pricing import estimate_claude_cost

CLAUDE_HOME = os.path.expanduser('~/.claude')
_CLAUDE_PROJECTS_DIR = os.path.join(CLAUDE_HOME, 'projects')

_STATE_VERSION = 1
_TOTAL_FIELDS = ('messages', 'input_tokens', 'output_tokens', 'cache_read', 'cache_write')


def _empty_totals() -> dict:
    return {f: 0 for f in _TOTAL_FIELDS}


def _add_totals(dst: dict, src: dict) -> None:
    for f in _TOTAL_FIELDS:
        dst[f] = dst.get(f, 0) + (src.get(f, 0) or 0)


def _valid_state(state) -> bool:
    return (isinstance(state, dict)
            and state.get('version') == _STATE_VERSION
            and isinstance(state.get('files'), dict)
            and isinstance(state.get('retired'), dict))


# Module-scoped cache keyed by projects_dir -> {path: ((mtime, size), events)}
_FILE_CACHE: dict = {}

# Per-file incremental byte-offset watermark: path -> (st_ino, byte_offset, events)
_OFFSET_CACHE: dict[str, tuple[int, int, list]] = {}


class ClaudeParser(Parser):
    def __init__(self, projects_dir: str = None, state: dict = None):
        self.projects_dir = projects_dir or os.environ.get(
            'USAGE_CLAUDE_DIR',
            os.environ.get('CLAUDE_HOME', _CLAUDE_PROJECTS_DIR)
        )
        self.state = state

    @staticmethod
    def _extract_file_events(path: str) -> list:
        """Parse one transcript file into filtered usage tuples, seeking past
        already-parsed bytes when the same inode was appended to in place."""
        try:
            st = os.stat(path)
        except OSError:
            _OFFSET_CACHE.pop(path, None)
            return []

        prev = _OFFSET_CACHE.get(path)
        if prev is not None and prev[0] == st.st_ino and st.st_size >= prev[1]:
            start_offset = prev[1]
            events = list(prev[2])
            if st.st_size == start_offset:
                return events
        else:
            start_offset = 0
            events = []

        consumed = start_offset
        try:
            with open(path, 'rb') as f:
                if start_offset > 0:
                    f.seek(start_offset)
                data = f.read()
        except (OSError, PermissionError):
            return events

        if not data:
            _OFFSET_CACHE[path] = (st.st_ino, consumed, events)
            return events

        # Process complete newline-terminated lines, plus a trailing unterminated
        # line only if it parses cleanly as JSON (so mid-write partial lines wait
        # for the next poll cycle).
        pos = 0
        n = len(data)
        while pos < n:
            nl = data.find(b'\n', pos)
            has_nl = nl != -1
            raw_line = data[pos:nl] if has_nl else data[pos:]
            next_pos = (nl + 1) if has_nl else n

            stripped = raw_line.strip()
            if not stripped:
                pos = next_pos
                consumed = start_offset + pos
                continue

            # Fast C-level pre-filter skips >75% of multi-MB user/tool/snapshot lines.
            if b'"assistant"' not in stripped or b'"usage"' not in stripped:
                if not has_nl:
                    # Could be an incomplete line still being flushed; wait if invalid JSON.
                    if not stripped.endswith(b'}'):
                        break
                pos = next_pos
                consumed = start_offset + pos
                continue

            try:
                entry = json.loads(stripped)
            except ValueError:
                if not has_nl:
                    # Trailing partial JSON write — re-read from `consumed` next cycle.
                    break
                pos = next_pos
                consumed = start_offset + pos
                continue

            pos = next_pos
            consumed = start_offset + pos

            if not isinstance(entry, dict) or entry.get('type') != 'assistant':
                continue

            message = entry.get('message')
            if not isinstance(message, dict):
                continue
            msg_id = message.get('id')
            if not msg_id:
                continue
            request_id = entry.get('requestId', '')

            usage = message.get('usage')
            if not isinstance(usage, dict) or not usage:
                continue

            model = message.get('model', 'unknown')
            input_tokens = usage.get('input_tokens', 0) or 0
            output_tokens = usage.get('output_tokens', 0) or 0
            cache_read = usage.get('cache_read_input_tokens', 0) or 0
            cache_write = usage.get('cache_creation_input_tokens', 0) or 0

            if input_tokens == 0 and output_tokens == 0:
                continue

            events.append((
                (msg_id, request_id), model,
                input_tokens, output_tokens, cache_read, cache_write,
            ))

        _OFFSET_CACHE[path] = (st.st_ino, consumed, events)
        return events

    def parse(self) -> ParserResult:
        if not os.path.isdir(self.projects_dir):
            raise SourceUnavailable(
                f"Claude projects directory not found: {self.projects_dir}"
            )

        jsonl_files = glob.glob(os.path.join(self.projects_dir, '**', '*.jsonl'), recursive=True)
        if not jsonl_files:
            raise SourceUnavailable("No Claude transcript files found")

        file_cache = _FILE_CACHE.setdefault(self.projects_dir, {})

        for stale_path in set(file_cache) - set(jsonl_files):
            del file_cache[stale_path]
            _OFFSET_CACHE.pop(stale_path, None)

        for path in jsonl_files:
            try:
                st = os.stat(path)
            except OSError:
                file_cache.pop(path, None)
                _OFFSET_CACHE.pop(path, None)
                continue
            fingerprint = (st.st_mtime, st.st_size)
            cached = file_cache.get(path)
            if cached is not None and cached[0] == fingerprint:
                continue
            file_cache[path] = (fingerprint, self._extract_file_events(path))

        def _order(path):
            return (-file_cache[path][0][0], path)

        live_files = {}
        seen_message_ids = set()
        for path in sorted(file_cache, key=_order):
            _, events = file_cache[path]
            per_model = {}
            for dedup_key, model, input_tokens, output_tokens, cache_read, cache_write in events:
                if dedup_key in seen_message_ids:
                    continue
                seen_message_ids.add(dedup_key)

                mt = per_model.setdefault(model, _empty_totals())
                mt['messages'] += 1
                mt['input_tokens'] += input_tokens
                mt['output_tokens'] += output_tokens
                mt['cache_read'] += cache_read
                mt['cache_write'] += cache_write
            live_files[path] = per_model

        state = self.state if _valid_state(self.state) else {
            'version': _STATE_VERSION,
            'files': {},
            'retired': {'sessions': 0, 'models': {}},
        }
        retired = state['retired']
        retired.setdefault('sessions', 0)
        retired.setdefault('models', {})
        kept_files = {}
        for path, prev_models in state['files'].items():
            if path in live_files:
                continue
            if os.path.exists(path):
                kept_files[path] = prev_models
                continue
            retired['sessions'] += 1
            for model, totals in (prev_models or {}).items():
                _add_totals(retired['models'].setdefault(model, _empty_totals()), totals)

        model_totals = defaultdict(_empty_totals)
        for model, totals in retired['models'].items():
            _add_totals(model_totals[model], totals)
        for per_model in live_files.values():
            for model, totals in per_model.items():
                _add_totals(model_totals[model], totals)
        for per_model in kept_files.values():
            for model, totals in per_model.items():
                _add_totals(model_totals[model], totals)

        state['files'] = {**kept_files, **live_files}
        self.state = state

        if not model_totals:
            raise SourceUnavailable("No Claude usage data found in transcripts")

        sessions = len(jsonl_files) + retired['sessions']
        total_messages = total_input = total_output = total_cache_read = total_cache_write = 0
        models = []
        for model, data in sorted(
            model_totals.items(),
            key=lambda x: -(x[1]['input_tokens'] + x[1]['output_tokens']),
        ):
            msgs = data['messages']
            inp = data['input_tokens']
            out = data['output_tokens']
            cr = data['cache_read']
            cw = data['cache_write']
            total_messages += msgs
            total_input += inp
            total_output += out
            total_cache_read += cr
            total_cache_write += cw
            models.append(ModelUsage(
                model_name=model,
                messages=msgs,
                input_tokens=inp,
                output_tokens=out,
                cache_read=cr,
                cache_write=cw,
                cost=estimate_claude_cost(model, inp, out, cr, cw),
            ))

        return ParserResult(
            sessions=sessions,
            messages=total_messages,
            input_tokens=total_input,
            output_tokens=total_output,
            cache_read=total_cache_read,
            cache_write=total_cache_write,
            models=models,
            state=state,
        )
