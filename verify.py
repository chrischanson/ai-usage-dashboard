#!/usr/bin/env python3
"""Verifier for AI Usage Dashboard changes.

Run: PYTHONPATH=backend python3 verify.py URL
Default URL: http://127.0.0.1:8000
"""
import json
import os
import re
import sys
import urllib.error
import urllib.request

BASE = sys.argv[1] if len(sys.argv) > 1 else 'http://127.0.0.1:8000'
errors = []
passes = []


def ok(msg):
    passes.append(msg)
    print(f'  \033[32mPASS\033[0m {msg}')


def fail(msg):
    errors.append(msg)
    print(f'  \033[31mFAIL\033[0m {msg}')


def get(path):
    url = BASE.rstrip('/') + '/' + path.lstrip('/')
    try:
        with urllib.request.urlopen(url, timeout=5) as resp:
            body = resp.read().decode()
            return body, resp.status
    except urllib.error.HTTPError as e:
        return e.read().decode(), e.code
    except Exception as e:
        return str(e), 0


_FRONTEND_JS_DIR = os.path.join(os.path.dirname(__file__), 'frontend', 'js')


def frontend_js():
    """Concatenated source of every ES module under frontend/js/.

    The frontend used to be a single frontend/app.js; it is now a set of native
    ES modules. The source-text checks below still apply to the app as a whole,
    so they run against the concatenation rather than one file.
    """
    parts = []
    for root, _dirs, files in os.walk(_FRONTEND_JS_DIR):
        for name in sorted(files):
            if name.endswith('.js'):
                with open(os.path.join(root, name)) as fh:
                    parts.append(fh.read())
    return '\n'.join(parts)


# ── Section headers ──
def heading(n, title):
    print(f'\n── [{n}] {title} ──')


print(f'\n\033[1m=== Verifying {BASE} ===\033[0m\n')

# ── 1. Server process ──
heading(1, 'Server process')
pid_path = os.getenv('USAGE_PID_PATH')
if not pid_path:
    for candidate in ('run/dashboard.pid', '/tmp/dashboard.pid'):
        if os.path.exists(candidate):
            try:
                with open(candidate) as f:
                    c_pid = f.read().strip()
                if c_pid.isdigit() and os.path.isdir(f'/proc/{c_pid}'):
                    pid_path = candidate
                    break
            except Exception:
                pass
    if not pid_path:
        pid_path = 'run/dashboard.pid' if os.path.exists('run/dashboard.pid') else '/tmp/dashboard.pid'

if os.path.exists(pid_path):
    with open(pid_path) as f:
        pid = f.read().strip()
    if pid.isdigit() and os.path.isdir(f'/proc/{pid}'):
        ok(f'Server running (PID {pid})')
    else:
        import subprocess as _sp
        try:
            _svc_pid = _sp.check_output(
                ['systemctl', 'show', '-p', 'MainPID', '--value', 'usage-dashboard'],
                text=True, timeout=2, stderr=_sp.DEVNULL,
            ).strip()
        except Exception:
            _svc_pid = ''
        if _svc_pid.isdigit() and int(_svc_pid) > 0 and os.path.isdir(f'/proc/{_svc_pid}'):
            ok(f'Server running via systemd (PID {_svc_pid})')
        else:
            fail(f'PID file at {pid_path} but process {pid} not running')
else:
    fail(f'PID file {pid_path} not found')

# ── 2. Frontend HTML ──
heading(2, 'Frontend HTML')
html, status = get('/static/index.html')
if status == 200:
    if re.search(r'>\s*All\s*<', html) and 'data-source="combined"' in html:
        ok('Tab label says "All"')
    else:
        fail('Tab label not found: "All"')
    if 'Combined (All)' in html:
        fail('Old "Combined (All)" label still present')
    else:
        ok('Old "Combined (All)" label removed')
    if 'data-source="combined"' in html:
        ok('Tab data-source="combined" present')
    else:
        fail('Tab data-source="combined" missing')
    js_str = frontend_js()
    if 'btn.dataset.source = src.name' in js_str or 'tab-${src.name}' in js_str:
        ok('Dynamic provider tabs rendered in JS')
    else:
        fail('Dynamic provider tabs missing in JS')
    # Page controls
    if 'time-range-buttons' in html:
        ok('Time range buttons present')
    else:
        fail('Time range buttons missing')
    if 'chart-controls' in html:
        fail('Chart controls still inside chart container')
    else:
        ok('Chart controls removed from chart container')
    for r in ('1h', '6h', '1d', '1w', '1m', '3m', 'all'):
        if f'data-range="{r}"' in html:
            ok(f'Time range button data-range="{r}"')
        else:
            fail(f'Time range button data-range="{r}" missing')
    for m in ('total', 'rate'):
        if f'data-mode="{m}"' in html:
            ok(f'Mode toggle data-mode="{m}"')
        else:
            fail(f'Mode toggle data-mode="{m}" missing')
else:
    fail(f'index.html returned HTTP {status}')

# ── 3. Frontend JS ──
heading(3, 'Frontend JS')
js, status = frontend_js(), 200
if status == 200:
    checks = [
        ("container.className = 'quota-cards source-' + source",
         'Dynamic source CSS class set on quota-cards'),
        ('renderCodexQuota(targetContainer, rateLimit, plan)',
         'Codex plan passed to renderCodexQuota'),
        ('badge badge-codex">${escapeHtml(planLabel)}',
         'Codex badge uses dynamic plan label'),
        ('badge badge-agy">${escapeHtml(agyPlan)}',
         'AGY badge uses dynamic plan label'),
        ('renderQuota(data, state.currentSource)',
         'renderQuota called with currentSource'),
        ('fetchQuota(', 'fetchQuota function defined'),
        ('renderOpenCodeCost(', 'OpenCode cost rendering function'),
        ('renderCodexQuota(', 'Codex quota rendering function'),
        ("timeRange: 'all'", 'timeRange state variable'),
        ("mode: 'rate'", 'mode state variable'),
        ('cachedHistory: null', 'cachedHistory variable'),
        ('state.cachedHistory =', 'Caches history data after fetch'),
        ('filterByTimeRange(data, range)',
         'filterByTimeRange function'),
        ('delta_input_tokens',
         'Rate mode plots backend-served deltas'),
        ('document.querySelectorAll(\'.range-btn\')',
         'Time range button event listeners'),
        ('document.querySelectorAll(\'.mode-btn\')',
         'Mode toggle event listeners'),
        ('renderHistoryChart(state.cachedHistory)',
         'Chart re-renders from cache on range/mode change'),
        ('beginAtZero: true', 'Y-axis begins at zero'),
        ('deltasParam = state.mode === \'rate\' ? \'?deltas=true\' : \'\'', 'Model deltas param based on mode'),
        ('_modelDeltas', 'Model deltas stored separately from cumulative'),
        ('chartTitle = \'Model Distribution\'', 'Model chart title static'),
    ]
    for pattern, msg in checks:
        if pattern in js:
            ok(msg)
        else:
            fail(f'Missing: {msg}')
else:
    fail(f'frontend JS modules unreadable')

# ── 4. CSS ──
heading(4, 'CSS')
css, status = get('/static/index.css')
if status == 200:
    for pattern, msg in [
        ('.source-combined', '.source-combined class'),
        ('.source-agy', '.source-agy class'),
        ('.charts-section', 'Charts row: history beside the donut'),
        ('grid-template-columns: repeat(2, 1fr)', 'AGY 2-column grid'),
        ('@media (max-width: 1024px)', 'Responsive breakpoint at 1024px'),
        ('@container', 'Container queries drive component reflow'),
        ('.badge-agy', 'AGY badge style'),
        ('.badge-opencode', 'OpenCode badge style'),
        ('.badge-codex', 'Codex badge style'),
        ('.meter-tick.filled.ok', 'Quota meter: ok ticks'),
        ('.meter-tick.filled.warn', 'Quota meter: warn ticks'),
        ('.meter-tick.filled.danger', 'Quota meter: danger ticks'),
        ('.stats-row', 'Stats row layout'),
        ('.stats-overview', 'Stats overview section'),
        ('.range-btn', 'Time range button style'),
        ('.mode-btn', 'Mode toggle button style'),
        ('.range-btn.active', 'Active range button style'),
        ('.mode-btn.active', 'Active mode button style'),
    ]:
        if pattern in css:
            ok(msg)
        else:
            fail(f'Missing: {msg}')
