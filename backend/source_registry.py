"""Source registry — single source of truth for all data sources.

Each source defines:
  - name: canonical source key (e.g. 'opencode')
  - parser: callable returning ParserResult (raises SourceUnavailable on failure)
  - quota_collector: callable returning dict with quota data (or None/error)
  - quota_normalizer: callable that converts raw quota dict into the nested
    group→limit dict the DB/frontend expects; None means no normalization
  - display_name: human-readable label for the frontend

Adding a new source is a one-line change here plus the quota normalizer.
"""

from parsers.base import ParserResult


class _SourceEntry:
    __slots__ = ('name', 'parser', 'quota_collector', 'quota_normalizer', 'display_name', 'color', 'has_quota')

    def __init__(self, name, parser=None, quota_collector=None,
                 quota_normalizer=None, display_name=None, color=None, has_quota=False):
        self.name = name
        self.parser = parser
        self.quota_collector = quota_collector
        self.quota_normalizer = quota_normalizer
        self.display_name = display_name or name.title()
        self.color = color
        self.has_quota = has_quota


def _make_opencode_parser():
    from parsers.opencode import OpenCodeParser
    from config import load_config
    cfg = load_config()
    return OpenCodeParser(timeout=cfg.subprocess_timeout, opencode_bin=cfg.opencode_bin)


def _make_agy_parser():
    from parsers.agy import AgyParser
    return AgyParser()


def _make_codex_parser():
    from parsers.codex import CodexParser
    return CodexParser()


def _make_claude_parser():
    from parsers.claude import ClaudeParser
    return ClaudeParser()


def _opencode_quota():
    from opencode_quota import fetch_opencode_cost
    from config import load_config
    cfg = load_config()
    return fetch_opencode_cost(subprocess_timeout=cfg.subprocess_timeout, opencode_bin=cfg.opencode_bin)


def _agy_quota():
    from quota_parser import fetch_agy_quota
    from config import load_config
    return fetch_agy_quota(network_timeout=load_config().network_timeout)


def _codex_quota():
    from codex_quota import fetch_codex_quota
    from config import load_config
    cfg = load_config()
    return fetch_codex_quota(codex_bin=cfg.codex_bin, timeout=cfg.network_timeout)


def _claude_quota():
    from claude_quota import fetch_claude_quota
    from config import load_config
    return fetch_claude_quota(network_timeout=load_config().network_timeout)


def _normalize_codex(raw):
    """Delegates to the canonical normalizer (including legacy `'total_used_usd' in raw`)."""
    from codex_quota import normalize_quota
    return normalize_quota(raw)


def _lazy_attr(module_name: str, attr_name: str):
    def _fn(raw):
        import importlib
        return getattr(importlib.import_module(module_name), attr_name)(raw)
    return _fn


# --- The registry ---

_SOURCES: dict[str, _SourceEntry] = {}


def _register(entry: _SourceEntry):
    _SOURCES[entry.name] = entry


for _entry in (
    _SourceEntry('opencode', _make_opencode_parser, _opencode_quota,
                 _lazy_attr('opencode_quota', 'normalize_opencode_quota'), 'OpenCode'),
    _SourceEntry('agy', _make_agy_parser, _agy_quota,
                 _lazy_attr('quota_parser', 'normalize_agy_quota'), 'Antigravity'),
    _SourceEntry('codex', _make_codex_parser, _codex_quota, _normalize_codex, 'Codex'),
    _SourceEntry('claude', _make_claude_parser, _claude_quota,
                 _lazy_attr('claude_quota', 'normalize_claude_quota'), 'Claude'),
):
    _register(_entry)


def get_source(name: str) -> _SourceEntry | None:
    return _SOURCES.get(name)


def get_all_sources() -> dict[str, _SourceEntry]:
    return dict(_SOURCES)


def get_all_names() -> list[str]:
    return list(_SOURCES.keys())


def get_all_display_names() -> dict[str, str]:
    return {name: entry.display_name for name, entry in _SOURCES.items()}


def is_valid_source(name: str) -> bool:
    return name in _SOURCES


def load_from_providers(providers_dir: str, cfg) -> None:
    """Replace the hardcoded registry with providers loaded from YAML files.

    If the *providers_dir* exists and contains at least one valid provider,
    the current registry is cleared and repopulated from YAML. Otherwise
    the hardcoded fallback entries (above) remain active.
    """
    import os
    from provider_loader import load_providers

    if os.path.isdir(providers_dir):
        new_sources = load_providers(providers_dir, cfg)
        if new_sources:
            _SOURCES.clear()
            for name, entry in new_sources.items():
                _register(entry)

