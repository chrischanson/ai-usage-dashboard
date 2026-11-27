import { state, HISTORY_STALE_MS, hasValidHistory } from './state.js';
import { showError, hideError, setStatus, setRetryHandler } from './ui/banners.js';
import { showLoadingSkeleton, hideAllSkeletons } from './ui/skeleton.js';
import { renderOverview } from './ui/kpis.js';
import { renderModels, renderSortedModels, refreshModels } from './ui/table.js';
import { fetchLatest, fetchHistory, fetchWindowSummary, fetchQuota, fetchIntegrity } from './api.js';
import { computeOverviewFromHistory } from './derive.js';
import { renderHistoryChart, renderModelChart, charts } from './charts.js';
import { render as renderCycleStrip } from './ui/strip.js';
import { ready as sourcesReady, getSources } from './sources.js';
import { resetCache, TOKENS } from './colors.js';

let refreshSeq = 0;
let rangeAbort = null;

// Main refresh function - called by various event handlers
export async function refresh(force = false) {
    if (state.offline) return;
    if (rangeAbort) {
        rangeAbort.abort();
        rangeAbort = null;
    }
    const seq = ++refreshSeq;
    hideError();
    const now = Date.now();
    const eagerHistory = force
        || !state.cachedHistory
        || (now - state.lastHistoryFetchTime) > HISTORY_STALE_MS;

    if (eagerHistory) {
        // Initial load, tab switch, or manual refresh: fire all independent
        // endpoints in parallel instead of waiting on a sequential waterfall.
        const tasks = [
            fetchLatest(),
            fetchQuota(force),
            fetchHistory(),
            fetchIntegrity(),
        ];
        if (state.timeRange !== 'all') {
            tasks.push(fetchWindowSummary());
        }
        await Promise.all(tasks);
        if (seq !== refreshSeq) return;
        state.lastHistoryCycleTs = state.latestObservedCycleTs;
        state.lastHistoryFetchTime = now;
    } else {
        // Background 60s tick: check lightweight /latest first (~1.5 ms) so
        // history, summary, and integrity are skipped when no new poll landed.
        const latestOk = await fetchLatest();
        if (seq !== refreshSeq) return;
        const needHistory = !latestOk
            || state.latestObservedCycleTs == null
            || state.latestObservedCycleTs !== state.lastHistoryCycleTs;
        const pending = [fetchQuota(false)];
        if (needHistory) {
            pending.push(fetchIntegrity(), fetchHistory());
            if (state.timeRange !== 'all') {
                pending.push(fetchWindowSummary());
            }
        }
        await Promise.all(pending);
        if (seq !== refreshSeq) return;
        if (needHistory) {
            state.lastHistoryCycleTs = state.latestObservedCycleTs;
            state.lastHistoryFetchTime = now;
        }
    }

    if (state.timeRange !== 'all') {
        const overview = (state.cachedWindowSummary && state.cachedWindowSummary.overview)
            || (state.cachedHistory ? computeOverviewFromHistory(state.cachedHistory, state.timeRange) : null)
            || state.cachedLatestOverview;
        if (overview) renderOverview(overview);
    }
    await refreshModels();
    if (seq !== refreshSeq) return;
    state.lastFetchTime = Date.now();
    renderCycleStrip(state.cachedHistory);
    document.getElementById('last-updated').textContent =
        'updated ' + new Date().toLocaleTimeString();
    hideAllSkeletons();
}

async function refreshRange() {
    if (state.offline) return;
    if (rangeAbort) rangeAbort.abort();
    const ctrl = typeof AbortController !== 'undefined' ? new AbortController() : null;
    rangeAbort = ctrl;
    const signal = ctrl ? ctrl.signal : undefined;

    const seq = ++refreshSeq;
    hideError();
    const tasks = [fetchHistory(signal)];
    if (state.timeRange !== 'all') {
        tasks.push(fetchWindowSummary(signal));
    } else if (!state.cachedLatestOverview) {
        tasks.push(fetchLatest(signal));
    } else {
        state.cachedWindowSummary = null;
        renderOverview(state.cachedLatestOverview);
    }
    await Promise.all(tasks);
    if (seq !== refreshSeq || (signal && signal.aborted)) return;
    state.lastHistoryFetchTime = Date.now();
    if (state.timeRange !== 'all') {
        const overview = (state.cachedWindowSummary && state.cachedWindowSummary.overview)
            || (state.cachedHistory ? computeOverviewFromHistory(state.cachedHistory, state.timeRange) : null)
            || state.cachedLatestOverview;
        if (overview) renderOverview(overview);
    }
    await refreshModels();
    if (seq !== refreshSeq || (signal && signal.aborted)) return;
    renderCycleStrip(state.cachedHistory);
    hideAllSkeletons();
}