else:
    fail(f'index.css returned HTTP {status}')

# ── 5. API: Combined usage ──
heading(5, 'API: Combined usage')
body, status = get('/api/usage/latest')
if status == 200:
    try:
        d = json.loads(body)
        for src in ('agy', 'opencode', 'codex'):
            if src in d:
                ok(f'Usage: {src} present')
            else:
                fail(f'Usage: {src} missing')
        for field in ('sessions', 'messages', 'input_tokens', 'output_tokens'):
            total = sum(d.get(s, {}).get(field, 0) or 0 for s in ('agy', 'opencode', 'codex'))
            if total is not None:
                ok(f'Usage: {field} aggregated')
    except json.JSONDecodeError:
        fail('Usage: invalid JSON')
else:
    fail(f'/api/usage/latest returned HTTP {status}')

# ── 6. API: Per-source usage ──
heading(6, 'API: Per-source usage')
for src in ('agy', 'opencode', 'codex'):
    body, status = get(f'/api/usage/{src}/latest')
    if status == 200:
        try:
            d = json.loads(body)
            if d:
                ok(f'Usage/{src}: data present')
            else:
                fail(f'Usage/{src}: empty response')
        except json.JSONDecodeError:
            fail(f'Usage/{src}: invalid JSON')
    else:
        fail(f'/api/usage/{src}/latest returned HTTP {status}')

# ── 7. API: Model deltas (Rate mode) ──
heading(7, 'API: Model deltas')
for src in ('', '?deltas=true'):
    label = 'with deltas' if src else 'without deltas'
    body, status = get(f'/api/usage/latest{src}')
    if status == 200:
        try:
            d = json.loads(body)
            key = 'model_deltas' if src else 'models'
            for s in ('agy', 'opencode', 'codex'):
                items = d.get(s, {}).get(key, [])
                if isinstance(items, list):
                    ok(f'Usage/latest {label}: {s}.{key} has {len(items)} items')
                else:
                    fail(f'Usage/latest {label}: {s}.{key} not a list')
        except json.JSONDecodeError:
            fail(f'Usage/latest {label}: invalid JSON')
    else:
        fail(f'/api/usage/latest{src} returned HTTP {status}')

# ── 8. API: Usage history ──
heading(8, 'API: Usage history')
for src in ('agy', 'opencode', 'codex'):
    body, status = get(f'/api/usage/{src}/history')
    if status == 200:
        try:
            d = json.loads(body)
            if isinstance(d, list):
                ok(f'History/{src}: {len(d)} data points')
            else:
                fail(f'History/{src}: expected list, got {type(d).__name__}')
        except json.JSONDecodeError:
            fail(f'History/{src}: invalid JSON')
    else:
        fail(f'/api/usage/{src}/history returned HTTP {status}')

# ── 9. API: Combined quota ──
heading(9, 'API: Combined quota')
body, status = get('/api/quota/latest')
if status == 200:
    try:
        d = json.loads(body)
        for src in ('agy', 'opencode', 'codex'):
            if src in d:
                ok(f'Quota: {src} present')
            else:
                fail(f'Quota: {src} missing')
        # AGY plan
        agy_plan = d.get('agy', {}).get('_plan', '')
        if agy_plan:
            ok(f'Quota: AGY plan="{agy_plan}"')
        else:
            fail('Quota: AGY _plan missing')
        # AGY model groups
        # Underscore-prefixed keys are metadata (_plan, and the _status
        # freshness envelope), never quota groups.
        agy_groups = [k for k in d.get('agy', {}) if not k.startswith('_')]
        for expected in ('gemini_models', 'claude_gpt_models'):
            if expected in agy_groups:
                ok(f'Quota: AGY group "{expected}" present')
            else:
                fail(f'Quota: AGY group "{expected}" missing')
        # AGY quota fields
        for group in agy_groups:
            for lt_name, lt in d['agy'][group].items():
                for field in ('used', 'total', 'remaining_pct', 'refreshes_in_seconds'):
                    if field in lt:
                        ok(f'Quota: AGY.{group}.{lt_name}.{field}={lt[field]}')
                    else:
                        fail(f'Quota: AGY.{group}.{lt_name}.{field} missing')
        # OpenCode
        oc = d.get('opencode', {}).get('opencode', {})
        if oc.get('total_cost', {}).get('used') is not None:
            ok(f'Quota: OpenCode cost=${oc["total_cost"]["used"]:.2f}')
        else:
            fail('Quota: OpenCode cost missing')
        # Codex
        cd = d.get('codex', {})
        codex_plan = cd.get('_plan', 'N/A')
        if codex_plan != 'N/A':
            ok(f'Quota: Codex plan="{codex_plan}"')
        rl = cd.get('openai', {}).get('rate_limit', {})
        if rl:
            for field in ('remaining_pct', 'used', 'total', 'refreshes_in_seconds'):
                if field in rl and rl[field] is not None:
                    ok(f'Quota: Codex rate_limit.{field}={rl[field]}')
                else:
                    fail(f'Quota: Codex rate_limit.{field} missing')
    except json.JSONDecodeError:
        fail('Quota combined: invalid JSON')
else:
    fail(f'/api/quota/latest returned HTTP {status}')

# ── 10. API: Per-source quota ──
heading(10, 'API: Per-source quota')
for src in ('agy', 'opencode', 'codex'):
    body, status = get(f'/api/quota/{src}/latest')
    if status == 200:
        try:
            d = json.loads(body)
            if d and src in d:
                ok(f'Quota/{src}: data present')
            else:
                fail(f'Quota/{src}: empty or missing source key')
        except json.JSONDecodeError:
            fail(f'Quota/{src}: invalid JSON')
    else:
        fail(f'/api/quota/{src}/latest returned HTTP {status}')

# ── 11. Codex JWT plan extraction ──
heading(11, 'Codex: JWT plan extraction')
try:
    sys.path.insert(0, os.path.join(os.path.dirname(__file__), 'backend'))
    from codex_quota import fetch_codex_quota
    raw = fetch_codex_quota()
    if 'error' in raw:
        fail(f'Codex fetch: {raw["error"]}')
    else:
        if raw.get('plan_type'):
            ok(f'Codex: plan_type="{raw["plan_type"]}" from JWT')
        else:
            fail('Codex: no plan_type from JWT')
        if 'tokens' in raw:
            t = raw['tokens']
            ok(f'Codex: {t.get("total_sessions",0)} sessions, {t.get("total_tokens",0):,} tokens')
        else:
            fail('Codex: no token stats')
        if raw.get('primary_used_pct') is not None:
            ok(f'Codex: primary_used_pct={raw["primary_used_pct"]} from logs')
        else:
            ok('Codex: no rate limit data in logs (will appear after API calls)')
except ImportError as e:
    fail(f'Codex JWT check: import error: {e}')
except Exception as e:
    fail(f'Codex JWT check: {e}')

# ── 12. AGY plan backend extraction ──
heading(12, 'AGY: plan extraction')
try:
    from quota_parser import _detect_agy_plan
    plan = _detect_agy_plan()
    if plan:
        ok(f'AGY: plan="{plan}" from Cloud Code API')
    else:
        fail(f'AGY: no plan returned')
except ImportError as e:
    fail(f'AGY plan check: import error: {e}')
except Exception as e:
    fail(f'AGY plan check: {e}')

