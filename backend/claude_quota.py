"""
Parser for Claude (Claude Code) quota data.
Reads OAuth credentials from ~/.claude/.credentials.json, automatically
refreshes expired access tokens in memory via refreshToken when available,
and queries the Anthropic usage API for 5-hour session and weekly limits.
"""
import json
import os
import time
import urllib.request
import urllib.error
from datetime import datetime, timezone
from util import parse_iso_seconds, parse_iso_timestamp

CREDENTIALS_PATH = os.path.expanduser('~/.claude/.credentials.json')
USAGE_URL = 'https://api.anthropic.com/api/oauth/usage'
OAUTH_TOKEN_URL = 'https://console.anthropic.com/v1/oauth/token'
# Public OAuth client identifier used by the official Claude Code CLI.
_CLAUDE_CODE_OAUTH_CLIENT_ID = '9d1c250a-e61b-44d9-88ed-5944d1962f5e'

_NETWORK_TIMEOUT = 10
_MAX_RETRIES = 3
_RETRY_BASE_DELAY = 1.0  # seconds; doubles each attempt

# In-memory cache of the most recent valid/refreshed OAuth access token.
# Strictly process-resident (never logged, never written to usage.db) so
# systemd ProtectHome=read-only deployments stay live across token rotations.
_OAUTH_MEM_CACHE: dict[str, dict] = {}


def _read_credentials_with_retry(path: str) -> dict | None:
    """Read credentials JSON, retrying once if caught mid-rewrite by Claude Code."""
    for attempt in range(2):
        try:
            with open(path, 'r', encoding='utf-8') as f:
                data = json.load(f)
            if isinstance(data, dict):
                oa = data.get('claudeAiOauth')
                if isinstance(oa, dict) and (oa.get('accessToken') or oa.get('refreshToken')):
                    return data
                if attempt == 0:
                    time.sleep(0.04)
                    continue
                return data
        except (json.JSONDecodeError, OSError):
            if attempt == 0:
                time.sleep(0.04)
                continue
            raise
    return None


def _refresh_access_token(refresh_token: str, timeout: float) -> tuple[str, int] | None:
    """Exchange a Claude Code OAuth refreshToken for a fresh (access_token, expires_at_ms)."""
    if not refresh_token or not isinstance(refresh_token, str):
        return None
    body = json.dumps({
        'grant_type': 'refresh_token',
        'refresh_token': refresh_token,
        'client_id': _CLAUDE_CODE_OAUTH_CLIENT_ID,
    }).encode('utf-8')
    req = urllib.request.Request(
        OAUTH_TOKEN_URL,
        data=body,
        headers={
            'Content-Type': 'application/json',
            'Accept': 'application/json',
        },
        method='POST',
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode('utf-8'))
        new_token = payload.get('access_token') or payload.get('accessToken')
        expires_in = payload.get('expires_in')
        expires_at = payload.get('expires_at') or payload.get('expiresAt')
        if not new_token or not isinstance(new_token, str):
            return None
        now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
        if expires_at:
            exp_ms = int(expires_at) if int(expires_at) > 10_000_000_000 else int(expires_at) * 1000
        elif expires_in:
            exp_ms = now_ms + int(float(expires_in) * 1000)
        else:
            exp_ms = now_ms + 3600 * 1000
        return new_token, exp_ms
    except Exception:
        return None


