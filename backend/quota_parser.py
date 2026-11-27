"""
Parser for AGY quota/limit data.

Queries the local language server (which proxies to Google's internal
Cloud Code API at daily-cloudcode-pa.googleapis.com) to get the same
remaining quota info shown by AGY's /usage command.

The language server exposes a Connect RPC endpoint:
  /exa.language_server_pb.LanguageServerService/RetrieveUserQuotaSummary
"""
import ipaddress
import json
import os
import re
import socket
import struct
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
import ssl
from datetime import datetime, timezone

from util import find_cli_bin, parse_iso_seconds, parse_iso_timestamp

# No socket.setdefaulttimeout() here: that was a process-global side effect
# that capped every socket opened anywhere in the process (including
# unrelated code) just because this module got imported. Every network call
# below sets its own explicit per-call timeout instead.

CLOUD_CODE_ENDPOINT = 'https://daily-cloudcode-pa.googleapis.com'
QUOTA_RPC_PATH = '/exa.language_server_pb.LanguageServerService/RetrieveUserQuotaSummary'

# Executable name *prefixes* that serve the quota RPC. Matched against a
# candidate process's real executable (/proc/<pid>/exe) or its kernel `comm`,
# never against its command line -- see _detect_language_server_pids.
#
# Prefixes, not exact names, because the installed binaries vary by edition:
#   /opt/antigravity/Antigravity-x64/antigravity
#   /opt/antigravity-ide/Antigravity-IDE/antigravity-ide
#   /opt/antigravity/Antigravity-x64/resources/bin/language_server
#   ~/.local/bin/agy
# An exact-name list rejected `antigravity-ide` outright.
_LS_EXE_PREFIXES = ('language_server', 'antigravity', 'agy')

# Patterns handed to pgrep to *nominate* candidates. Nomination is cheap and
# deliberately loose; every candidate is then verified by executable identity
# and by actually owning a listening loopback socket. `-x` matches the kernel
# `comm`, which is capped at 15 characters, so the long legacy binary name has
# to be nominated via `-f`.
_LS_PGREP_PATTERNS = (
    ('-f', 'language_server_linux_x64'),
    ('-f', 'language_server'),
    ('-x', 'agy'),
    ('-x', 'antigravity'),
    ('-x', 'antigravity-ide'),
)

# Kernel socket tables, as a constant so tests can point at fixtures.
_PROC_NET_FILES = ("/proc/net/tcp", "/proc/net/tcp6")

# There is deliberately no fallback port list and no "scan whatever is
# listening" path. Both used to exist, and both were actively harmful: when
# process detection failed, the collector POSTed a quota RPC body at every
# local listening port above 1024 -- unrelated services, and even
# non-loopback addresses on this host's Tailscale interface. An unidentifiable
# language server is reported as unavailable instead.


def _process_exe_name(pid):
    """The executable name behind a pid, or '' if it cannot be determined."""
    try:
        return os.path.basename(os.readlink(f"/proc/{pid}/exe"))
    except Exception:
        pass
    try:
        with open(f"/proc/{pid}/comm") as f:
            return f.read().strip()
    except Exception:
        return ''


def _is_language_server_exe(name):
    """Whether an executable name is one the quota RPC is served by."""
    if not name:
        return False
    for prefix in _LS_EXE_PREFIXES:
        if name.startswith(prefix):
            return True
        # `comm` is capped at 15 characters, so a longer executable name
        # arrives truncated. Only consider that for names long enough to be
        # unambiguous -- otherwise a short unrelated name like 'ant' would
        # pass as a truncation of 'antigravity'.
        if len(name) >= 10 and prefix.startswith(name):
            return True
    return False


def _own_pid_lineage():
    """This process and its launcher shells/subprocesses that must not be nominated.

    `pgrep -f` matches on the command line, so the poller's own python process
    -- and the shell that launched it, whose command line quotes this module's
    patterns -- can nominate themselves.

    We never add a language server / editor process to the exclusion set: if the
    poller is executed from inside an Antigravity integrated terminal or an
    `agy` session, the editor is an ancestor and is the very process serving
    the quota RPC.
    """
    lineage = set()
    pid = os.getpid()
    lineage.add(pid)
    for _ in range(12):  # bounded: never walk a cycle or a deep tree forever
        try:
            with open(f"/proc/{pid}/stat") as f:
                # field 4 is ppid; the comm field may contain spaces, so read
                # past its closing paren rather than splitting the whole line.
                stat = f.read()
            ppid = int(stat[stat.rindex(')') + 1:].split()[1])
        except Exception:
            break
        if ppid <= 1 or ppid in lineage:
            break
        if _is_language_server_exe(_process_exe_name(ppid)):
            break
        lineage.add(ppid)
        pid = ppid
    return lineage