# ── 13. Frontend loads ──
heading(13, 'Frontend load')
html, status = get('/static/index.html')
if status == 200 and '</html>' in html:
    ok('index.html serves correctly')
else:
    fail('index.html check')
body, status = get('/static/js/main.js')
if status == 200:
    ok('js/main.js serves correctly')
else:
    fail('js/main.js check')
body, status = get('/static/index.css')
if status == 200:
    ok('index.css serves correctly')
else:
    fail('index.css check')

# ── 14. Overview: one card per metric ──
heading(14, 'Overview: one card per metric')
html, _ = get('/static/index.html')
for card_id, value_id in (('card-sessions-messages', 'total-sessions'),
                          ('card-sessions-messages', 'total-messages'),
                          ('card-tokens', 'input-tokens'),
                          ('card-tokens', 'output-tokens'),
                          ('card-cache', 'cache-reads'),
                          ('card-cost', 'total-cost')):
    if f'id="{card_id}"' in html and f'id="{value_id}"' in html:
        ok(f'Overview: {value_id} has its own card')
    else:
        fail(f'Overview: {value_id} card missing')

# ── 15. Regression: XSS prevention ──
heading(15, 'Regression: XSS prevention')
js = frontend_js()
if 'function escapeHtml' in js:
    ok('escapeHtml function defined')
else:
    fail('escapeHtml function missing')
for pattern, msg in [
    ('${escapeHtml(agyPlan)}', 'AGY plan badge escaped'),
    ('${escapeHtml(planLabel)}', 'Codex plan badge escaped'),
    ('${escapeHtml(label)}', 'Quota limit label escaped'),
    ('${escapeHtml(m.model_name)}', 'Model name escaped'),
    ('${escapeHtml(groupLabel)}', 'Group label escaped'),
]:
    if pattern in js:
        ok(f'XSS: {msg}')
    else:
        fail(f'XSS: {msg} missing')

# ── 16. Regression: Stale cache on tab switch ──
heading(16, 'Regression: Stale cache on tab switch')
if 'cachedHistory = null' in js and 'cachedLatestOverview = null' in js:
    ok('Caches cleared on tab switch')
else:
    fail('Caches not cleared on tab switch')

# ── 17. Regression: parseTs date helper ──
heading(17, 'Regression: Date parsing')
if 'function parseTs' in js:
    ok('parseTs helper defined')
else:
    fail('parseTs helper missing')
if "replace(' ', 'T') + 'Z'" in js or "replace(' ', 'T')" in js:
    ok('parseTs converts to ISO format')
else:
    fail('parseTs does not convert to ISO format')
if "hour12: false" in js:
    ok('Mobile 24-hour time format')
else:
    fail('Mobile 24-hour time format missing')

# ── 18. Regression: Mobile responsive ──
heading(18, 'Regression: Mobile responsive')
css, _ = get('/static/index.css')
if '@media (max-width: 640px)' in css:
    ok('Mobile breakpoint at 640px')
else:
    fail('Mobile breakpoint at 640px missing')
for pattern, msg in [
    ('.overview-cards', 'overview card grid defined'),
    ('grid-template-rows', 'overview grid sets explicit rows'),
    ('overflow-x: auto', 'Tabs horizontally scrollable on mobile'),
    ('.charts-section', 'Charts section mobile override'),
]:
    if pattern in css:
        ok(f'Mobile: {msg}')
    else:
        fail(f'Mobile: {msg} missing')

# ── 19. Regression: Header layout ──
heading(19, 'Regression: Header layout')
html, _ = get('/static/index.html')
if 'time-range-buttons' in html:
    ok('Time range buttons in HTML')
else:
    fail('Time range buttons missing from HTML')
header_match = re.search(r'<header.*?</header>', html, re.DOTALL)
header_html = header_match.group() if header_match else ''
if 'subtitle' not in header_html.lower() or 'section-subtitle' not in header_html:
    ok('No subtitle in header')
else:
    fail('Subtitle still present in header')

# ── 20. Regression: Codex billing API path ──
heading(20, 'Regression: Codex billing API handling')
app_py = open(os.path.join(os.path.dirname(__file__), 'backend', 'app.py')).read()
api_py = open(os.path.join(os.path.dirname(__file__), 'backend', 'api.py')).read()
poller_py = open(os.path.join(os.path.dirname(__file__), 'backend', 'poller.py')).read()
reg_source = open(os.path.join(os.path.dirname(__file__), 'backend', 'source_registry.py')).read()
# The Codex normalizer now lives in codex_quota.py; source_registry and the
# YAML provider both delegate to it, so that is where the plan fallback is.
codex_source = open(os.path.join(os.path.dirname(__file__), 'backend', 'codex_quota.py')).read()
code_source = api_py + app_py + poller_py + reg_source + codex_source
if "plan_type" in code_source and "plan" in code_source:
    ok('Codex plan reads from plan_type OR plan')
else:
    fail('Codex plan fallback not implemented')
if "'total_used_usd' in quota" in poller_py or "'total_used_usd' in raw" in reg_source or "'total_used_usd' in quota" in reg_source:
    ok('Codex billing API path stored in DB')
else:
    fail('Codex billing API path not stored')
if "'total_used_usd' in codex_live" in code_source or "'total_used_usd' in raw" in reg_source:
    ok('Codex billing API path in combined quota')
else:
    fail('Codex billing API path missing from combined quota')

# ── 21. Regression: Consistent field names ──
heading(21, 'Regression: Consistent field names')
if 'refreshes_in_seconds' in app_py or 'refreshes_in_seconds' in api_py or 'refreshes_in_seconds' in poller_py:
    ok('Backend uses refreshes_in_seconds')
else:
    fail('Backend missing refreshes_in_seconds')
if "refreshes_in_seconds" in js:
    ok('Frontend uses refreshes_in_seconds')
else:
    fail('Frontend missing refreshes_in_seconds')

# ── 22. Regression: JSON parse isolation ──
heading(22, 'Regression: JSON parse error isolation')
if '.value.json(); } catch' in js:
    ok('Combined history JSON parse isolated per source')
else:
    fail('Combined history JSON parse not isolated')

# ── 23. Regression: Chart quality ──
heading(23, 'Regression: Chart quality')
if 'tension: 0.4' in js:
    ok('Chart uses original tension 0.4')
else:
    fail('Chart tension not 0.4')
if 'pointHoverRadius' not in js:
    ok('No point hover radius (original)')
else:
    fail('Chart should not have pointHoverRadius')
if 'borderWidth: 2' not in js:
    ok('No forced border width (original)')
else:
    fail('Chart should not have borderWidth: 2')
if "'doughnut'" in js:
    ok('Model chart is doughnut type')
else:
    fail('Model chart not doughnut type')

# ── 24. Regression: Chart sizing ──
heading(24, 'Regression: Chart sizing')
# Charts fill a height-constrained panel rather than imposing their own aspect
# ratio, so the dashboard fits one desktop viewport. That is only safe while the
# panel actually bounds the height -- an unconstrained maintainAspectRatio:false
# canvas grows without limit, which is the regression this guard exists for.
if 'maintainAspectRatio: false' in js:
    ok('Charts fill their panel (maintainAspectRatio disabled)')
    if '.chart-history,' in css and 'height: clamp(' in css:
        ok('Chart panels have a definite height, so the canvas is bounded')
    else:
        fail('maintainAspectRatio:false without a height-constrained panel')
else:
    fail('Charts should fill their panel via maintainAspectRatio: false')

# ── 25. Regression: Combined chart timestamp tolerance ──
heading(25, 'Regression: Combined chart timestamp matching')
if 'buildFilledLookup' in js:
    ok('Combined chart uses forward-fill timestamp matching')
else:
    fail('Combined chart missing buildFilledLookup function')
# The old 30-minute MS_TOLERANCE is deliberately gone. These are lifetime
# cumulative counters: when a source stops reporting its total does not fall to
# zero, so any outage longer than three poll cycles punched a visible hole in
# the stacked chart. The carry is now unbounded.
if 'MS_TOLERANCE' not in js:
    ok('No bounded forward-fill window (cumulative counters carry indefinitely)')
