def collect(**kwargs):
    from claude_quota import fetch_claude_quota
    return fetch_claude_quota(network_timeout=kwargs.get('network_timeout'))


def normalize(raw):
    from claude_quota import normalize_claude_quota
    return normalize_claude_quota(raw)