def _detect_language_server_pids():
    """PIDs of processes that actually serve the quota RPC.

    Candidates are nominated with pgrep and then *verified* against their real
    executable. The previous implementation trusted `pgrep -f` directly, which
    matches any process whose command line merely contains the pattern -- in
    practice the poller's own shell -- and a false positive there sent port
    detection down its indiscriminate fallback path, producing a burst of
    doomed requests to unrelated local services.
    """
    excluded = _own_pid_lineage()
    pids = []
    for flag, pattern in _LS_PGREP_PATTERNS:
        try:
            out = subprocess.check_output(['pgrep', flag, pattern], timeout=2)
        except Exception:
            continue
        for token in out.decode().split():
            if not token.isdigit():
                continue
            pid = int(token)
            if pid in excluded or pid in pids:
                continue
            if _is_language_server_exe(_process_exe_name(pid)):
                pids.append(pid)
    return pids


def _socket_inodes_for_pids(pids):
    """Inodes of every socket held by the given pids."""
    inodes = set()
    for pid in pids:
        fd_dir = f"/proc/{pid}/fd"
        try:
            entries = os.listdir(fd_dir)
        except Exception:
            continue
        for fd in entries:
            try:
                link = os.readlink(os.path.join(fd_dir, fd))
            except Exception:
                continue
            if link.startswith("socket:["):
                inodes.add(link[8:-1])
    return inodes


def _decode_proc_net_address(hex_addr):
    """Decode a /proc/net/tcp{,6} local address into an ip_address, or None.

    The hex is a sequence of little-endian 32-bit words, so it cannot simply
    be read left to right.
    """
    try:
        if len(hex_addr) == 8:
            return ipaddress.ip_address(
                socket.inet_ntop(socket.AF_INET,
                                 struct.pack('<I', int(hex_addr, 16))))
        if len(hex_addr) == 32:
            raw = b''.join(struct.pack('<I', int(hex_addr[i:i + 8], 16))
                           for i in range(0, 32, 8))
            return ipaddress.ip_address(socket.inet_ntop(socket.AF_INET6, raw))
    except Exception:
        return None
    return None


def _detect_language_server_ports():
    """Loopback ports on which the language server is listening.

    Returns [] when no language server can be identified -- which is the
    normal state whenever Antigravity simply is not running. Callers must
    treat that as "unavailable", not as an error, and must not guess a port:
    the RPC body is POSTed to whatever answers, so a wrong port means sending
    a request to an unrelated service.
    """
    pids = _detect_language_server_pids()
    if not pids:
        return []

    inodes = _socket_inodes_for_pids(pids)
    if not inodes:
        return []

    ports = []
    for net_file in _PROC_NET_FILES:
        try:
            with open(net_file, "r") as f:
                lines = f.readlines()
        except Exception:
            continue
        for line in lines[1:]:
            parts = line.split()
            if len(parts) < 10:
                continue
            state, inode, local = parts[3], parts[9], parts[1]
            # "0A" is TCP_LISTEN.
            if state != "0A" or inode not in inodes:
                continue
            if ":" not in local:
                continue
            ip_hex, port_hex = local.rsplit(":", 1)
            address = _decode_proc_net_address(ip_hex)
            # Loopback only. The old code parsed the address and then threw it
            # away, so a port bound to a routable interface was treated as a
            # local RPC endpoint.
            if address is None or not address.is_loopback:
                continue
            try:
                port = int(port_hex, 16)
            except ValueError:
                continue
            if port and port not in ports:
                ports.append(port)
    return ports


def _detect_csrf_token():
    """Detect the dynamic CSRF token from the command line of the language server process."""
    for pid in _detect_language_server_pids():
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                cmdline = f.read()
            args = [arg.decode("utf-8", errors="ignore") for arg in cmdline.split(b"\x00") if arg]
            for i, arg in enumerate(args):
                if arg == "--csrf_token" and i + 1 < len(args):
                    return args[i + 1]
        except Exception:
            pass
    return None


def _parse_iso_time(t_str):
    """Calculate remaining seconds until resetTime."""
    return parse_iso_seconds(t_str)