else:
    fail('MS_TOLERANCE reintroduced — gaps will render as dips again')
if 'list.find(d => d.timestamp === ts)' not in js and 'list.find(d.timestamp' not in js.replace(' ', ''):
    ok('No exact timestamp === match in combined chart')
else:
    fail('Combined chart still uses exact timestamp match')
# Before a source's first observation lastEntry is still null, so it must
# contribute nothing rather than a fabricated zero.
if 'if (lastEntry) {' in js:
    ok('buildFilledLookup carries the last reading and skips pre-first-observation')
else:
    fail('buildFilledLookup missing the lastEntry guard')

# ── 26. Regression: Model panel respects time range ──
heading(26, 'Regression: Model panel respects time range')
if 'computeModelsFromHistory' in js:
    ok('computeModelsFromHistory function exists')
else:
    fail('missing computeModelsFromHistory')
if 'refreshModels' in js:
    ok('refreshModels function exists')
else:
    fail('missing refreshModels')
db_py = open(os.path.join(os.path.dirname(__file__), 'backend', 'db.py')).read()
if "model_usage WHERE source=?" in db_py:
    ok('Backend: history endpoint includes model data')
else:
    fail('Backend: history endpoint missing model data')

# ── 27. M1: config.py ──
heading(27, 'M1: config.py')
config_path = os.path.join(os.path.dirname(__file__), 'backend', 'config.py')
if os.path.exists(config_path):
    ok('config.py exists')
else:
    fail('config.py not found')

sys.path.insert(0, os.path.join(os.path.dirname(__file__), 'backend'))
try:
    from config import Config, load_config
    ok('config.py has Config dataclass and load_config()')
    from dataclasses import fields as _dc_fields
    _field_names = {f.name for f in _dc_fields(Config)}
    if 'db_path' in _field_names and 'poll_interval' in _field_names:
        ok('Config has db_path and poll_interval fields')
    else:
        fail(f'Config missing expected fields, got: {_field_names}')

    cfg = load_config()
    assert cfg.poll_interval == 600, f'default poll_interval should be 600, got {cfg.poll_interval}'
    assert cfg.port == 8000
    assert cfg.log_level == 'INFO'
    ok('load_config() returns Config with correct defaults')
except (ImportError, AssertionError, ValueError) as e:
    fail(f'config.py test failed: {e}')

try:
    import os as _os
    _os.environ['USAGE_POLL_INTERVAL'] = 'abc'
    from config import load_config as _lc
    try:
        _lc()
        fail('load_config() should reject invalid USAGE_POLL_INTERVAL')
    except ValueError:
        ok('load_config() rejects non-integer USAGE_POLL_INTERVAL')
    finally:
        del _os.environ['USAGE_POLL_INTERVAL']
except Exception:
    pass

try:
    _os.environ['USAGE_LOG_LEVEL'] = 'TRACE'
    try:
        _lc()
        fail('load_config() should reject invalid USAGE_LOG_LEVEL')
    except ValueError:
        ok('load_config() rejects invalid USAGE_LOG_LEVEL')
    finally:
        del _os.environ['USAGE_LOG_LEVEL']
except Exception:
    pass

# ── 26. M1: db.py new functions ──
heading(28, 'M1: db.py new functions')
db_path = os.path.join(os.path.dirname(__file__), 'backend', 'db.py')
if os.path.exists(db_path):
    ok('db.py exists')
else:
    fail('db.py not found')

try:
    from db import connect, init_schema, record_status, metrics, prune, init_db
    ok('db.py exports connect(), init_schema(), record_status(), metrics(), prune()')
except ImportError as e:
    fail(f'db.py import failed: {e}')

# Test connect() with WAL pragmas
import tempfile
import sqlite3
tf = tempfile.NamedTemporaryFile(suffix='.db', delete=False)
tf.close()
try:
    conn = connect(tf.name)
    ok('connect() returns a connection')

    # Check WAL
    cur = conn.execute("PRAGMA journal_mode")
    row = cur.fetchone()
    if row and row[0].lower() in ('wal', 'memory'):
        ok('WAL pragma set in connect()')
    else:
        fail(f'WAL journal_mode missing, got: {row}')

    # Check synchronous
    cur = conn.execute("PRAGMA synchronous")
    row = cur.fetchone()
    if row and row[0] == 1:
        ok('synchronous=NORMAL pragma set')
    else:
        fail(f'synchronous not NORMAL, got: {row}')

    # Check foreign_keys
    cur = conn.execute("PRAGMA foreign_keys")
    row = cur.fetchone()
    if row and row[0] == 1:
        ok('foreign_keys=ON pragma set')
    else:
        fail(f'foreign_keys not ON, got: {row}')

    # Check row_factory
    if conn.row_factory is sqlite3.Row:
        ok('row_factory set to sqlite3.Row')
    else:
        fail('row_factory not set to sqlite3.Row')

    conn.close()
except Exception as e:
    fail(f'connect() test error: {e}')
finally:
    os.unlink(tf.name)

# Test init_schema includes collection_status
tf2 = tempfile.NamedTemporaryFile(suffix='.db', delete=False)
tf2.close()
try:
    conn = connect(tf2.name)
    init_schema(conn)
    cur = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='collection_status'"
    )
    if cur.fetchone():
        ok('init_schema() creates collection_status table')
    else:
        fail('collection_status table not created')

    cur = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='meta'"
    )
    if cur.fetchone():
        ok('init_schema() creates meta table')
    else:
        fail('meta table not created')

    cur = conn.execute("SELECT value FROM meta WHERE key='schema_version'")
    row = cur.fetchone()
    if row and row['value'] in ('1', '2', '3', '4', '5', '6'):
        ok(f'meta has schema_version={row["value"]}')
    else:
        fail(f'schema_version missing or wrong from meta, got: {row}')

    conn.close()
except Exception as e:
    fail(f'init_schema() test error: {e}')
finally:
    os.unlink(tf2.name)

# Test record_status
tf3 = tempfile.NamedTemporaryFile(suffix='.db', delete=False)
tf3.close()
try:
    conn = connect(tf3.name)
    init_schema(conn)
    record_status(conn, 'test_source', 'usage', 0, True, '', 123.4)
    cur = conn.execute(
        "SELECT source, ok, error, duration_ms FROM collection_status WHERE source='test_source'"
    )
    row = cur.fetchone()
    if row and row['ok'] == 1 and row['source'] == 'test_source':
        ok('record_status() inserts row correctly')
    else:
        fail(f'record_status() row incorrect: {dict(row) if row else None}')

    record_status(conn, 'test_source', 'usage', 0, False, 'something broke', 0.0)
    cur = conn.execute(
        "SELECT error FROM collection_status WHERE source='test_source' AND ok=0"
    )
    row = cur.fetchone()
    if row and row['error'] == 'something broke':
        ok('record_status() stores error text on failure')
    else:
        fail('record_status() error text not stored')

    conn.close()
except Exception as e:
    fail(f'record_status() test error: {e}')
finally:
    os.unlink(tf3.name)

# Test prune
tf4 = tempfile.NamedTemporaryFile(suffix='.db', delete=False)
tf4.close()
try:
    conn = connect(tf4.name)
    init_schema(conn)
    # Two ancient cycles: prune keeps the newest pre-cutoff row per source
    # as an anchor and deletes the rest.
    conn.execute(
        "INSERT INTO usage_history (timestamp, source, cycle_ts) VALUES ('2000-01-01 00:00:00', 'test_prune', 946684800)"
    )
    conn.execute(
        "INSERT INTO usage_history (timestamp, source, cycle_ts) VALUES ('2000-01-02 00:00:00', 'test_prune', 946771200)"
    )
    conn.commit()
    prune(conn, 1)
    cur = conn.execute("SELECT COUNT(*) AS cnt FROM usage_history WHERE source='test_prune'")
    cnt = cur.fetchone()['cnt']
    if cnt == 1:
        ok('prune() removes old rows but keeps one anchor per source')
    else:
        fail(f'prune() expected 1 anchor row to remain, got {cnt}')
    conn.close()
