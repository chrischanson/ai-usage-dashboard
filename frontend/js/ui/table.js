import { state, hasValidHistory } from '../state.js';
import { formatNum, formatCost, formatModelName, clampPct, escapeHtml } from '../format.js';
import { COLORS } from '../colors.js';
import { getSourceDisplayName } from '../sources.js';
import { setCard, renderEmptyState } from './skeleton.js';
import { computeModelsFromHistory } from '../derive.js';
import { renderModelChart, charts } from '../charts.js';

export function renderModels(models) {
    const tbody = document.getElementById('models-tbody');
    if (!tbody) return;
    if (!models || !models.length) {
        tbody.innerHTML = '<tr><td colspan="7" class="empty-state"><div class="empty-state-icon">&#128202;</div><p>No model usage data available.</p></td></tr>';
        const cards = document.getElementById('models-cards');
        if (cards) cards.innerHTML = '<div class="empty-state"><p>No model usage data available.</p></div>';
        const countEl = document.getElementById('models-count');
        if (countEl) countEl.textContent = '0';
        setCard('total-cost', '--');
        const costMeta = document.getElementById('cost-meta');
        if (costMeta) costMeta.textContent = 'No priced token usage in window';
        return;
    }

    const totalCost = models.reduce((sum, m) => sum + (m.cost || 0), 0);
    setCard('total-cost', formatCost(totalCost));
    const costMeta = document.getElementById('cost-meta');
    if (costMeta) {
        const pricedCount = models.filter(m => m.cost != null && m.cost > 0).length;
        costMeta.textContent = totalCost > 0
            ? `${pricedCount} priced · API-equiv`
            : 'Subscription / free tier';
    }

    // The dot carries the row's SOURCE identity, matching its badge and the
    // donut. It must never be assigned by row rank: sorting the table would
    // otherwise repaint every model a different colour.
    const dotFor = (m) => (m.source && COLORS[m.source])
        ? COLORS[m.source].accent
        : (COLORS[state.currentSource] ? COLORS[state.currentSource].accent : 'var(--signal)');
    const grandTotal = models.reduce((sum, m) => sum + (m.input_tokens || 0) + (m.output_tokens || 0), 0);

    const rows = models.map((m) => {
        const input = m.input_tokens || 0;
        const output = m.output_tokens || 0;
        const total = input + output;
        const pct = grandTotal > 0 ? (total / grandTotal * 100) : 0;
        const cost = m.cost;
        const color = dotFor(m);
        const name = formatModelName(m.model_name, m.source);
        const rawSource = m.source ? String(m.source) : '';
        const sourceDisplay = rawSource ? String(getSourceDisplayName(rawSource) || rawSource) : '';
        const safeSource = /^[a-z0-9_-]+$/.test(rawSource) ? rawSource : '';
        const badgeHtml = safeSource ? `<span class="badge badge-${safeSource}">${safeSource}</span>` : '';
        return {
            model_name: name,
            displayName: name,
            rawSource: rawSource,
            sourceDisplay: sourceDisplay,
            badge: badgeHtml,
            color: color,
            input_tokens: input,
            output_tokens: output,
            total: total,
            pct: pct,
            cost: cost,
            messages: m.messages || 0,
        };
    });

    state.cachedModelData = rows;
    renderSortedModels();
}

export function renderSortedModels() {
    const tbody = document.getElementById('models-tbody');
    if (!tbody || !state.cachedModelData) return;

    const query = (state.modelFilter || '').trim().toLowerCase();
    const totalCount = state.cachedModelData.length;
    const filtered = query
        ? state.cachedModelData.filter(m =>
            m.model_name.toLowerCase().includes(query)
            || m.rawSource.toLowerCase().includes(query)
            || m.sourceDisplay.toLowerCase().includes(query))
        : state.cachedModelData;

    const countEl = document.getElementById('models-count');
    if (countEl) {
        countEl.textContent = query ? `${filtered.length} / ${totalCount}` : `${totalCount}`;
    }

    const sorted = [...filtered].sort((a, b) => {
        let av, bv;
        if (state.sortColumn === 'model_name') {
            av = a.model_name.toLowerCase();
            bv = b.model_name.toLowerCase();
            if (av < bv) return state.sortDirection === 'asc' ? -1 : 1;
            if (av > bv) return state.sortDirection === 'asc' ? 1 : -1;
            return 0;
        }
        av = a[state.sortColumn] || 0;
        bv = b[state.sortColumn] || 0;
        return state.sortDirection === 'asc' ? av - bv : bv - av;
    });

    if (!sorted.length) {
        tbody.innerHTML = '<tr><td colspan="7" class="empty-state"><p>No models match the current filter.</p></td></tr>';
        renderModelCards([]);
    } else {
        tbody.innerHTML = sorted.map(m => {
            const costDisplay = formatCost(m.cost);
            const costClass = (m.cost == null || m.cost === 0) ? 'model-cost muted' : 'model-cost';
            const msgsDisplay = m.messages > 0 ? formatNum(m.messages) : '<span class="muted-cell">--</span>';
            const safePct = clampPct(m.pct);
            return `<tr>
                <td><div class="model-name"><span class="model-color-dot" style="background:${escapeHtml(m.color)}"></span><span class="model-name-text" title="${escapeHtml(m.model_name)}">${escapeHtml(m.model_name)}</span>${m.badge}</div></td>
                <td class="model-msgs">${msgsDisplay}</td>
                <td>${formatNum(m.input_tokens)}</td>
                <td>${formatNum(m.output_tokens)}</td>
                <td class="model-total">${formatNum(m.total)}</td>
                <td><div class="pct-cell"><span class="pct-bar" aria-hidden="true"><span class="pct-bar-fill" style="width:${safePct.toFixed(1)}%;background:${escapeHtml(m.color)}"></span></span><span class="pct-val">${m.pct.toFixed(1)}%</span></div></td>
                <td class="${costClass}">${costDisplay}</td>
            </tr>`;
        }).join('');

        // Render mobile card view (same sorted data)
        renderModelCards(sorted);
    }

    document.querySelectorAll('#models-table th.sortable').forEach(th => {
        th.classList.remove('sort-asc', 'sort-desc');
        if (th.dataset.sort === state.sortColumn) {
            th.classList.add(state.sortDirection === 'asc' ? 'sort-asc' : 'sort-desc');
        }
    });
}