// One orchestrated moment on source change: the main region cross-fades and
// settles. Restarting the animation needs a reflow between remove and add, or
// the class change coalesces and nothing plays. Skipped entirely under
// prefers-reduced-motion — the CSS also zeroes it, this just avoids the churn.
function playSourceSwitch() {
    const main = document.getElementById('panel-main');
    if (!main) return;
    if (window.matchMedia('(prefers-reduced-motion: reduce)').matches) return;
    main.classList.remove('source-switching');
    void main.offsetWidth;
    main.classList.add('source-switching');
}

document.addEventListener('DOMContentLoaded', async () => {
    await sourcesReady;

    // The token/color caches in colors.js are populated lazily on first
    // access, but any earlier call to TOKENS() or COLORS[…] — even from
    // another DOMContentLoaded listener that registered before this one —
    // would have seen getSources() return [] (the async fetch hadn't
    // resolved yet) and permanently cached tokens WITHOUT source colors.
    // Flushing here guarantees the next access rebuilds them with the
    // full source list.
    resetCache();
    if (typeof Chart !== 'undefined') {
        Chart.defaults.color = TOKENS().inkDim;
    }
    
    // dynamically create tabs
    const tabsContainer = document.getElementById('source-tabs');
    const sources = getSources();
    sources.forEach(src => {
        const btn = document.createElement('button');
        btn.className = 'tab';
        btn.dataset.source = src.name;
        btn.id = `tab-${src.name}`;
        btn.role = 'tab';
        btn.setAttribute('aria-selected', 'false');
        btn.setAttribute('aria-controls', 'panel-main');
        btn.textContent = src.display_name;
        tabsContainer.appendChild(btn);
    });

    setRetryHandler(refresh);
    // Try to restore time range from localStorage
    try {
        state.timeRange = localStorage.getItem('dashboard_timeRange') || 'all';
    } catch (e) {
        console.warn('localStorage is not accessible:', e);
    }

    // Restore time range active button state
    document.querySelectorAll('.range-btn').forEach(btn => {
        if (btn.dataset.range === state.timeRange) {
            btn.classList.add('active');
        } else {
            btn.classList.remove('active');
        }
    });

    // Setup theme switcher (Bright Vivid Light <-> Vivid Midnight Dark)
    const themeToggleBtn = document.getElementById('theme-toggle');
    const themeTextEl = document.getElementById('theme-text');
    function syncThemeUi() {
        const current = document.documentElement.dataset.theme === 'dark' ? 'dark' : 'light';
        if (themeTextEl) {
            themeTextEl.textContent = current === 'dark' ? 'Midnight' : 'Light';
        }
        if (themeToggleBtn) {
            themeToggleBtn.setAttribute(
                'aria-label',
                current === 'dark' ? 'Switch to Bright Vivid Light theme' : 'Switch to Vivid Midnight Dark theme'
            );
        }
    }
    syncThemeUi();
    if (themeToggleBtn) {
        themeToggleBtn.addEventListener('click', () => {
            const nextTheme = document.documentElement.dataset.theme === 'dark' ? 'light' : 'dark';
            document.documentElement.dataset.theme = nextTheme;
            try {
                localStorage.setItem('dashboard_theme', nextTheme);
            } catch (e) {
                console.warn('localStorage is not accessible:', e);
            }
            syncThemeUi();
            resetCache();
            if (typeof Chart !== 'undefined') {
                Chart.defaults.color = TOKENS().inkDim;
            }
            if (hasValidHistory()) renderHistoryChart(state.cachedHistory);
            refreshModels();
        });
    }

    // Setup refresh button
    const refreshBtn = document.getElementById('refresh-btn');
    const refreshText = document.getElementById('refresh-text');
    if (refreshBtn) {
        let refreshTimeout;
        refreshBtn.addEventListener('click', async () => {
            if (refreshBtn.disabled || state.offline) return;
            refreshBtn.disabled = true;
            refreshBtn.classList.remove('success');
            refreshBtn.classList.add('loading');
            if (refreshText) refreshText.textContent = 'Refreshing...';

            const minWait = new Promise(resolve => setTimeout(resolve, 600));

            try {
                state.lastHistoryFetchTime = 0;
                await Promise.all([refresh(true), minWait]);
                setStatus('live', 'Live');
                refreshBtn.classList.remove('loading');
                refreshBtn.classList.add('success');
                if (refreshText) refreshText.textContent = 'Refreshed!';
            } catch (err) {
                refreshBtn.classList.remove('loading');
                if (refreshText) refreshText.textContent = 'Refresh';
                refreshBtn.disabled = false;
                return;
            }

            clearTimeout(refreshTimeout);
            refreshTimeout = setTimeout(() => {
                refreshBtn.classList.remove('success');
                if (refreshText) refreshText.textContent = 'Refresh';
                refreshBtn.disabled = false;
            }, 1200);
        });
    }

    // --- Offline detection ---
    window.addEventListener('online', () => {
        state.offline = false;
        setStatus('live', 'Live');
        refresh();
    });
    window.addEventListener('offline', () => {
        state.offline = true;
        setStatus('offline', 'Offline');
        showError('You are offline. Data will refresh when connection is restored.');
    });

    // --- Tab switching ---
    document.querySelectorAll('.tab').forEach(btn => {
        btn.addEventListener('click', () => {
            document.querySelectorAll('.tab').forEach(b => {
                b.classList.remove('active');
                b.setAttribute('aria-selected', 'false');
            });
            btn.classList.add('active');
            btn.setAttribute('aria-selected', 'true');
            btn.focus();
            state.currentSource = btn.dataset.source;
            state.cachedHistory = null;
            state.cachedWindowSummary = null;
            state.cachedLatestOverview = null;
            hideError();
            showLoadingSkeleton();
            playSourceSwitch();
            refresh();
        });
        btn.addEventListener('keydown', (e) => {
            if (e.key === 'ArrowRight' || e.key === 'ArrowDown') {
                e.preventDefault();
                const tabs = Array.from(document.querySelectorAll('.tab'));
                const idx = tabs.indexOf(btn);
                const next = tabs[(idx + 1) % tabs.length];
                next.focus();
                next.click();
            } else if (e.key === 'ArrowLeft' || e.key === 'ArrowUp') {
                e.preventDefault();
                const tabs = Array.from(document.querySelectorAll('.tab'));
                const idx = tabs.indexOf(btn);
                const prev = tabs[(idx - 1 + tabs.length) % tabs.length];
                prev.focus();
                prev.click();
            }
        });
    });

    // --- Time range buttons ---
    document.querySelectorAll('.range-btn').forEach(btn => {
        btn.addEventListener('click', () => {
            document.querySelectorAll('.range-btn').forEach(b => b.classList.remove('active'));
            btn.classList.add('active');
            const newRange = btn.dataset.range;
            if (state.timeRange !== newRange) {
                state.timeRange = newRange;
                try {
                    localStorage.setItem('dashboard_timeRange', state.timeRange);
                } catch (e) {
                    console.warn('Failed to save to localStorage:', e);
                }
                state.cachedHistory = null;
                state.cachedWindowSummary = null;
                refreshRange();
            }
        });
    });

    // --- Mode toggle ---
    document.querySelectorAll('.mode-btn').forEach(btn => {
        btn.addEventListener('click', () => {
            document.querySelectorAll('.mode-btn').forEach(b => b.classList.remove('active'));
            btn.classList.add('active');
            state.mode = btn.dataset.mode;
            if (hasValidHistory()) renderHistoryChart(state.cachedHistory);
        });
    });

    // --- Table sort ---
    // Screen readers announce sort state from aria-sort, not from the arrow
    // glyph, so it has to track state.sortColumn/sortDirection on every change.
    function syncAriaSort() {
        document.querySelectorAll('#models-table th.sortable').forEach(th => {
            if (th.dataset.sort === state.sortColumn) {
                th.setAttribute('aria-sort', state.sortDirection === 'asc' ? 'ascending' : 'descending');
            } else {
                th.setAttribute('aria-sort', 'none');
            }
        });
    }

    document.querySelectorAll('#models-table th.sortable').forEach(th => {
        // A clickable <th> is not focusable or operable by keyboard on its own.
        if (!th.hasAttribute('tabindex')) th.setAttribute('tabindex', '0');
        const activate = () => {
            const col = th.dataset.sort;
            if (state.sortColumn === col) {
                state.sortDirection = state.sortDirection === 'asc' ? 'desc' : 'asc';
            } else {
                state.sortColumn = col;
                state.sortDirection = (col === 'model_name') ? 'asc' : 'desc';
            }
            syncAriaSort();
            renderSortedModels();
        };
        th.addEventListener('click', activate);
        th.addEventListener('keydown', (e) => {
            if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); activate(); }
        });
    });
    syncAriaSort();

    // --- Models instant filter ---
    const modelFilterInput = document.getElementById('model-filter');
    if (modelFilterInput) {
        modelFilterInput.addEventListener('input', () => {
            state.modelFilter = modelFilterInput.value;
            renderSortedModels();
        });
        modelFilterInput.addEventListener('keydown', (e) => {
            if (e.key === 'Escape' && modelFilterInput.value) {
                e.preventDefault();
                modelFilterInput.value = '';
                state.modelFilter = '';
                renderSortedModels();
            }
        });
    }

    // --- Initial load + auto-refresh every 60s ---
    if (state.offline) {
        setStatus('offline', 'Offline');
    }
    refresh();
    setInterval(() => {
        if (state.offline) return;
        if (document.visibilityState === 'hidden') return;
        const elapsed = (Date.now() - state.lastFetchTime) / 1000;
        if (elapsed > 120) {
            setStatus('stale', 'Stale');
        }
        refresh();
    }, 60_000);

    document.addEventListener('visibilitychange', () => {
        if (document.visibilityState === 'visible' && !state.offline) {
            refresh();
        }
    });
});