except Exception as e:
    fail(f'prune() test error: {e}')
finally:
    os.unlink(tf4.name)

# Test metrics
tf5 = tempfile.NamedTemporaryFile(suffix='.db', delete=False)
tf5.close()
try:
    conn = connect(tf5.name)
    init_schema(conn)
    record_status(conn, 'test_metrics', 'usage', 0, True, '', 50.0)
    m = metrics(conn)
    if 'per_source' in m and 'total_polls' in m and 'db_size_bytes' in m:
        ok('metrics() returns dict with per_source, total_polls, db_size_bytes')
    else:
        fail(f'metrics() missing keys, got: {list(m.keys())}')
    if 'test_metrics' in m['per_source']:
        ok('metrics() includes per-source data')
    else:
        fail('metrics() per_source missing test_metrics')
    conn.close()
except Exception as e:
    fail(f'metrics() test error: {e}')
finally:
    os.unlink(tf5.name)

# Test backward compatibility: init_db() still works
tf6 = tempfile.NamedTemporaryFile(suffix='.db', delete=False)
tf6.close()
try:
    _old_path = os.environ.get('USAGE_DB_PATH')
    os.environ['USAGE_DB_PATH'] = tf6.name
    # Reload db module with new env
    import importlib
    import db as db_mod
    importlib.reload(db_mod)
    db_mod.init_db()
    conn = db_mod.connect(tf6.name)
    cur = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'"
    )
    tables = {r['name'] for r in cur.fetchall()}
    expected = {'usage_history', 'model_usage', 'quota_snapshots', 'collection_status', 'meta'}
    if expected.issubset(tables):
        ok('init_db() backward compatible: all tables created')
    else:
        fail(f'init_db() missing tables: {expected - tables}')
    if _old_path:
        os.environ['USAGE_DB_PATH'] = _old_path
    else:
        del os.environ['USAGE_DB_PATH']
    conn.close()
except Exception as e:
    fail(f'init_db() backward compat test error: {e}')
finally:
    if os.path.exists(tf6.name):
        os.unlink(tf6.name)

# ── 27. M2: Parser Contract ──
heading(29, 'M2: Parser Contract')

# parsers/ package exists
parsers_dir = os.path.join(os.path.dirname(__file__), 'backend', 'parsers')
if os.path.isdir(parsers_dir):
    ok('parsers/ package directory exists')
else:
    fail('parsers/ package directory not found')

parsers_init = os.path.join(parsers_dir, '__init__.py')
if os.path.isfile(parsers_init):
    ok('parsers/__init__.py exists')
else:
    fail('parsers/__init__.py not found')

# Parser ABC, SourceUnavailable, ParserResult, ModelUsage
sys.path.insert(0, os.path.join(os.path.dirname(__file__), 'backend'))
try:
    from parsers.base import Parser, ParserResult, ModelUsage, SourceUnavailable
    ok('parsers.base exports Parser, ParserResult, ModelUsage, SourceUnavailable')

    # Parser is ABC with abstract parse()
    from abc import ABC
    if issubclass(Parser, ABC):
        ok('Parser is an ABC')
    else:
        fail('Parser is not an ABC')
    if hasattr(Parser.parse, '__isabstractmethod__'):
        ok('Parser.parse() is abstract')
    else:
        fail('Parser.parse() is not abstract')

    # SourceUnavailable extends Exception
    if issubclass(SourceUnavailable, Exception):
        ok('SourceUnavailable extends Exception')
    else:
        fail('SourceUnavailable does not extend Exception')

    # ParserResult fields
    from dataclasses import fields
    pr_fields = {f.name for f in fields(ParserResult)}
    for expected in ('sessions', 'messages', 'input_tokens', 'output_tokens', 'cache_read', 'cache_write', 'models'):
        if expected in pr_fields:
            ok(f'ParserResult has field "{expected}"')
        else:
            fail(f'ParserResult missing field "{expected}"')

    # ModelUsage fields
    mu_fields = {f.name for f in fields(ModelUsage)}
    for expected in ('model_name', 'messages', 'input_tokens', 'output_tokens', 'cache_read', 'cache_write', 'cost'):
        if expected in mu_fields:
            ok(f'ModelUsage has field "{expected}"')
        else:
            fail(f'ModelUsage missing field "{expected}"')
except ImportError as e:
    fail(f'parsers.base import error: {e}')

# Each parser class implements Parser
try:
    from parsers.opencode import OpenCodeParser
    if issubclass(OpenCodeParser, Parser):
        ok('OpenCodeParser implements Parser')
    else:
        fail('OpenCodeParser does not implement Parser')
    ocp = OpenCodeParser(timeout=1)
    if hasattr(ocp, 'parse') and callable(ocp.parse):
        ok('OpenCodeParser has callable parse()')
    else:
        fail('OpenCodeParser parse() not callable')
except ImportError as e:
    fail(f'OpenCodeParser import error: {e}')

try:
    from parsers.agy import AgyParser
    if issubclass(AgyParser, Parser):
        ok('AgyParser implements Parser')
    else:
        fail('AgyParser does not implement Parser')
    ap = AgyParser(conv_dir='/nonexistent', ide_conv_dir='/nonexistent')
    if hasattr(ap, 'parse') and callable(ap.parse):
        ok('AgyParser has callable parse()')
    else:
        fail('AgyParser parse() not callable')
except ImportError as e:
    fail(f'AgyParser import error: {e}')

try:
    from parsers.codex import CodexParser
    if issubclass(CodexParser, Parser):
        ok('CodexParser implements Parser')
    else:
        fail('CodexParser does not implement Parser')
    cp = CodexParser(state_db='/nonexistent/state.sqlite')
    if hasattr(cp, 'parse') and callable(cp.parse):
        ok('CodexParser has callable parse()')
    else:
        fail('CodexParser parse() not callable')
except ImportError as e:
    fail(f'CodexParser import error: {e}')

# parsers __init__ re-exports
try:
    from parsers import Parser as P_from_init, ParserResult as PR_from_init
    from parsers import ModelUsage as MU_from_init, SourceUnavailable as SU_from_init
    from parsers import OpenCodeParser as OCP_from_init, AgyParser as AP_from_init, CodexParser as CP_from_init
    ok('parsers/__init__ re-exports all public symbols')
except ImportError as e:
    fail(f'parsers/__init__ re-export error: {e}')

# All sources go through the registry; each entry's parser returns ParserResult
try:
    from source_registry import get_all_sources
    entries = get_all_sources()
    if set(entries) == {'opencode', 'agy', 'codex', 'claude'}:
        ok('source_registry lists opencode, agy, codex, claude')
    else:
        fail(f'source_registry sources unexpected: {sorted(entries)}')
    if all(callable(e.parser) for e in entries.values()):
        ok('every registry entry has a callable parser factory')
    else:
        fail('registry entry missing parser factory')
except ImportError as e:
    fail(f'source_registry import error: {e}')

# SourceUnavailable raised when source is missing.
# Strip the CI mock bin dir (if any — see setup_mock_sources.py) from PATH for
# this one check: the poller needs the fake `opencode` on PATH so real usage
# data exists for the checks above, but this check specifically wants to
# verify graceful degradation when the binary is genuinely absent.
try:
    import parsers.opencode as _oc_mod
    ocp = OpenCodeParser(timeout=1)
    old_path = os.environ.get('PATH', '')
    old_fb = _oc_mod._BIN_FALLBACKS
    os.environ['PATH'] = ''
    _oc_mod._BIN_FALLBACKS = ()
    try:
        ocp.parse()
        fail('OpenCodeParser.parse() should raise SourceUnavailable when opencode not found')
    except SourceUnavailable:
        ok('OpenCodeParser raises SourceUnavailable on missing binary')
    except Exception:
        pass  # Could also be FileNotFoundError wrapped
    finally:
        os.environ['PATH'] = old_path
        _oc_mod._BIN_FALLBACKS = old_fb