function renderModelCards(sorted) {
    let cardsContainer = document.getElementById('models-cards');
    if (!cardsContainer) {
        const modelsList = document.querySelector('.models-list');
        if (!modelsList) return;
        cardsContainer = document.createElement('div');
        cardsContainer.id = 'models-cards';
        cardsContainer.className = 'models-cards';
        modelsList.appendChild(cardsContainer);
    }

    if (!sorted.length) {
        cardsContainer.innerHTML = '<div class="empty-state"><p>No models match the current filter.</p></div>';
        return;
    }

    cardsContainer.innerHTML = sorted.map(m => {
        const costDisplay = formatCost(m.cost);
        const costClass = (m.cost == null || m.cost === 0) ? 'card-figure-value muted' : 'card-figure-value';
        const msgsDisplay = m.messages > 0 ? formatNum(m.messages) : '--';
        const safePct = clampPct(m.pct);
        return `<div class="model-card">
            <div class="card-header">
                <div class="model-name">
                    <span class="model-color-dot" style="background:${escapeHtml(m.color)}"></span>
                    ${escapeHtml(m.model_name)}
                </div>
                ${m.badge}
            </div>
            <div class="pct-bar pct-bar--card" aria-hidden="true">
                <span class="pct-bar-fill" style="width:${safePct.toFixed(1)}%;background:${escapeHtml(m.color)}"></span>
            </div>
            <div class="card-figures">
                <div class="card-figure">
                    <div class="card-figure-label">Input</div>
                    <div class="card-figure-value">${formatNum(m.input_tokens)}</div>
                </div>
                <div class="card-figure">
                    <div class="card-figure-label">Output</div>
                    <div class="card-figure-value">${formatNum(m.output_tokens)}</div>
                </div>
                <div class="card-figure">
                    <div class="card-figure-label">Total</div>
                    <div class="card-figure-value">${formatNum(m.total)}</div>
                </div>
                <div class="card-figure">
                    <div class="card-figure-label">Share</div>
                    <div class="card-figure-value">${m.pct.toFixed(1)}%</div>
                </div>
                <div class="card-figure">
                    <div class="card-figure-label">Messages</div>
                    <div class="card-figure-value">${msgsDisplay}</div>
                </div>
                <div class="card-figure">
                    <div class="card-figure-label">Cost</div>
                    <div class="${costClass}">${costDisplay}</div>
                </div>
            </div>
        </div>`;
    }).join('');
}

function clearModelsView() {
    renderEmptyState('models');
    if (charts.modelChartInstance) {
        charts.modelChartInstance.destroy();
        charts.modelChartInstance = null;
    }
}

export async function refreshModels() {
    if (state.timeRange === 'all') {
        if (state.cachedLatestOverview) {
            renderModels(state.cachedLatestOverview.models || []);
            renderModelChart(state.cachedLatestOverview.models || []);
        } else {
            clearModelsView();
        }
    } else if (state.cachedWindowSummary && Array.isArray(state.cachedWindowSummary.models)) {
        const models = state.cachedWindowSummary.models;
        if (models.length > 0) {
            renderModels(models);
            renderModelChart(models);
        } else {
            clearModelsView();
        }
    } else if (hasValidHistory()) {
        const models = computeModelsFromHistory(state.cachedHistory, state.timeRange);
        if (models && models.length > 0) {
            renderModels(models);
            renderModelChart(models);
        } else {
            clearModelsView();
        }
    }
}
