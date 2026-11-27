from datetime import datetime, timedelta, timezone
import os
import re
import shutil

_TZ_ABBREV_HOURS = {
    'UTC': 0, 'GMT': 0,
    'EST': -5, 'EDT': -4,
    'CST': -6, 'CDT': -5,
    'MST': -7, 'MDT': -6,
    'PST': -8, 'PDT': -7,
}
_NAMED_TZ_RE = re.compile(r'^(.+?)\s+([A-Za-z]{2,5})$')


def _parse_iso_datetime(t_str: str) -> datetime | None:
    """Parse an ISO-8601 or ``YYYY-MM-DD HH:MM[:SS] TZ`` timestamp into UTC."""
    if not t_str or not isinstance(t_str, str):
        return None
    s = t_str.strip()
    if not s:
        return None
    try:
        iso = s[:-1] + '+00:00' if s.endswith(('Z', 'z')) else s
        dt = datetime.fromisoformat(iso)
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        pass

    # Newer `agy -p /usage` builds format reset timestamps with a trailing
    # timezone abbreviation (e.g. "2026-11-24 17:24 CST").
    m = _NAMED_TZ_RE.match(s)
    if m:
        body, abbr = m.group(1).strip(), m.group(2).upper()
        tz = None
        local_now = datetime.now().astimezone()
        if local_now.tzname() == abbr and local_now.tzinfo is not None:
            tz = local_now.tzinfo
        elif abbr in _TZ_ABBREV_HOURS:
            tz = timezone(timedelta(hours=_TZ_ABBREV_HOURS[abbr]))
        if tz is not None:
            try:
                dt = datetime.fromisoformat(body)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=tz)
                return dt.astimezone(timezone.utc)
            except Exception:
                return None
    return None


def parse_iso_timestamp(t_str: str) -> int:
    """Parse an ISO-8601 timestamp string into Unix epoch seconds (0 on error)."""
    dt = _parse_iso_datetime(t_str)
    if dt is None:
        return 0
    ts = int(dt.timestamp())
    return ts if ts > 0 else 0


def parse_iso_seconds(t_str: str) -> int:
    """Calculate remaining seconds from an ISO timestamp string."""
    dt = _parse_iso_datetime(t_str)
    if dt is None:
        return 0
    diff = (dt - datetime.now(timezone.utc)).total_seconds()
    return max(0, int(diff))


def find_cli_bin(configured: str, default_name: str,
                 fallbacks: tuple[str, ...] = (),
                 which_fn=None) -> str | None:
    """Resolve a CLI executable, or None if it cannot be found.

    An explicitly configured value (other than *default_name*) is honoured as
    given; only the bare default name falls back to probing *fallbacks* after
    ``PATH`` so systemd units (which omit ``~/.local/bin``) still locate user
    installs without overriding a caller's explicit path.
    """
    which = which_fn or shutil.which
    configured = (configured or default_name).strip() or default_name

    if configured != default_name:
        if os.path.sep in configured:
            expanded = os.path.expanduser(configured)
            if os.path.isfile(expanded) and os.access(expanded, os.X_OK):
                return expanded
            return None
        return which(configured)

    found = which(default_name)
    if found:
        return found
    for candidate in fallbacks:
        expanded = os.path.expanduser(candidate)
        if os.path.isfile(expanded) and os.access(expanded, os.X_OK):
            return expanded
    return None