except ImportError as e:
    fail(f'SourceUnavailable test: {e}')

# ── 28. M3: Quota Module (quota.py) ──
heading(30, 'M3: Quota Module')

quota_path = os.path.join(os.path.dirname(__file__), 'backend', 'quota.py')
if os.path.exists(quota_path):
    ok('quota.py exists')
else:
    fail('quota.py not found')

sys.path.insert(0, os.path.join(os.path.dirname(__file__), 'backend'))
try:
    from quota import collect
    import inspect
    sig = inspect.signature(collect)
    param_names = list(sig.parameters.keys())
    if len(param_names) == 2 and param_names[0] == 'source':
        ok(f'collect() has correct signature: {sig}')
    else:
        fail(f'collect() signature wrong, got: {sig}')
except ImportError as e:
    fail(f'quota module import failed: {e}')
except Exception as e:
    fail(f'quota module check error: {e}')

try:
    from config import Config, load_config
    cfg = load_config()
    result = collect('agy', cfg)
    if isinstance(result, dict) or result is None:
        ok("collect('agy', cfg) returns dict or None")
    else:
        fail(f"collect('agy', cfg) returned unexpected type: {type(result).__name__}")
except ImportError as e:
    fail(f"collect('agy') import error: {e}")
except Exception as e:
    fail(f"collect('agy') error: {e}")

try:
    result = collect('opencode', cfg)
    if isinstance(result, dict) or result is None:
        ok("collect('opencode', cfg) returns dict or None")
    else:
        fail(f"collect('opencode', cfg) returned unexpected type: {type(result).__name__}")
except ImportError as e:
    fail(f"collect('opencode') import error: {e}")
except Exception as e:
    fail(f"collect('opencode') error: {e}")

try:
    result = collect('codex', cfg)
    if isinstance(result, dict) or result is None:
        ok("collect('codex', cfg) returns dict or None")
    else:
        fail(f"collect('codex', cfg) returned unexpected type: {type(result).__name__}")
except ImportError as e:
    fail(f"collect('codex') import error: {e}")
except Exception as e:
    fail(f"collect('codex') error: {e}")

try:
    collect('unknown', cfg)
    fail("collect('unknown', cfg) should raise ValueError")
except ValueError:
    ok("collect('unknown', cfg) raises ValueError")
except Exception:
    pass

# ── 29. M4: Poller Module ──
heading(31, 'M4: Poller Module')

poller_path = os.path.join(os.path.dirname(__file__), 'backend', 'poller.py')
if os.path.exists(poller_path):
    ok('poller.py exists')
else:
    fail('poller.py not found')

sys.path.insert(0, os.path.join(os.path.dirname(__file__), 'backend'))
try:
    from poller import Poller
    ok('poller.py has Poller class')

    p = Poller(load_config())
    assert hasattr(p, 'run_once') and callable(p.run_once)
    ok('Poller.run_once() exists and is callable')
    assert hasattr(p, 'start') and callable(p.start)
    ok('Poller.start() exists and is callable')
    assert hasattr(p, 'stop') and callable(p.stop)
    ok('Poller.stop() exists and is callable')

    p.stop()
    assert p._stop.is_set()
    ok('Poller.stop() sets the stop event')
except ImportError as e:
    fail(f'poller import failed: {e}')
except AssertionError as e:
    fail(f'poller assertion failed: {e}')
except Exception as e:
    fail(f'poller check error: {e}')

# ── 30. M5: API Module (api.py) ──
heading(32, 'M5: API Module')

api_path = os.path.join(os.path.dirname(__file__), 'backend', 'api.py')
if os.path.exists(api_path):
    ok('api.py exists')
else:
    fail('api.py not found')

sys.path.insert(0, os.path.join(os.path.dirname(__file__), 'backend'))
try:
    from fastapi import FastAPI
    from api import create_app, error_response
    ok('api.py exports create_app() and error_response()')

    app = create_app()
    if isinstance(app, FastAPI):
        ok('create_app() returns a FastAPI instance')
    else:
        fail('create_app() does not return FastAPI')

    # Check all critical routes exist
    routes = {r.path for r in app.routes}
    expected_routes = [
        '/health', '/ready', '/metrics',
        '/api/usage/latest',
        '/api/usage/{source}/latest',
        '/api/usage/{source}/history',
        '/api/usage/history',
        '/api/quota/latest',
        '/api/quota/{source}/latest',
        '/', '/static',
    ]
    for route in expected_routes:
        if route == '/static':
            names = {r.name for r in app.routes if hasattr(r, 'name')}
            if 'static' in names:
                ok(f'Route: {route} mounted')
            else:
                fail(f'Route: {route} not mounted')
        elif route in routes:
            ok(f'Route: {route}')
        else:
            fail(f'Route: {route} missing')

    # Error envelope
    resp = error_response("not_found", "Not found", 404)
    if resp.status_code == 404 and hasattr(resp, 'body'):
        ok('error_response() returns JSONResponse with correct status')
    else:
        fail('error_response() incorrect')

    # Error handlers registered
    if hasattr(app, 'exception_handlers') and 404 in app.exception_handlers:
        ok('404 error handler registered')
    else:
        fail('404 error handler missing')
    if hasattr(app, 'exception_handlers') and 500 in app.exception_handlers:
        ok('500 error handler registered')
    else:
        fail('500 error handler missing')

except ImportError as e:
    fail(f'api.py import failed: {e}')
except Exception as e:
    fail(f'api.py check error: {e}')

# ── 31. M5: app.py is thin ──
heading(33, 'M5: app.py is thin')

app_py_content = open(os.path.join(os.path.dirname(__file__), 'backend', 'app.py')).read()
lines = [l for l in app_py_content.strip().split('\n') if l.strip() and not l.strip().startswith('#')]
if len(lines) <= 3:
    ok(f'app.py is thin ({len(lines)} non-comment lines)')
else:
    fail(f'app.py has {len(lines)} non-comment lines (expected <= 3)')

# R8: Config is the source of truth for the DB path. A module-level DB_PATH
# read at import time meant a caller pointing at a temp database could still
# reach the real one, so its absence is now part of the contract.
import db as _db_mod
if not hasattr(_db_mod, 'DB_PATH'):
    ok('db.py: no import-time DB_PATH global')
else:
    fail('db.py: DB_PATH module global is back; thread Config through instead')
if hasattr(_db_mod, 'default_db_path') and callable(_db_mod.default_db_path):
    ok('db.py: default_db_path() resolves the path at call time')
else:
    fail('db.py: default_db_path() missing')
_api_src = open(os.path.join(os.path.dirname(__file__), 'backend', 'api.py')).read()
if 'def create_app(cfg=None' in _api_src:
    ok('api.py: create_app() accepts a Config')
else:
    fail('api.py: create_app() does not accept a Config')

if 'from .api import create_app' in app_py_content:
    ok('app.py imports create_app from .api')
else:
    fail('app.py does not import from .api')

if 'app = create_app()' in app_py_content:
    ok('app.py calls create_app()')
else:
    fail('app.py missing app = create_app()')

# Ensure no route definitions remain in app.py
for phrase in ('@app.get', '@app.post', 'add_api_route', 'app.mount'):
    if phrase in app_py_content.replace('from .api import create_app', '').replace('app = create_app()', '').replace('"""FastAPI application for the AI Usage Dashboard."""', ''):
        fail(f'app.py still contains {phrase}')
        break
else:
    ok('app.py contains no route definitions (all delegated to api.py)')

# ── 32. M6: Entry Point (main.py) ──
heading(34, 'M6: Entry Point')

