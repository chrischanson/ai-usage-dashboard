import { state } from './state.js';
import { showError, showIntegrityWarning, hideIntegrityWarning } from './ui/banners.js';
import { renderEmptyState } from './ui/skeleton.js';
import { renderOverview } from './ui/kpis.js';
import { renderQuota } from './ui/quota.js';
import { renderHistoryChart, charts } from './charts.js';
import { setCadence, setIntegrityWarnings } from './ui/strip.js';
import { getSourceNames, getSourceDisplayName } from './sources.js';

export async function fetchIntegrity() {
    try {
        const resp = await fetch('/metrics');
        if (!resp.ok) return;
        const data = await resp.json();
        const integrity = data && data.integrity;
        if (integrity && integrity.ok === false) {
            showIntegrityWarning(integrity.warnings || []);
            setIntegrityWarnings(integrity.warnings || []);
        } else {
            hideIntegrityWarning();
            setIntegrityWarnings([]);
        }
    } catch (e) {
        // Integrity checks are best-effort; a failed fetch here shouldn't
        // block or clutter the main error banner used for usage data.
    }
}

export async function fetchLatest(signal) {
    const reqSource = state.currentSource;
    const opts = signal ? { signal } : undefined;
    try {
        let data;
        const deltasParam = state.mode === 'rate' ? '?deltas=true' : '';
        if (reqSource === 'combined') {
            const resp = await fetch('/api/usage/latest' + deltasParam, opts);
            if (!resp.ok) throw new Error('HTTP ' + resp.status);
            const raw = await resp.json();
            if (state.currentSource !== reqSource) return true;
            setCadence(raw._meta, null);
            const sourceNames = getSourceNames();
            
            // Newest poll cycle across all sources — used by refresh()
            // to decide whether the history series actually has new data.
            const cycleTss = sourceNames.map(name => (raw[name] || {}).cycle_ts).filter(v => v != null);
            state.latestObservedCycleTs = cycleTss.reduce((max, v) => (max == null || v > max) ? v : max, null);

            data = {
                sessions: 0,
                messages: 0,
                input_tokens: 0,
                output_tokens: 0,
                cache_read: 0,
                models: [],
                model_deltas: [],
                _modelDeltas: []
            };

            sourceNames.forEach(name => {
                const srcData = raw[name] || {};
                data.sessions += (srcData.sessions || 0);
                data.messages += (srcData.messages || 0);
                data.input_tokens += (srcData.input_tokens || 0);
                data.output_tokens += (srcData.output_tokens || 0);
                data.cache_read += (srcData.cache_read || 0);

                const modelsCumulative = (srcData.models || []).map(function(m) { return Object.assign({}, m, { source: name }); });
                data.models.push(...modelsCumulative);

                const deltas = (srcData.model_deltas || []).map(function(m) { return Object.assign({}, m, { source: name }); });
                data._modelDeltas.push(...deltas);
            });

            data.models.sort(function(a, b) {
                return ((b.input_tokens || 0) + (b.output_tokens || 0)) - ((a.input_tokens || 0) + (a.output_tokens || 0));
            });

            data._modelDeltas.sort(function(a, b) {
                return ((b.input_tokens || 0) + (b.output_tokens || 0)) - ((a.input_tokens || 0) + (a.output_tokens || 0));
            });
        } else {
            const resp = await fetch(`/api/usage/${reqSource}/latest` + deltasParam, opts);
            if (!resp.ok) throw new Error('HTTP ' + resp.status);
            const rawSource = await resp.json();
            if (state.currentSource !== reqSource) return true;
            setCadence(rawSource._meta, null);
            data = rawSource[reqSource] || rawSource;
            data._modelDeltas = data.model_deltas || [];
            data.models = data.models || [];
            state.latestObservedCycleTs = (data && data.cycle_ts != null) ? data.cycle_ts : null;
        }

        if (!data || Object.keys(data).length === 0) {
            state.cachedLatestOverview = null;
            renderEmptyState('overview');
            if (charts.modelChartInstance) {
                charts.modelChartInstance.destroy();
                charts.modelChartInstance = null;
            }
            return true;
        }
        state.cachedLatestOverview = data;
        if (state.timeRange === 'all') {
            renderOverview(data);
        }
        return true;
    } catch (e) {
        if (e && e.name === 'AbortError') return true;
        if (state.currentSource !== reqSource) return true;
        console.error('fetchLatest error');
        if (!state.cachedLatestOverview) {
            renderEmptyState('overview');
        }
        showError('Failed to load latest usage data. ' + (e.message || ''));
        // Unknown cycle_ts on failure — refresh() must treat this as "may
        // have changed" and fetch history anyway rather than freeze the charts.
        return false;
    }
}