def fetch_claude_quota(network_timeout: float | None = None):
    """
    Fetch Claude usage quota from the Anthropic API.

    Returns dict with:
      - five_hour: {utilization, resets_at}
      - seven_day: {utilization, resets_at}
      - limits: [...] per-model weekly limits
      - subscription_type: 'pro' / 'max' / etc.
    Or {'error': ...} on failure.
    """
    if os.environ.get('USAGE_MOCK_CLAUDE') == '1':
        return {
            'subscription_type': 'pro',
            'five_hour': {
                'utilization': 35.0,
                'resets_at': '2026-07-03T18:00:00Z',
            },
            'seven_day': {
                'utilization': 45.0,
                'resets_at': '2026-07-05T00:00:00Z',
            },
            'limits': [
                {
                    'kind': 'weekly_scoped',
                    'scope': {
                        'model': {
                            'display_name': 'Claude 3.5 Sonnet'
                        }
                    },
                    'percent': 55.0,
                    'resets_at': '2026-07-05T00:00:00Z',
                },
                {
                    'kind': 'weekly_scoped',
                    'scope': {
                        'model': {
                            'display_name': 'Claude 3 Opus'
                        }
                    },
                    'percent': 15.0,
                    'resets_at': '2026-07-05T00:00:00Z',
                }
            ]
        }

    cred_path = CREDENTIALS_PATH
    if not os.path.exists(cred_path):
        return {'error': 'Claude credentials file not found'}

    def _read_mem_token(min_exp_ms: int) -> dict | None:
        entry = _OAUTH_MEM_CACHE.get(cred_path)
        if entry and entry.get('access_token') and entry.get('expires_at', 0) > min_exp_ms:
            return entry
        return None

    def _write_mem_token(tok: str, exp_ms: int, sub_type: str) -> None:
        _OAUTH_MEM_CACHE[cred_path] = {
            'access_token': tok,
            'expires_at': exp_ms,
            'subscription_type': sub_type,
        }

    try:
        creds = _read_credentials_with_retry(cred_path) or {}
    except (json.JSONDecodeError, OSError) as e:
        # Fall back to cached unexpired in-memory token if the file was caught mid-write
        now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
        mem = _read_mem_token(now_ms)
        if mem:
            creds = {'claudeAiOauth': {
                'accessToken': mem['access_token'],
                'expiresAt': mem['expires_at'],
                'subscriptionType': mem.get('subscription_type', 'pro'),
            }}
        else:
            return {'error': f'Failed to read credentials: {e}'}

    oauth = creds.get('claudeAiOauth') if isinstance(creds.get('claudeAiOauth'), dict) else {}
    access_token = oauth.get('accessToken')
    refresh_token = oauth.get('refreshToken')
    subscription_type = oauth.get('subscriptionType', 'pro')
    expires_at = oauth.get('expiresAt', 0) or 0
    refresh_expires_at = oauth.get('refreshTokenExpiresAt', 0) or 0

    req_timeout = _NETWORK_TIMEOUT if network_timeout is None else network_timeout
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)

    # Check if we already refreshed a newer unexpired token in memory for this credentials path
    mem = _read_mem_token(max(expires_at, now_ms + 15_000))
    if mem:
        access_token = mem['access_token']
        expires_at = mem['expires_at']

    token_expired = bool(expires_at and expires_at <= now_ms)
    if (not access_token or token_expired) and refresh_token:
        if not refresh_expires_at or refresh_expires_at > now_ms:
            refreshed = _refresh_access_token(refresh_token, req_timeout)
            if refreshed is not None:
                access_token, expires_at = refreshed
                token_expired = False
                _write_mem_token(access_token, expires_at, subscription_type)

    if not access_token:
        # Final check: if file momentarily omitted accessToken while a cached token is valid
        fallback = _read_mem_token(now_ms)
        if fallback:
            access_token = fallback['access_token']
            expires_at = fallback['expires_at']
            token_expired = False
        else:
            return {'error': 'No access token in credentials'}

    if token_expired:
        return {'error': 'Token expired', 'subscription_type': subscription_type}

    # Cache valid disk token in memory so transient mid-write reads don't drop a cycle
    if expires_at > now_ms:
        _write_mem_token(access_token, expires_at, subscription_type)

    def _build_req(tok: str):
        return urllib.request.Request(
            USAGE_URL,
            headers={
                'Authorization': f'Bearer {tok}',
                'anthropic-beta': 'oauth-2025-04-20',
            },
        )

    req = _build_req(access_token)
    refreshed_on_401 = False
    last_error = None
    for attempt in range(_MAX_RETRIES + 1):
        try:
            with urllib.request.urlopen(req, timeout=req_timeout) as resp:
                data = json.loads(resp.read().decode('utf-8'))
            break
        except urllib.error.HTTPError as e:
            last_error = f'HTTP {e.code}: {e.reason}'
            if e.code == 401 and not refreshed_on_401 and refresh_token:
                refreshed_on_401 = True
                refreshed = _refresh_access_token(refresh_token, req_timeout)
                if refreshed is not None:
                    access_token, expires_at = refreshed
                    _write_mem_token(access_token, expires_at, subscription_type)
                    req = _build_req(access_token)
                    continue
            if e.code == 429 and attempt < _MAX_RETRIES:
                retry_after = e.headers.get('Retry-After')
                try:
                    delay = max(0.0, min(float(retry_after), 1.0))
                except (TypeError, ValueError):
                    delay = min(_RETRY_BASE_DELAY * (2 ** attempt), 1.0)
                time.sleep(delay)
                continue
            return {
                'error': last_error,
                'subscription_type': subscription_type,
            }
        except Exception as e:
            return {
                'error': str(e),
                'subscription_type': subscription_type,
            }
    else:
        return {
            'error': last_error or 'max retries exceeded',
            'subscription_type': subscription_type,
        }

    result = {
        'subscription_type': subscription_type,
    }

    if 'five_hour' in data:
        result['five_hour'] = {
            'utilization': data['five_hour'].get('utilization', 0),
            'resets_at': data['five_hour'].get('resets_at', ''),
        }

    if 'seven_day' in data:
        result['seven_day'] = {
            'utilization': data['seven_day'].get('utilization', 0),
            'resets_at': data['seven_day'].get('resets_at', ''),
        }

    if 'limits' in data:
        result['limits'] = data['limits']

    return result


def _claude_limit_row(used_pct: float, resets_at: str) -> dict:
    used = float(used_pct or 0.0)
    row = {
        'used': used,
        'total': 100.0,
        'remaining_pct': 100.0 - used,
        'refreshes_in_seconds': parse_iso_seconds(resets_at),
    }
    reset_ts = parse_iso_timestamp(resets_at)
    if reset_ts > 0:
        row['reset_at'] = reset_ts
    return row


def normalize_claude_quota(raw) -> dict | None:
    """Canonical Claude quota normalizer shared by registry and provider."""
    if not raw or not isinstance(raw, dict) or 'error' in raw:
        return None
    result = {}
    plan = raw.get('subscription_type', 'pro')
    result['_plan'] = f"Claude {str(plan).title()}"
    if isinstance(raw.get('five_hour'), dict):
        fh = raw['five_hour']
        result['session'] = {
            'five_hour': _claude_limit_row(fh.get('utilization', 0.0), fh.get('resets_at', '')),
        }
    if isinstance(raw.get('seven_day'), dict):
        wd = raw['seven_day']
        result['weekly'] = {
            'all_models': _claude_limit_row(wd.get('utilization', 0.0), wd.get('resets_at', '')),
        }
    for lim in raw.get('limits', []):
        if isinstance(lim, dict) and lim.get('kind') == 'weekly_scoped':
            scope_model = (lim.get('scope') or {}).get('model') or {}
            model_name = scope_model.get('display_name')
            if model_name:
                result.setdefault('weekly', {})[model_name] = _claude_limit_row(
                    lim.get('percent', 0.0), lim.get('resets_at', '')
                )
    return result