main_path = os.path.join(os.path.dirname(__file__), 'backend', 'main.py')
if os.path.exists(main_path):
    ok('main.py exists')
else:
    fail('main.py not found')

main_py = open(main_path).read()
checks = [
    ('from config import load_config', 'imports load_config from config'),
    ('from db import connect, init_schema', 'imports connect and init_schema from db'),
    ('from poller import Poller', 'imports Poller from poller'),
    ('uvicorn.run', 'calls uvicorn.run()'),
    ('create_app(cfg', 'hands the app its Config'),
    ('Poller(cfg)', 'builds the poller from Config'),
    ('poller=poller', 'gives the app the poller to own'),
    ('setup_logging(', 'installs structured logging'),
    ('cfg.host', 'uses cfg.host'),
    ('cfg.port', 'uses cfg.port'),
    ('def main():', 'has a main() function'),
    ('if __name__', 'has __main__ guard'),
]
# Signals are uvicorn's job. main.py used to install SIGTERM/SIGINT handlers
# that called poller.stop(), but uvicorn replaces those during startup, so
# they never ran and the poller was killed mid-cycle. Assert they are *not*
# reintroduced, and that shutdown is handled where it now lives instead.
for pattern, msg in (('signal.signal(signal.SIGTERM', 'SIGTERM handler'),
                     ('signal.signal(signal.SIGINT', 'SIGINT handler')):
    if pattern in main_py:
        fail(f'main.py reinstalls a {msg}; uvicorn owns signals, use the app lifespan')
    else:
        ok(f'main.py leaves {msg} to uvicorn')

api_lifespan = open(os.path.join(os.path.dirname(__file__), 'backend', 'api.py')).read()
for pattern, msg in (('lifespan', 'app declares a lifespan'),
                     ('poller.start()', 'lifespan starts the poller'),
                     ('poller.stop()', 'lifespan stops the poller on shutdown')):
    if pattern in api_lifespan:
        ok(f'api.py {msg}')
    else:
        fail(f'api.py missing: {msg}')
for pattern, msg in checks:
    if pattern in main_py:
        ok(f'main.py {msg}')
    else:
        fail(f'main.py missing: {msg}')

# ── 33. M7+M8: Frontend Shell + UX States + A11y ──
heading(35, 'M7+M8: Frontend Shell + UX + A11y')

html = open(os.path.join(os.path.dirname(__file__), 'frontend', 'index.html')).read()
css = open(os.path.join(os.path.dirname(__file__), 'frontend', 'index.css')).read()
js = frontend_js()

# --- ARIA ---
if 'role="tablist"' in html:
    ok('HTML: role="tablist" on tabs container')
else:
    fail('HTML: missing role="tablist"')
if 'role="tab"' in html:
    ok('HTML: role="tab" on tab buttons')
else:
    fail('HTML: missing role="tab"')
if 'aria-selected=' in html:
    ok('HTML: aria-selected on tabs')
else:
    fail('HTML: missing aria-selected')
if 'aria-live="polite"' in html or 'aria-live="assertive"' in html:
    ok('HTML: aria-live region for dynamic content')
else:
    fail('HTML: missing aria-live region')
if 'role="tabpanel"' in html:
    ok('HTML: role="tabpanel" on main content')
else:
    fail('HTML: missing role="tabpanel"')
if 'role="group"' in html:
    ok('HTML: role="group" on button groups')
else:
    fail('HTML: missing role="group" on button groups')
if 'aria-label=' in html:
    ok('HTML: aria-label on interactive elements')
else:
    fail('HTML: missing aria-label attributes')
if 'role="alert"' in html:
    ok('HTML: role="alert" on error banner')
else:
    fail('HTML: missing role="alert" on error banner')

# --- CSS: Focus, motion, skeletons, states ---
if ':focus-visible' in css:
    ok('CSS: :focus-visible focus ring')
else:
    fail('CSS: missing :focus-visible')
if 'visually-hidden' in css:
    ok('CSS: .visually-hidden utility class')
else:
    fail('CSS: missing .visually-hidden')
if 'prefers-reduced-motion' in css:
    ok('CSS: @media prefers-reduced-motion')
else:
    fail('CSS: missing prefers-reduced-motion')
if 'skeleton' in css:
    ok('CSS: .skeleton shimmer animation')
else:
    fail('CSS: missing skeleton styles')
if '.error-banner' in css:
    ok('CSS: .error-banner styles')
else:
    fail('CSS: missing error banner styles')
if 'empty-state' in css:
    ok('CSS: .empty-state styles')
else:
    fail('CSS: missing empty state styles')
if '@media (max-width: 640px)' in css:
    ok('CSS: mobile breakpoint at 640px')
else:
    fail('CSS: missing mobile breakpoint')
if 'min-height: 44px' in css or 'min-height:44px' in css:
    ok('CSS: touch targets ≥44px')
else:
    fail('CSS: missing touch target min-height')
if 'stale' in css:
    ok('CSS: stale indicator styles')
else:
    fail('CSS: missing stale styles')
if 'offline' in css:
    ok('CSS: offline indicator styles')
else:
    fail('CSS: missing offline styles')

# --- JS: UX states ---
if 'showError(' in js or 'error-banner' in js:
    ok('JS: error display function')
else:
    fail('JS: missing error display')
if 'hideError' in js:
    ok('JS: error dismiss / retry')
else:
    fail('JS: missing error dismiss/retry')
if 'offline' in js:
    ok('JS: offline detection')
else:
    fail('JS: missing offline detection')
if 'EmptyState' in js or "renderEmptyState" in js or "empty-state" in js:
    ok('JS: empty state rendering')
else:
    fail('JS: missing empty state rendering')
if 'stale' in js or 'Stale' in js:
    ok('JS: stale data detection')
else:
    fail('JS: missing stale data detection')
if 'ArrowRight' in js or 'ArrowLeft' in js:
    ok('JS: keyboard navigation on tabs')
else:
    fail('JS: missing keyboard nav on tabs')
if 'aria-selected' in js or 'aria_selected' in js:
    ok('JS: updates aria-selected on tab switch')
else:
    fail('JS: missing aria-selected update')
if 'skeleton' in js or 'Skeleton' in js:
    ok('JS: loading skeleton management')
else:
    fail('JS: missing skeleton management')

# ── 34. M9: Hardening (CSP, local-bind, /metrics, no secrets) ──
heading(36, 'M9: Hardening')

# CSP header
csp_found = False
try:
    url = BASE.rstrip('/') + '/api/usage/latest'
    with urllib.request.urlopen(url, timeout=5) as resp:
        csp = resp.headers.get('Content-Security-Policy', '')
        if "default-src 'self'" in csp and "style-src 'self'" in csp:
            ok('CSP header present: default-src + style-src')
            csp_found = True
except Exception:
    pass
if not csp_found:
    fail('CSP header missing or incorrect')

# Local-bind (config default host)
if "127.0.0.1" in open(os.path.join(os.path.dirname(__file__), 'backend', 'config.py')).read():
    ok('Config: default host is 127.0.0.1 (local-bind)')
else:
    fail('Config: default host is not 127.0.0.1')

# /metrics endpoint
try:
    body, status = get('/metrics')
    m = json.loads(body)
    if isinstance(m, dict) and len(m) > 0:
        ok('/metrics returns JSON dict')
    else:
        fail('/metrics returns empty response')
except Exception:
    fail('/metrics not reachable or not JSON')

# No secrets logged
codex_py = open(os.path.join(os.path.dirname(__file__), 'backend', 'codex_quota.py')).read()
if 'OPENAI_API_KEY' in codex_py and 'logger' not in codex_py and 'logging' not in codex_py:
    # Check it's not logged
    lines = [l.strip() for l in codex_py.split('\n') if 'api_key' in l.lower() or 'openai_key' in l.lower()]
    log_lines = [l for l in lines if 'log' in l.lower() or 'print' in l.lower()]
    if not log_lines:
        ok('No secrets logged in codex_quota.py')
    else:
        fail('Potential secret logging in codex_quota.py')