export async function fetchWindowSummary(signal) {
    const reqSource = state.currentSource;
    const reqRange = state.timeRange;
    if (reqRange === 'all') {
        state.cachedWindowSummary = null;
        return;
    }
    const opts = signal ? { signal } : undefined;
    try {
        const url = reqSource === 'combined'
            ? '/api/usage/summary?range=' + encodeURIComponent(reqRange)
            : `/api/usage/${encodeURIComponent(reqSource)}/summary?range=` + encodeURIComponent(reqRange);
        const resp = await fetch(url, opts);
        if (!resp.ok) throw new Error('HTTP ' + resp.status);
        const summary = await resp.json();
        if (state.currentSource !== reqSource || state.timeRange !== reqRange) return;
        state.cachedWindowSummary = summary;
    } catch (e) {
        if (e && e.name === 'AbortError') return;
        if (state.currentSource !== reqSource || state.timeRange !== reqRange) return;
        state.cachedWindowSummary = null;
    }
}

export async function fetchHistory(signal) {
    const reqSource = state.currentSource;
    const reqRange = state.timeRange;
    const opts = signal ? { signal } : undefined;
    try {
        const rangeParam = '?range=' + encodeURIComponent(reqRange) + '&max_points=400';
        if (reqSource === 'combined') {
            const sourceNames = getSourceNames();
            let historyBySource = null;
            try {
                const batchResp = await fetch('/api/usage/history' + rangeParam + '&by_source=true', opts);
                if (batchResp.ok) {
                    const parsed = await batchResp.json();
                    if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) {
                        historyBySource = parsed;
                    }
                }
            } catch (err) {
                if (err && err.name === 'AbortError') return;
            }

            if (!historyBySource) {
                const results = await Promise.allSettled(
                    sourceNames.map(name => fetch(`/api/usage/${name}/history` + rangeParam, opts))
                );

                const parsedResults = await Promise.all(results.map(async (res) => {
                    if (res.status === 'fulfilled' && res.value.ok) {
                        try { return await res.value.json(); } catch (_) {}
                    }
                    return [];
                }));
                historyBySource = {};
                sourceNames.forEach((name, i) => {
                    historyBySource[name] = parsedResults[i] || [];
                });
            }
            if (state.currentSource !== reqSource || state.timeRange !== reqRange) return;

            const historyData = {};
            let latestTs = null;
            sourceNames.forEach((name) => {
                const rows = Array.isArray(historyBySource[name]) ? historyBySource[name] : [];
                historyData[name] = rows;
                if (rows.length > 0) {
                    const lastRowTs = rows[rows.length - 1].timestamp;
                    if (lastRowTs && (latestTs === null || lastRowTs > latestTs)) {
                        latestTs = lastRowTs;
                    }
                }
            });
            // Keep each source's full series intact rather than intersecting
            // timestamps across sources: an unconfigured or paused source has
            // fewer/older points, and intersecting wiped or froze every active
            // source's chart. charts.js forward-fills cumulative totals across
            // the unified timeline instead.
            state.latestCompleteTimestamp = latestTs;

            state.cachedHistory = historyData;
            renderHistoryChart(state.cachedHistory);
        } else {
            const resp = await fetch(`/api/usage/${reqSource}/history` + rangeParam, opts);
            if (!resp.ok) throw new Error('HTTP ' + resp.status);
            let data = await resp.json();
            if (state.currentSource !== reqSource || state.timeRange !== reqRange) return;
            state.cachedHistory = (data && data.length > 0) ? data : [];
            renderHistoryChart(state.cachedHistory);
        }
    } catch (e) {
        if (e && e.name === 'AbortError') return;
        console.error('fetchHistory error');
    }
}

export async function fetchQuota(force = false) {
    const reqSource = state.currentSource;
    try {
        let url = '/api/quota/latest';
        if (reqSource !== 'combined') {
            url = `/api/quota/${reqSource}/latest`;
        }
        if (force) {
            url += (url.includes('?') ? '&' : '?') + 'force=true';
        }
        const titleEl = document.getElementById('quota-title');
        if (titleEl) {
            if (reqSource === 'combined') {
                titleEl.textContent = 'Quota Limits';
            } else {
                titleEl.textContent = `${getSourceDisplayName(reqSource)} Quota Limits`;
            }
        }
        const resp = await fetch(url);
        if (!resp.ok) throw new Error('HTTP ' + resp.status);
        const data = await resp.json();
        if (state.currentSource !== reqSource) return;
        renderQuota(data, state.currentSource);
    } catch (e) {
        if (state.currentSource !== reqSource) return;
        console.error('fetchQuota error:', e);
        const container = document.getElementById('quota-cards');
        if (container) {
            // The request itself failed, so there is no fresher data to show.
            // Cards already on screen stay -- they are the last known good
            // reading, and blanking them loses information the user had.
            const hasCards = container.querySelector('.quota-group');
            if (hasCards) {
                let note = container.querySelector('.quota-fetch-error');
                if (!note) {
                    note = document.createElement('p');
                    note.className = 'quota-note quota-fetch-error';
                    note.setAttribute('role', 'status');
                    container.prepend(note);
                }
                note.textContent = 'Could not refresh — showing the last loaded values.';
            } else {
                container.innerHTML = '<div class="empty-state"><p>Failed to retrieve quota data.</p></div>';
            }
        }
    }
}