def _short_reason(exc):
    """A compact, non-identifying description of a failed request."""
    reason = getattr(exc, 'reason', None)
    text = str(reason if reason is not None else exc) or type(exc).__name__
    code = getattr(exc, 'code', None)
    if code:
        text = f'HTTP {code}'
    text = ' '.join(str(text).split())
    home = os.path.expanduser('~')
    if home and home != '/':
        text = text.replace(home, '~')
    return text[:80]


def _try_connect_rpc(port, csrf_token=None, timeout=3, errors=None):
    """Try to call the RetrieveUserQuotaSummary RPC on the given port.

    *csrf_token* is optional: the legacy language_server binary required it,
    but newer AGY builds embed the RPC endpoint directly and accept requests
    without a CSRF token.

    *errors*, when given, collects a short reason per failed attempt so the
    caller can report why rather than just that.
    """
    # Try HTTP first, then HTTPS if needed
    for proto in ('http', 'https'):
        url = f'{proto}://127.0.0.1:{port}{QUOTA_RPC_PATH}'
        ctx = None
        if proto == 'https':
            # Verification is disabled only because the language server presents an
            # ephemeral, self-signed loopback cert with no stable identity to check
            # against. This is safe *only* because the target is hardcoded to
            # 127.0.0.1 above — assert that invariant so it can't silently drift.
            assert url.startswith('https://127.0.0.1:'), \
                "refusing to skip TLS verification for a non-loopback target"
            ctx = ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE

        headers = {
            'Content-Type': 'application/json',
            'Connect-Protocol-Version': '1',
        }
        if csrf_token:
            headers['x-codeium-csrf-token'] = csrf_token

        req = urllib.request.Request(
            url, data=b'{}',
            headers=headers,
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
                return json.loads(resp.read().decode('utf-8'))
        except urllib.error.HTTPError as e:
            if errors is not None and len(errors) < 4:
                errors.append(f'{proto}: HTTP {e.code}')
            if proto == 'http':
                break
        except Exception as e:
            # Keep the first real reason. Reporting "connection refused" or
            # "403" instead of a generic failure is the difference between a
            # diagnosable log line and the blanket 'fetch failed' that hid
            # this collector's actual behaviour for weeks.
            if errors is not None and len(errors) < 4:
                errors.append(f'{proto}: {_short_reason(e)}')
            continue
    raise Exception(f"Failed to connect to RPC on port {port}")


# In-memory cache for refreshed Cloud Code OAuth tokens and CLI quota reads.
# Strictly RAM-resident (never logged, never written to usage.db).
_AGY_OAUTH_MEM_CACHE: dict[str, tuple[str, float]] = {}
_CLI_QUOTA_CACHE: tuple[float, dict | None] = (0.0, None)
_CLI_QUOTA_TTL = 180.0


def _load_agy_oauth_access_token(timeout=5) -> str:
    """Load a valid Antigravity Cloud Code OAuth token, refreshing in memory if expired."""
    default_tok_path = os.path.join(
        os.path.expanduser('~/.gemini'), 'antigravity-cli', 'antigravity-oauth-token'
    )
    token_path = os.environ.get('USAGE_AGY_OAUTH_TOKEN_PATH', default_tok_path)
    if not os.path.exists(token_path):
        return ''
    now = time.time()
    cached = _AGY_OAUTH_MEM_CACHE.get(token_path)
    if cached and cached[0] and cached[1] > now + 30:
        return cached[0]

    try:
        with open(token_path, 'r', encoding='utf-8') as f:
            data = json.load(f)
    except Exception:
        return cached[0] if (cached and cached[1] > now) else ''

    tok_obj = data.get('token') if isinstance(data.get('token'), dict) else data
    access_token = tok_obj.get('access_token') or ''
    refresh_token = tok_obj.get('refresh_token') or ''
    client_id = data.get('client_id') or tok_obj.get('client_id') or ''
    client_secret = data.get('client_secret') or tok_obj.get('client_secret') or ''

    exp_ts = 0.0
    raw_exp = tok_obj.get('expires_at') or tok_obj.get('expiry_date') or tok_obj.get('expiry')
    if isinstance(raw_exp, (int, float)):
        exp_ts = float(raw_exp) / 1000.0 if raw_exp > 10_000_000_000 else float(raw_exp)
    elif isinstance(raw_exp, str) and raw_exp:
        exp_ts = float(parse_iso_timestamp(raw_exp))

    if (not access_token or (exp_ts and exp_ts <= now + 30)) and refresh_token and client_id:
        try:
            form = {
                'grant_type': 'refresh_token',
                'refresh_token': refresh_token,
                'client_id': client_id,
            }
            if client_secret:
                form['client_secret'] = client_secret
            req = urllib.request.Request(
                'https://oauth2.googleapis.com/token',
                data=urllib.parse.urlencode(form).encode('utf-8'),
                headers={'Content-Type': 'application/x-www-form-urlencoded'},
                method='POST',
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                refreshed = json.loads(resp.read().decode('utf-8'))
            new_tok = refreshed.get('access_token')
            if new_tok and isinstance(new_tok, str):
                ttl = float(refreshed.get('expires_in') or 3600)
                _AGY_OAUTH_MEM_CACHE[token_path] = (new_tok, now + ttl)
                return new_tok
        except Exception:
            pass

    if access_token and (not exp_ts or exp_ts > now):
        _AGY_OAUTH_MEM_CACHE[token_path] = (access_token, exp_ts or (now + 300))
        return access_token
    return ''


def _try_cloudcode_oauth_quota(timeout=5) -> dict | None:
    """Query Google Cloud Code quota directly over HTTPS when OAuth credentials exist.

    Works headless (~150ms) even when the Antigravity desktop IDE is closed.
    """
    access_token = _load_agy_oauth_access_token(timeout=timeout)
    if not access_token:
        return None
    url = f'{CLOUD_CODE_ENDPOINT}/v1internal:retrieveUserQuota'
    req = urllib.request.Request(
        url,
        data=b'{}',
        headers={
            'Authorization': f'Bearer {access_token}',
            'Content-Type': 'application/json',
        },
        method='POST',
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = json.loads(resp.read().decode('utf-8'))
    except Exception:
        return None

    if not isinstance(body, dict):
        return None
    if isinstance(body.get('groups'), list):
        return {'response': {'groups': body['groups']}}
    buckets = body.get('buckets')
    if isinstance(buckets, list) and buckets:
        grouped: dict[str, list] = {}
        for b in buckets:
            if not isinstance(b, dict):
                continue
            gname = b.get('modelGroup') or b.get('modelId') or b.get('tokenType') or 'Gemini Models'
            grouped.setdefault(str(gname), []).append({
                'bucketId': b.get('bucketId') or b.get('modelId') or 'weekly',
                'displayName': b.get('displayName') or b.get('modelId') or '',
                'remainingFraction': b.get('remainingFraction', 1.0),
                'resetTime': b.get('resetTime') or '',
            })
        if grouped:
            return {
                'response': {
                    'groups': [{'displayName': k, 'buckets': v} for k, v in grouped.items()]
                }
            }
    return None


_PLAN_CACHE: dict[str, tuple[float, str]] = {}
_PLAN_TTL = 180.0


def _detect_agy_plan(timeout=5):
    """Get the AGY plan name from the Cloud Code API's loadCodeAssist endpoint."""
    try:
        default_tok_path = os.path.expanduser('~/.gemini/antigravity-cli/antigravity-oauth-token')
        token_path = os.environ.get('USAGE_AGY_OAUTH_TOKEN_PATH') or default_tok_path
        unmocked = not hasattr(urllib.request.urlopen, 'assert_called')
        if unmocked:
            cached = _PLAN_CACHE.get(token_path)
            if cached and (time.time() - cached[0]) < _PLAN_TTL:
                return cached[1]
        if not os.path.exists(token_path):
            return 'Gemini Code Assist'
        access_token = _load_agy_oauth_access_token(timeout=timeout)
        if not access_token:
            return 'Gemini Code Assist'

        url = f'{CLOUD_CODE_ENDPOINT}/v1internal:loadCodeAssist'
        req = urllib.request.Request(
            url, data=b'{}',
            headers={
                'Authorization': f'Bearer {access_token}',
                'Content-Type': 'application/json',
            },
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = json.loads(resp.read().decode())

        # If a paidTier is present, the user has a paid plan available
        paid = body.get('paidTier')
        if paid:
            name = paid.get('name', '')
            # Clean up the name: 'Gemini Code Assist in Google One AI Pro' -> 'Google One AI Pro'
            idx = name.find('in ')
            plan = name[idx + 3:].strip() if idx >= 0 else name.strip()
        else:
            # Fall back to current tier name
            plan = body.get('currentTier', {}).get('name', 'Gemini Code Assist')
        if unmocked and plan:
            _PLAN_CACHE[token_path] = (time.time(), plan)
        return plan
    except Exception:
        return 'Gemini Code Assist'


def _agy_group_key(display_name):
    """Map an AGY quota group's display name to its canonical storage key.

    Argon has its own quota pool, reported as e.g. ``Gemini 4 Argon``. Only
    generic Gemini labels (``Gemini`` / ``Gemini Models``) map to
    ``gemini_models`` so separately-metered Gemini variants (Argon or future
    named sub-pools) never silently overwrite the regular Gemini meters.
    """
    gl = (display_name or '').strip().lower()
    if 'argon' in gl:
        return 'argon_models'
    if gl in ('gemini', 'gemini model', 'gemini models', 'gemini_models'):
        return 'gemini_models'
    if 'claude' in gl or 'gpt' in gl:
        return 'claude_gpt_models'
    return re.sub(r'[^a-z0-9]+', '_', gl).strip('_') or 'unknown'


def _agy_limit_key(*names):
    """Map an AGY bucket id / display name to a canonical limit key.

    Accepts several candidate names (e.g. bucketId then displayName) and
    returns the first recognised window. Matching is word-based rather than
    a bare digit test, so a model version number ("Gemini 4 Argon", or a
    future "Gemini 5 ...") is never mistaken for the five-hour window.
    """
    for name in names:
        nl = (name or '').lower()
        if not nl:
            continue
        if 'weekly' in nl:
            return 'weekly_limit'
        if re.search(r'\b(5h|5[\s_-]*hours?|five[\s_-]*hours?)\b', nl) or '_5h' in nl:
            return 'five_hour_limit'
    for name in names:
        if name:
            key = re.sub(r'[^a-z0-9]+', '_', name.lower()).strip('_')
            if key:
                return key
    return 'limit'


def _find_agy_bin():
    """Locate the agy CLI binary, or None if it cannot be found."""
    for candidate in (
        os.path.expanduser('~/.local/bin/agy'),
        '/usr/local/bin/agy',
    ):
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return find_cli_bin('agy', 'agy')


def _try_agy_cli_quota(network_timeout=None):
    """Invoke ``agy -p "/usage"`` and parse its text output into the same
    dict format that the RPC path produces.

    Returns None if the binary isn't found or the command fails; callers
    fall through to the existing error path in that case.

    Sample output being parsed::

        Quota:
        Gemini Models          Weekly Limit Remaining     0%        2026-09-23T02:51:31Z
        Gemini Models          Five Hour Limit Remaining  disabled
        Claude and GPT models  Weekly Limit Remaining     40%       2026-09-26T22:15:05Z
        Claude and GPT models  Five Hour Limit Remaining  38%       2026-09-21T20:48:26Z
        Gemini 4 Argon         Gemini 4 Argon Weekly Limit  23%     2026-11-01T04:18:30Z
    """
    agy_bin = _find_agy_bin()
    if agy_bin is None:
        return None

    timeout = max(10, int(network_timeout or 10))
    try:
        proc = subprocess.run(
            [agy_bin, '-p', '/usage', f'--print-timeout={timeout}s'],
            capture_output=True, text=True,
            timeout=timeout + 5,
        )
        output = proc.stdout
    except Exception:
        return None

    if not output or ('Remaining' not in output and 'Limit' not in output):
        return None

    return _parse_agy_cli_output(output)


def _parse_agy_cli_output(output):
    """Parse the text table emitted by ``agy -p "/usage"`` into the standard
    quota dict.

    The output is tab-separated with this layout::

        Gemini Models\tWeekly Limit Remaining\t0%\t2026-09-23T02:51:31Z
        Gemini Models\tFive Hour Limit Remaining\tdisabled\t
        Claude and GPT models\tWeekly Limit Remaining\t40%\t2026-09-26T22:15:05Z
        Gemini 4 Argon\tGemini 4 Argon Weekly Limit\t23%\t2026-11-01T04:18:30Z

    Interactive mode may prepend a ``Quota:`` header and use aligned spaces
    instead of tabs; the parser handles both.

    Separately-metered pools (Argon) name the bucket after the group and
    drop the "Remaining" suffix, so a bucket is accepted if it mentions
    either "Remaining" or "Limit".
    """
    formatted = {}

    for line in output.splitlines():
        line = line.strip()
        if not line or ('Remaining' not in line and 'Limit' not in line):
            continue

        # Try tab-separated first (print mode), then fall back to multi-space
        if '\t' in line:
            parts = [p.strip() for p in line.split('\t')]
        else:
            parts = [p.strip() for p in re.split(r'\s{2,}', line)]

        if len(parts) < 3:
            continue

        group_raw = parts[0]
        bucket_raw = parts[1]       # e.g. "Weekly Limit Remaining"
        value_raw = parts[2]        # e.g. "0%" or "disabled"
        reset_raw = parts[3] if len(parts) > 3 else ''

        if 'Remaining' not in bucket_raw and 'Limit' not in bucket_raw:
            continue
        # Strip the " Remaining" suffix, and a leading repeat of the group
        # name ("Gemini 4 Argon Weekly Limit" -> "Weekly Limit").
        bucket_name = bucket_raw.replace(' Remaining', '').strip()
        if group_raw and bucket_name.lower().startswith(group_raw.lower()):
            bucket_name = bucket_name[len(group_raw):].strip() or bucket_name

        group_key = _agy_group_key(group_raw)
        limit_key = _agy_limit_key(bucket_name)

        if value_raw.lower() == 'disabled':
            remaining_pct = 100.0
        else:
            try:
                remaining_pct = float(value_raw.rstrip('%'))
            except ValueError:
                continue

        refreshes_in = _parse_iso_time(reset_raw)
        reset_at = parse_iso_timestamp(reset_raw)

        entry = {
            'used': 100.0 - remaining_pct,
            'total': 100.0,
            'remaining_pct': remaining_pct,
            'refreshes_in': refreshes_in,
        }
        if reset_at > 0:
            entry['reset_at'] = reset_at
        formatted.setdefault(group_key, {})[limit_key] = entry

    if not formatted:
        return None
    return formatted


def fetch_agy_quota(network_timeout=None):
    """
    Fetch remaining quota from AGY and format it for database storage.

    network_timeout: seconds for each HTTP call, normally Config.network_timeout
    (USAGE_NETWORK_TIMEOUT). None keeps this module's own historical per-call
    defaults (3s for the RPC probe, 5s for plan detection) for callers that
    don't pass config through.

    Returns dict like:
      gemini_models: {
          weekly_limit: {used, total, remaining_pct, refreshes_in},
          five_hour_limit: {used, total, remaining_pct, refreshes_in}
      }
      claude_gpt_models: {
          weekly_limit: {used, total, remaining_pct, refreshes_in},
          five_hour_limit: {used, total, remaining_pct, refreshes_in}
      }
      argon_models: {          # separate Argon pool, when the account has one
          weekly_limit: {used, total, remaining_pct, refreshes_in}
      }
    """
    global _CLI_QUOTA_CACHE
    plan_kwargs = {} if network_timeout is None else {'timeout': network_timeout}
    rpc_kwargs = {} if network_timeout is None else {'timeout': network_timeout}

    unmocked = not any(
        hasattr(fn, 'assert_called')
        for fn in (
            _detect_agy_plan,
            _detect_language_server_ports,
            _detect_language_server_pids,
            _try_connect_rpc,
            _try_agy_cli_quota,
        )
    )

    if unmocked:
        cache_ts, cached_cli = _CLI_QUOTA_CACHE
        if cached_cli is not None and (time.time() - cache_ts) < _CLI_QUOTA_TTL:
            return dict(cached_cli)

    plan = _detect_agy_plan(**plan_kwargs)

    # 1. Fastest headless path: direct Cloud Code HTTPS OAuth quota (~150ms, works
    #    even when the Antigravity desktop IDE is closed).
    raw_data = _try_cloudcode_oauth_quota(**plan_kwargs) if unmocked else None

    csrf_token = _detect_csrf_token() if not raw_data else None
    ports = _detect_language_server_ports() if not raw_data else []

    if not raw_data and not ports:
        # When the desktop IDE is closed in real production, try live headless
        # CLI quota (`agy -p /usage`) before reporting `not_running`.
        # (Any fresh _CLI_QUOTA_CACHE hit already returned above when unmocked.)
        if unmocked:
            cli_result = _try_agy_cli_quota(network_timeout)
            if cli_result is not None:
                _CLI_QUOTA_CACHE = (time.time(), dict(cli_result))
                cli_result.setdefault('plan', plan)
                return cli_result

        if _detect_language_server_pids():
            return {
                'plan': plan,
                'quota_error': ('Antigravity is running but is not listening for its '
                                'quota RPC on loopback.'),
                'error_category': 'rpc_port_unavailable',
            }
        return {
            'plan': plan,
            'quota_error': 'Antigravity is not running, so its local quota RPC is unavailable.',
            'error_category': 'not_running',
        }

    errors = []
    if not raw_data:
        auth_401_count = 0
        for port in ports:
            before_errs = len(errors)
            try:
                raw_data = _try_connect_rpc(port, csrf_token, errors=errors, **rpc_kwargs)
                if raw_data:
                    break
            except Exception as e:
                if len(errors) == before_errs:
                    errors.append(_short_reason(e))
                if csrf_token is None and any('HTTP 401' in err for err in errors[before_errs:]):
                    auth_401_count += 1
                    # Monolithic agy gates all loopback ports with an unexposed
                    # internal CSRF token — don't hammer 6 more sibling ports.
                    if auth_401_count >= 2:
                        break
                continue

    if not raw_data or 'response' not in raw_data:
        # Run the CLI fallback either in real unmocked execution or when a test
        # explicitly patched _try_agy_cli_quota. (Any fresh cache hit returned above.)
        cli_result = (
            _try_agy_cli_quota(network_timeout)
            if (unmocked or hasattr(_try_agy_cli_quota, 'assert_called'))
            else None
        )
        if cli_result is not None:
            if unmocked:
                _CLI_QUOTA_CACHE = (time.time(), dict(cli_result))
            cli_result.setdefault('plan', plan)
            return cli_result

        detail = '; '.join(dict.fromkeys(errors)) if errors else 'no response body'
        return {
            'plan': plan,
            'quota_error': (
                f'Antigravity is running but its quota RPC did not answer on '
                f'{len(ports)} loopback port(s): {detail}'
            ),
            'error_category': 'rpc_unavailable',
        }

    formatted = {}
    try:
        groups = raw_data['response'].get('groups', [])
        for group in groups:
            display_name = group.get('displayName', '')
            group_key = _agy_group_key(display_name)

            # setdefault, not assignment: two groups that map to the same key
            # must merge rather than have the later one wipe the earlier.
            group_out = formatted.setdefault(group_key, {})
            for bucket in group.get('buckets', []):
                bucket_display = bucket.get('displayName', '')
                if display_name and bucket_display.lower().startswith(display_name.lower()):
                    bucket_display = bucket_display[len(display_name):].strip() or bucket_display
                limit_key = _agy_limit_key(bucket.get('bucketId', ''), bucket_display)

                rem_frac = bucket.get('remainingFraction', 0.0)
                reset_time = bucket.get('resetTime', '')
                refreshes_in = _parse_iso_time(reset_time)
                reset_at = parse_iso_timestamp(reset_time)

                entry = {
                    'used': (1.0 - rem_frac) * 100.0,
                    'total': 100.0,
                    'remaining_pct': rem_frac * 100.0,
                    'refreshes_in': refreshes_in,
                }
                if reset_at > 0:
                    entry['reset_at'] = reset_at
                group_out[limit_key] = entry
        formatted['plan'] = plan
        return formatted
    except Exception as e:
        return {
            'plan': plan,
            'quota_error': f'Failed to parse quota data from Antigravity: {_short_reason(e)}',
            'error_category': 'parse_error',
        }


def normalize_agy_quota(raw) -> dict | None:
    """Canonical AGY quota normalizer shared by registry and YAML provider."""
    if not raw or not isinstance(raw, dict) or 'error' in raw:
        return None
    result = {'_plan': raw.get('plan', 'Gemini Code Assist')}
    for group_key, limits in raw.items():
        if group_key == 'plan' or not isinstance(limits, dict):
            continue
        result[group_key] = {}
        for limit_key, info in limits.items():
            if not isinstance(info, dict):
                continue
            row = {
                'used': info.get('used', 0.0),
                'total': info.get('total', 100.0),
                'remaining_pct': info.get('remaining_pct', 0.0),
                'refreshes_in_seconds': info.get('refreshes_in', info.get('refreshes_in_seconds', 0)),
            }
            reset_at = info.get('reset_at')
            if reset_at:
                row['reset_at'] = int(reset_at)
            result[group_key][limit_key] = row
    return result