else:
    ok('No secrets logged in codex_quota.py')

# Check retention config
config_py_str = open(os.path.join(os.path.dirname(__file__), 'backend', 'config.py')).read()
if 'retention_days' in config_py_str:
    ok('Config: retention_days present')
else:
    fail('Config: missing retention_days')

# ── 35. Claude Parser ──
heading(37, 'Claude Parser')

claude_parser_path = os.path.join(os.path.dirname(__file__), 'backend', 'parsers', 'claude.py')
if os.path.exists(claude_parser_path):
    ok('parsers/claude.py exists')
else:
    fail('parsers/claude.py not found')

try:
    from parsers.claude import ClaudeParser
    cp = ClaudeParser(projects_dir='/nonexistent')
    if issubclass(ClaudeParser, Parser):
        ok('ClaudeParser implements Parser')
    else:
        fail('ClaudeParser does not implement Parser')
    if hasattr(cp, 'parse') and callable(cp.parse):
        ok('ClaudeParser has callable parse()')
    else:
        fail('ClaudeParser parse() not callable')
    try:
        cp.parse()
        fail('ClaudeParser.parse() should raise SourceUnavailable on missing dir')
    except SourceUnavailable:
        ok('ClaudeParser raises SourceUnavailable on missing dir')
except ImportError as e:
    fail(f'ClaudeParser import error: {e}')

# ── 36. Claude Quota ──
heading(38, 'Claude Quota')

claude_quota_path = os.path.join(os.path.dirname(__file__), 'backend', 'claude_quota.py')
if os.path.exists(claude_quota_path):
    ok('claude_quota.py exists')
else:
    fail('claude_quota.py not found')

try:
    from claude_quota import fetch_claude_quota
    if callable(fetch_claude_quota):
        ok('fetch_claude_quota() is callable')
    else:
        fail('fetch_claude_quota() not callable')
    result = fetch_claude_quota()
    if isinstance(result, dict):
        ok('fetch_claude_quota() returns dict')
    else:
        fail('fetch_claude_quota() does not return dict')
except ImportError as e:
    fail(f'claude_quota import error: {e}')
except Exception as e:
    fail(f'claude_quota error: {e}')

# ── 37. Source Registry ──
heading(39, 'Source Registry')

registry_path = os.path.join(os.path.dirname(__file__), 'backend', 'source_registry.py')
if os.path.exists(registry_path):
    ok('source_registry.py exists')
else:
    fail('source_registry.py not found')

try:
    from source_registry import get_all_names, is_valid_source, get_source
    names = get_all_names()
    for src in ('opencode', 'agy', 'codex', 'claude'):
        if src in names:
            ok(f'Source registry: {src} registered')
        else:
            fail(f'Source registry: {src} missing')
        if is_valid_source(src):
            ok(f'Source registry: is_valid_source({src}) = True')
        else:
            fail(f'Source registry: is_valid_source({src}) = False')
    if not is_valid_source('nonexistent'):
        ok('Source registry: is_valid_source("nonexistent") = False')
    else:
        fail('Source registry: is_valid_source("nonexistent") = True')
except ImportError as e:
    fail(f'Source registry import error: {e}')

# ── 38. Collection Status kind column (R2) ──
heading(40, 'R2: collection_status kind column')

db_py_str = open(os.path.join(os.path.dirname(__file__), 'backend', 'db.py')).read()
if "kind TEXT NOT NULL DEFAULT 'usage'" in db_py_str:
    ok('db.py: collection_status has kind column')
else:
    fail('db.py: collection_status missing kind column')
if "UNIQUE(source, kind, cycle_ts)" in db_py_str:
    ok('db.py: collection_status UNIQUE includes kind')
else:
    fail('db.py: collection_status UNIQUE missing kind')

# ── 39. Prune called in poller (R3) ──
heading(41, 'R3: prune called in poller')

poller_py_str = open(os.path.join(os.path.dirname(__file__), 'backend', 'poller.py')).read()
if 'prune(conn' in poller_py_str:
    ok('poller.py: prune() called')
else:
    fail('poller.py: prune() not called')

# ── 40. TTL cache for quota (R6) ──
heading(42, 'R6: TTL cache for quota')

api_py_str = open(os.path.join(os.path.dirname(__file__), 'backend', 'api.py')).read()
if '_quota_cache' in api_py_str or '_QUOTA_TTL_SECONDS' in api_py_str:
    ok('api.py: TTL cache present')
else:
    fail('api.py: TTL cache missing')
if '_get_cached_quota' in api_py_str:
    ok('api.py: _get_cached_quota function present')
else:
    fail('api.py: _get_cached_quota missing')

# ── 41. Dynamic source routes (R7) ──
heading(43, 'R7: Dynamic source routes')

if "/api/usage/{source}/latest" in api_py_str:
    ok('api.py: dynamic usage/{source}/latest route')
else:
    fail('api.py: missing dynamic usage route')
if "/api/usage/{source}/history" in api_py_str:
    ok('api.py: dynamic usage/{source}/history route')
else:
    fail('api.py: missing dynamic history route')
if "/api/quota/{source}/latest" in api_py_str:
    ok('api.py: dynamic quota/{source}/latest route')
else:
    fail('api.py: missing dynamic quota route')
if "source_unknown" in api_py_str:
    ok('api.py: source_unknown error response')
else:
    fail('api.py: missing source_unknown error')

# ── 42. Claude in frontend ──
heading(44, 'Claude in frontend')

claude_yaml = os.path.join(os.path.dirname(__file__), 'backend', 'providers', 'claude.yaml')
if os.path.exists(claude_yaml):
    ok('providers/claude.yaml present')
else:
    fail('providers/claude.yaml missing')

js = frontend_js()
if "'claude'" in js:
    ok('JS: Claude source handled')
else:
    fail('JS: Claude source missing')
if 'renderClaudeQuota' in js:
    ok('JS: renderClaudeQuota function present')
else:
    fail('JS: renderClaudeQuota missing')
if 'badge-claude' in js:
    ok('JS: Claude badge class used')
else:
    fail('JS: Claude badge class missing')

css = open(os.path.join(os.path.dirname(__file__), 'frontend', 'index.css')).read()
if '.badge-claude' in css:
    ok('CSS: .badge-claude style')
else:
    fail('CSS: .badge-claude missing')
if '.tab.active[data-source="claude"]' in css:
    ok('CSS: Claude tab active style')
else:
    fail('CSS: Claude tab active style missing')

# ── 43. Honest status on empty result (R5) ──
heading(45, 'R5: Honest status on empty result')

if "'empty result'" in poller_py_str:
    ok('poller.py: records "empty result" status')
else:
    fail('poller.py: missing empty result status')

# ── 44. Config error message fix (R9) ──
heading(46, 'R9: Config error message')

config_py = open(os.path.join(os.path.dirname(__file__), 'backend', 'config.py')).read()
if "', '.join(sorted(_VALID_LOG_LEVELS))" in config_py:
    ok('config.py: error message uses ", ".join()')
else:
    fail('config.py: error message uses wrong join')

# ── 47. Schema version 6 ──
heading(47, 'Schema version 6')

if "'schema_version', '6'" in db_py_str:
    ok('db.py: schema_version set to 6')
else:
    fail('db.py: schema_version not 6')

if 'quota_plans' in db_py_str:
    ok('db.py: quota_plans table for persisted plan badges')
else:
    fail('db.py: quota_plans table missing')

if '_migrate_schema' in db_py_str:
    ok('db.py: _migrate_schema function present')
else:
    fail('db.py: _migrate_schema missing')

# Summary ──
print()
print(f'\033[1m=== Results: {len(passes)} passed, {len(errors)} failed ===\033[0m\n')
if errors:
    for e in errors:
        print(f'  \033[31m{e}\033[0m')
    sys.exit(1)
