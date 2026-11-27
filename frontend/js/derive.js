import { state } from './state.js';
import { filterByTimeRange, rowTimeMs } from './format.js';
import { getSourceNames } from './sources.js';

const OVERVIEW_FIELDS = ['sessions', 'messages', 'input_tokens', 'output_tokens', 'cache_read'];

// In combined view, align every source's window to the newest observation
// across all sources so a source that paused weeks ago does not contribute
// weeks-old usage to a "1d" or "1h" delta.
function maxCombinedEndMs(history, sourceNames) {
    let maxEnd = null;
    for (const name of sourceNames) {
        const rows = history[name];
        if (!Array.isArray(rows) || !rows.length) continue;
        const t = rowTimeMs(rows[rows.length - 1]);
        if (Number.isFinite(t) && (maxEnd === null || t > maxEnd)) maxEnd = t;
    }
    return maxEnd;
}

export function computeOverviewFromHistory(history, range) {
    if (range === 'all' || !history) return null;
    function sourceDelta(data, refEndMs) {
        if (!data || data.length < 2) return null;
        const filtered = refEndMs != null
            ? filterByTimeRange(data, range, refEndMs)
            : filterByTimeRange(data, range);
        if (filtered.length < 2) return null;
        const first = filtered[0];
        const last = filtered[filtered.length - 1];
        const delta = {};
        for (const f of OVERVIEW_FIELDS) delta[f] = Math.max(0, (last[f] || 0) - (first[f] || 0));
        return delta;
    }
    if (state.currentSource === 'combined') {
        const sourceNames = getSourceNames();
        const refEndMs = maxCombinedEndMs(history, sourceNames);
        const overview = Object.fromEntries(OVERVIEW_FIELDS.map(f => [f, 0]));
        for (const name of sourceNames) {
            const delta = sourceDelta(history[name], refEndMs);
            if (delta) {
                for (const f of OVERVIEW_FIELDS) overview[f] += delta[f];
            }
        }
        return overview;
    }
    return sourceDelta(history, null) || null;
}

export function computeModelsFromHistory(history, range) {
    if (range === 'all' || !history) return null;
    function sourceModels(data, refEndMs) {
        if (!data || data.length < 2) return null;
        const filtered = refEndMs != null
            ? filterByTimeRange(data, range, refEndMs)
            : filterByTimeRange(data, range);
        if (filtered.length < 2) return null;
        const last = filtered[filtered.length - 1];

        // Baseline each model at its EARLIEST reading inside the window, not at
        // the window's first cycle. A model that starts being reported partway
        // through is absent from cycle 0, and treating that absence as a zero
        // baseline charges its entire lifetime total to this window — one model
        // showed 19.89M of "usage in the last day" against a real daily total
        // of 3.08M. Only growth observed inside the window counts.
        const firstModels = {};
        for (const row of filtered) {
            (row.models || []).forEach(function(m) {
                if (!(m.model_name in firstModels)) firstModels[m.model_name] = m;
            });
        }
        const deltas = [];
        (last.models || []).forEach(function(m) {
            const prev = firstModels[m.model_name] || {};
            const dm = {
                model_name: m.model_name,
                messages: Math.max(0, (m.messages || 0) - (prev.messages || 0)),
                input_tokens: Math.max(0, (m.input_tokens || 0) - (prev.input_tokens || 0)),
                output_tokens: Math.max(0, (m.output_tokens || 0) - (prev.output_tokens || 0)),
                cost: Math.max(0, (m.cost || 0) - (prev.cost || 0)),
            };
            if (dm.messages > 0 || dm.input_tokens > 0 || dm.output_tokens > 0) {
                deltas.push(dm);
            }
        });
        return deltas.length > 0 ? deltas : null;
    }
    if (state.currentSource === 'combined') {
        const combined = [];
        const sourceNames = getSourceNames();
        const refEndMs = maxCombinedEndMs(history, sourceNames);
        sourceNames.forEach(name => {
            const models = sourceModels(history[name], refEndMs);
            (models || []).forEach(m => {
                combined.push(Object.assign({}, m, { source: name }));
            });
        });
        return combined.sort(function(a, b) {
            return ((b.input_tokens || 0) + (b.output_tokens || 0)) - ((a.input_tokens || 0) + (a.output_tokens || 0));
        });
    }
    return sourceModels(history, null) || [];
}
