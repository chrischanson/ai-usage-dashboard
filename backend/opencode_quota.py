import time
from parsers.opencode import OpenCodeParser, get_cached_parse

_CACHE = None  # (timestamp, dict)

# Freshness window for reusing the usage parser's result instead of
# spawning `opencode stats` a second time in the same poll cycle. Matches
# the default poll interval plus headroom; the poller runs usage then quota
# back-to-back, so a hit avoids the duplicate subprocess on every cycle.
_REUSE_WINDOW_SECONDS = 660


def _cost_from_result(result):
    cost_by_model = {m.model_name: m.cost for m in result.models if m.cost}
    return {
        'total_cost': sum(cost_by_model.values()),
        'cost_by_model': cost_by_model,
    }


def fetch_opencode_cost(subprocess_timeout: int | None = None,
                        opencode_bin: str | None = None):
    global _CACHE
    now = time.time()
    # Fast path: the usage parser already ran `opencode stats --models`
    # seconds ago in this same poll cycle — reuse its per-model costs.
    cached_parse = get_cached_parse(max_age_seconds=_REUSE_WINDOW_SECONDS)
    if cached_parse is not None:
        data = _cost_from_result(cached_parse)
        _CACHE = (now, data)
        return data
    if _CACHE and (now - _CACHE[0]) < _REUSE_WINDOW_SECONDS:
        return _CACHE[1]

    try:
        if subprocess_timeout is None or opencode_bin is None:
            from config import load_config
            cfg = load_config()
            if subprocess_timeout is None:
                subprocess_timeout = cfg.subprocess_timeout
            if opencode_bin is None:
                opencode_bin = cfg.opencode_bin
        result = OpenCodeParser(timeout=subprocess_timeout,
                                opencode_bin=opencode_bin).parse()
        data = _cost_from_result(result)
        _CACHE = (now, data)
        return data
    except Exception as e:
        if _CACHE:
            return _CACHE[1]
        return {'error': str(e)}


def normalize_opencode_quota(raw) -> dict | None:
    """Canonical OpenCode quota normalizer shared by registry and provider."""
    if not raw or not isinstance(raw, dict) or 'error' in raw:
        return None
    return {
        'opencode': {
            'total_cost': {
                'used': raw.get('total_cost', 0),
                'total': 0,
                'remaining_pct': 100.0,
                'refreshes_in_seconds': 0,
            }
        }
    }
