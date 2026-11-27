def collect(**kwargs):
    from codex_quota import fetch_codex_quota
    codex_bin = kwargs.get('codex_bin', 'codex')
    timeout = kwargs.get('network_timeout', kwargs.get('timeout', 10))
    return fetch_codex_quota(codex_bin=codex_bin, timeout=timeout)


def normalize(raw):
    """Delegates to the canonical normalizer shared with source_registry."""
    from codex_quota import normalize_quota
    return normalize_quota(raw)
