def collect(**kwargs):
    from opencode_quota import fetch_opencode_cost
    return fetch_opencode_cost(
        subprocess_timeout=kwargs.get('subprocess_timeout'),
        opencode_bin=kwargs.get('opencode_bin'),
    )


def normalize(raw):
    from opencode_quota import normalize_opencode_quota
    return normalize_opencode_quota(raw)
