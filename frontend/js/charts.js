import { state } from './state.js';
import { formatModelName, rowTimeMs, formatLabel, formatNum, filterByTimeRange, RANGE_MS } from './format.js';
import { COLORS, TOKENS } from './colors.js';
import { getSources, getSourceNames, getSourceDisplayName } from './sources.js';

// Mutable chart instances that can be accessed and modified from other modules
export const charts = {
    historyChartInstance: null,
    modelChartInstance: null,
};

function setResetZoomVisible(visible) {
    const btn = document.getElementById('reset-zoom-btn');
    if (btn) btn.hidden = !visible;
}

// Multi-stop vertical canvas gradient under series lines. Before layout
// completes (chartArea undefined), returns a rich solid tint so Chart.js
// legend chips render saturated swatches.
function makeVerticalGradient(color, topPct, midPct, bottomPct = 0) {
    const swatch = `color-mix(in oklch, ${color} ${topPct}%, transparent)`;
    return (context) => {
        const chart = context && context.chart;
        const chartArea = chart && chart.chartArea;
        if (!chartArea || !chart.ctx) return swatch;
        const grad = chart.ctx.createLinearGradient(0, chartArea.top, 0, chartArea.bottom);
        grad.addColorStop(0, `color-mix(in oklch, ${color} ${topPct}%, transparent)`);
        grad.addColorStop(0.58, `color-mix(in oklch, ${color} ${midPct}%, transparent)`);
        grad.addColorStop(1, `color-mix(in oklch, ${color} ${bottomPct}%, transparent)`);
        return grad;
    };
}

export function renderModelChart(models) {
    if (typeof Chart === 'undefined') {
        console.warn('Chart.js is not loaded. Skipping model chart rendering.');
        return;
    }
    const ctx = document.getElementById('modelChart').getContext('2d');
    const tokens = TOKENS();

    // Take top 7 models, sum the rest into "Other"
    const modelData = models.map(m => ({
        label: (() => {
            const name = formatModelName(m.model_name, m.source);
            return m.source ? `${name} (${m.source})` : name;
        })(),
        source: m.source || state.currentSource,
        value: Math.max(0, (m.input_tokens || 0) + (m.output_tokens || 0)),
    }))
    .sort((a, b) => b.value - a.value);

    const donutSummary = document.getElementById('donut-summary');
    if (donutSummary) {
        donutSummary.textContent = modelData.length > 8
            ? `Top 7 + ${modelData.length - 7} more`
            : `${modelData.length} ${modelData.length === 1 ? 'model' : 'models'}`;
    }

    let labels = [];
    let data = [];
    let totalTokens = 0;

    for (let i = 0; i < Math.min(7, modelData.length); i++) {
        labels.push(modelData[i].label);
        data.push(modelData[i].value);
        totalTokens += modelData[i].value;
    }

    if (modelData.length === 8) {
        labels.push(modelData[7].label);
        data.push(modelData[7].value);
        totalTokens += modelData[7].value;
    } else if (modelData.length > 8) {
        let otherSum = 0;
        const otherCount = modelData.length - 7;
        for (let i = 7; i < modelData.length; i++) {
            otherSum += modelData[i].value;
        }
        labels.push(`Other (${otherCount} models)`);
        data.push(otherSum);
        totalTokens += otherSum;
    }

    // Slices are hued by the model's SOURCE, stepping toward a bright jewel-pastel
    // target (--slice-tint) so subsequent slices stay luminous in both Light and Dark.
    const SOURCE_HUE = {
        combined: tokens.signal,
    };
    getSources().forEach(src => {
        SOURCE_HUE[src.name] = tokens[`${src.name}Color`];
    });
    const seenPerSource = {};
    const palette = labels.map((label, i) => {
        if (label.startsWith('Other (')) return tokens.dvOther;
        const src = (modelData[i] && modelData[i].source) || 'combined';
        const base = SOURCE_HUE[src] || tokens.dvOther;
        const step = seenPerSource[src] = (seenPerSource[src] || 0) + 1;
        if (step === 1) return base;
        const pct = Math.max(56, 100 - (step - 1) * 14);
        return `color-mix(in oklch, ${base} ${pct}%, ${tokens.sliceTint})`;
    });

    if (charts.modelChartInstance) charts.modelChartInstance.destroy();

    const chartTitle = 'Model Distribution';

    const centerTextPlugin = {
        id: 'centerText',
        afterDatasetsDraw(chart) {
            const { ctx } = chart;
            const { left, top, width, height } = chart.chartArea;
            const centerX = left + width / 2;
            const centerY = top + height / 2;

            const inner = Math.min(width, height) / 2 * 0.64;
            const totalSize = Math.max(11, Math.min(19, inner * 0.36));
            const capSize = Math.max(7.5, totalSize * 0.52);
            if (inner < 22) return;

            ctx.save();
            ctx.textAlign = 'center';
            ctx.textBaseline = 'middle';

            ctx.font = `600 ${totalSize}px "IBM Plex Mono"`;
            ctx.fillStyle = tokens.ink;
            ctx.fillText(formatNum(totalTokens), centerX, centerY - capSize * 0.55);

            ctx.font = `600 ${capSize}px "IBM Plex Sans"`;
            ctx.fillStyle = tokens.inkFaint;
            ctx.fillText('TOKENS', centerX, centerY + totalSize * 0.62);

            ctx.restore();
        },
    };

    charts.modelChartInstance = new Chart(ctx, {
        type: 'doughnut',
        data: {
            labels,
            datasets: [{
                data,
                backgroundColor: palette,
                borderColor: tokens.surface,
                borderWidth: 1.8,
                hoverOffset: 6,
            }],
        },
        plugins: [centerTextPlugin],
        options: {
            responsive: true,
            maintainAspectRatio: false,
            cutout: '64%',
            plugins: {
                legend: {
                    position: 'bottom',
                    align: 'start',
                    labels: {
                        padding: 8,
                        font: { family: "'IBM Plex Mono', monospace", size: 10 },
                        color: tokens.inkDim,
                        boxWidth: 8,
                        boxHeight: 8,
                        usePointStyle: true,
                        pointStyle: 'rectRounded',
                    },
                },
                tooltip: {
                    backgroundColor: tokens.surface2,
                    borderColor: tokens.edge,
                    borderWidth: 1,
                    titleColor: tokens.ink,
                    bodyColor: tokens.ink,
                    bodyFont: { family: "'IBM Plex Mono', monospace", size: 11 },
                    titleFont: { size: 11, weight: '600' },
                    padding: 9,
                    callbacks: {
                        label(context) {
                            const val = Number(context.parsed) || 0;
                            const pct = totalTokens > 0 ? ((val / totalTokens) * 100).toFixed(1) : '0.0';
                            return ` ${formatNum(val)} tokens (${pct}%)`;
                        },
                    },
                },
                title: {
                    display: false,
                    text: chartTitle,
                },
            },
        },
    });
}

export function renderHistoryChart(history) {
    if (typeof Chart === 'undefined') {
        console.warn('Chart.js is not loaded. Skipping history chart rendering.');
        return;
    }
    setResetZoomVisible(false);
    const ctx = document.getElementById('historyChart').getContext('2d');
    const tokens = TOKENS();
    let datasets = [];
    let labels = [];
    const isTotal = state.mode === 'total';
    let unitLabel = isTotal ? 'Tokens' : 'Δ tokens / cycle';

    const totalTopAlpha = tokens.isDark ? 42 : 34;
    const totalMidAlpha = tokens.isDark ? 22 : 17;
    const totalBotAlpha = tokens.isDark ? 7 : 4;
    const rateTopAlpha  = tokens.isDark ? 36 : 30;
    const rateMidAlpha  = tokens.isDark ? 14 : 11;

    if (state.currentSource === 'combined') {
        const sourceNames = getSourceNames();
        const rawSources = {};
        sourceNames.forEach(name => {
            rawSources[name] = (history && history[name]) || [];
        });

        const tsTimeMap = new Map();
        const getParsedTime = (ts) => tsTimeMap.get(ts) ?? 0;

        let globalEndMs = 0;
        sourceNames.forEach(name => {
            const rows = rawSources[name];
            for (const d of rows) {
                const t = rowTimeMs(d);
                if (Number.isFinite(t)) tsTimeMap.set(d.timestamp, t);
            }
            if (rows.length > 0) {
                const endMs = getParsedTime(rows[rows.length - 1].timestamp);
                if (endMs > globalEndMs) globalEndMs = endMs;
            }
        });
        const cutoffMs = (state.timeRange !== 'all' && globalEndMs > 0)
            ? globalEndMs - (RANGE_MS[state.timeRange] || 86400000)
            : 0;

        const allTimesSet = new Set();
        sourceNames.forEach(name => {
            rawSources[name].forEach(d => {
                if (!cutoffMs || getParsedTime(d.timestamp) >= cutoffMs) {
                    allTimesSet.add(d.timestamp);
                }
            });
        });
        const allTimes = Array.from(allTimesSet).sort();
        const allTimesMs = allTimes.map(getParsedTime);

        labels = allTimes.map(formatLabel);

        function buildFilledLookup(data) {
            const lookup = new Map();
            let lastEntry = null;
            let dataIdx = 0;
            for (const ts of allTimes) {
                const t = getParsedTime(ts);
                while (dataIdx < data.length) {
                    const d = data[dataIdx];
                    const dTime = tsTimeMap.has(d.timestamp) ? tsTimeMap.get(d.timestamp) : rowTimeMs(d);
                    if (dTime <= t) {
                        lastEntry = d;
                        dataIdx++;
                    } else {
                        break;
                    }
                }
                if (lastEntry) {
                    lookup.set(ts, lastEntry);
                }
            }
            return lookup;
        }

        const IDLE_CHASM_FLOOR_MS = 2 * 3600 * 1000;
        function buildRateSeries(rows) {
            if (!rows || !rows.length) return allTimes.map(() => 0);
            const exactRates = new Map();
            const obs = rows.map(d => {
                const cycles = Math.max(1, d.bucket_cycles || 1);
                const rate = Math.round(((d.delta_input_tokens || 0) + (d.delta_output_tokens || 0)) / cycles);
                exactRates.set(d.timestamp, rate);
                return { time: getParsedTime(d.timestamp), cycles };
            });

            let cursor = 0;
            return allTimes.map((ts, idx) => {
                if (exactRates.has(ts)) return exactRates.get(ts);
                const t = allTimesMs[idx];
                while (cursor < obs.length && obs[cursor].time < t) cursor++;

                if (cursor === 0) {
                    const span = Math.max(obs[0].cycles * 2 * 600_000, IDLE_CHASM_FLOOR_MS);
                    return (obs[0].time - t) > span ? 0 : null;
                }
                if (cursor >= obs.length) {
                    const last = obs[obs.length - 1];
                    const span = Math.max(last.cycles * 2 * 600_000, IDLE_CHASM_FLOOR_MS);
                    return (t - last.time) > span ? 0 : null;
                }
                const prev = obs[cursor - 1];
                const next = obs[cursor];
                const expectedSpan = Math.max(next.cycles * 2.5 * 600_000, IDLE_CHASM_FLOOR_MS);
                return (next.time - prev.time) > expectedSpan ? 0 : null;
            });
        }

        const ptRadius = labels.length > 80 ? 0 : 2;
        if (isTotal) {
            const lookups = {};
            sourceNames.forEach(name => {
                lookups[name] = buildFilledLookup(rawSources[name]);
            });
            const mapTotalFromLookup = (lookup) => allTimes.map(ts => {
                const found = lookup.get(ts);
                return found ? (found.input_tokens || 0) + (found.output_tokens || 0) : 0;
            });

            datasets = sourceNames.map(name => {
                const color = tokens[`${name}Color`];
                return {
                    label: getSourceDisplayName(name),
                    data: mapTotalFromLookup(lookups[name]),
                    borderColor: color,
                    backgroundColor: makeVerticalGradient(color, totalTopAlpha, totalMidAlpha, totalBotAlpha),
                    fill: true, tension: 0.4, spanGaps: true, pointRadius: ptRadius, stack: 'stack0',
                };
            });
        } else {
            datasets = sourceNames.map(name => {
                const color = tokens[`${name}Color`];
                return {
                    label: getSourceDisplayName(name),
                    data: buildRateSeries(rawSources[name]),
                    borderColor: color,
                    backgroundColor: makeVerticalGradient(color, rateTopAlpha, rateMidAlpha, 0),
                    fill: true, tension: 0.4, spanGaps: true, pointRadius: ptRadius,
                };
            });
        }
    } else {
        let series = filterByTimeRange(history || [], state.timeRange);
        labels = series.map(d => formatLabel(d.timestamp));
        const c = COLORS[state.currentSource];
        const ptRadius = labels.length > 80 ? 0 : 2.5;

        if (isTotal) {
            datasets = [
                {
                    label: 'Input Tokens',
                    data: series.map(d => d.input_tokens || 0),
                    borderColor: c.line,
                    backgroundColor: makeVerticalGradient(c.line, totalTopAlpha, totalMidAlpha, totalBotAlpha),
                    fill: true, tension: 0.4, pointRadius: ptRadius, stack: 'stack0',
                },
                {
                    label: 'Output Tokens',
                    data: series.map(d => d.output_tokens || 0),
                    borderColor: c.outLine,
                    backgroundColor: makeVerticalGradient(c.outLine, totalTopAlpha, totalMidAlpha, totalBotAlpha),
                    fill: true, tension: 0.4, pointRadius: ptRadius, stack: 'stack0',
                },
            ];
        } else {
            datasets = [
                {
                    label: 'Δ Input',
                    data: series.map(d => Math.round((d.delta_input_tokens || 0) / Math.max(1, d.bucket_cycles || 1))),
                    borderColor: c.line,
                    backgroundColor: makeVerticalGradient(c.line, rateTopAlpha, rateMidAlpha, 0),
                    fill: true, tension: 0.4, spanGaps: true, pointRadius: ptRadius,
                },
                {
                    label: 'Δ Output',
                    data: series.map(d => Math.round((d.delta_output_tokens || 0) / Math.max(1, d.bucket_cycles || 1))),
                    borderColor: c.outLine,
                    backgroundColor: makeVerticalGradient(c.outLine, rateTopAlpha, rateMidAlpha, 0),
                    fill: true, tension: 0.4, spanGaps: true, pointRadius: ptRadius,
                },
            ];
        }
    }

    if (charts.historyChartInstance) charts.historyChartInstance.destroy();

    // Subtle colored glow under chart lines, clipped strictly to chartArea so
    // shadows never bleed across axes or tick labels.
    const lineGlowPlugin = {
        id: 'lineGlow',
        beforeDatasetDraw(chart, args) {
            const ds = chart.data.datasets[args.index];
            const area = chart.chartArea;
            if (!ds || !ds.borderColor || !area) return;
            const c = chart.ctx;
            c.save();
            c.beginPath();
            c.rect(area.left, area.top, area.width, area.height);
            c.clip();
            c.shadowColor = `color-mix(in oklch, ${ds.borderColor} ${tokens.isDark ? 55 : 32}%, transparent)`;
            c.shadowBlur = tokens.isDark ? 10 : 6;
            c.shadowOffsetY = 2;
        },
        afterDatasetDraw(chart, args) {
            const ds = chart.data.datasets[args.index];
            if (!ds || !ds.borderColor || !chart.chartArea) return;
            chart.ctx.restore();
        },
    };

    charts.historyChartInstance = new Chart(ctx, {
        type: 'line',
        data: { labels, datasets },
        plugins: [lineGlowPlugin],
        options: {
            responsive: true,
            maintainAspectRatio: false,
            animation: labels.length > 150 ? false : undefined,
            interaction: { intersect: false, mode: 'index' },
            scales: {
                y: {
                    type: 'linear',
                    beginAtZero: true,
                    stacked: isTotal,
                    border: { display: false },
                    grid: {
                        color: `color-mix(in oklch, ${tokens.line} ${tokens.isDark ? 45 : 65}%, transparent)`,
                    },
                    title: {
                        display: true,
                        text: unitLabel,
                        color: tokens.inkDim,
                        font: { size: 10, weight: '500' },
                    },
                    ticks: {
                        color: tokens.inkFaint,
                        font: { family: "'IBM Plex Mono', monospace", size: 10 },
                        maxTicksLimit: 6,
                        callback(value) {
                            return formatNum(value);
                        },
                    },
                },
                x: {
                    stacked: isTotal,
                    border: { color: `color-mix(in oklch, ${tokens.line} 70%, transparent)` },
                    grid: { display: false },
                    ticks: {
                        maxRotation: 0,
                        autoSkip: true,
                        maxTicksLimit: window.innerWidth <= 640 ? 3 : 6,
                        font: { family: "'IBM Plex Mono', monospace", size: 10 },
                        color: tokens.inkFaint,
                    },
                },
            },
            plugins: {
                legend: {
                    labels: {
                        boxWidth: 10,
                        boxHeight: 10,
                        padding: 12,
                        usePointStyle: true,
                        pointStyle: 'rectRounded',
                        color: tokens.inkDim,
                        font: { family: "'IBM Plex Sans', sans-serif", size: 11, weight: '500' },
                    },
                },
                tooltip: {
                    backgroundColor: tokens.surface2,
                    borderColor: tokens.edge,
                    borderWidth: 1,
                    titleColor: tokens.ink,
                    bodyColor: tokens.ink,
                    bodyFont: { family: "'IBM Plex Mono', monospace", size: 11 },
                    titleFont: { size: 11, weight: '600' },
                    padding: 9,
                    callbacks: {
                        label(context) {
                            const val = context.parsed && context.parsed.y != null ? context.parsed.y : 0;
                            return ` ${context.dataset.label}: ${formatNum(val)}`;
                        },
                    },
                },
                zoom: {
                    pan: {
                        enabled: true,
                        mode: 'x',
                        onPanComplete() {
                            setResetZoomVisible(true);
                        },
                    },
                    zoom: {
                        wheel: { enabled: true, speed: 0.05 },
                        pinch: { enabled: true },
                        mode: 'x',
                        onZoomComplete() {
                            setResetZoomVisible(true);
                        },
                    },
                },
            },
        },
    });
}

function triggerResetZoom() {
    if (charts.historyChartInstance && typeof charts.historyChartInstance.resetZoom === 'function') {
        charts.historyChartInstance.resetZoom();
    }
    setResetZoomVisible(false);
}

const canvas = document.getElementById('historyChart');
if (canvas) {
    canvas.addEventListener('dblclick', triggerResetZoom);
}
const resetZoomBtn = document.getElementById('reset-zoom-btn');
if (resetZoomBtn) {
    resetZoomBtn.addEventListener('click', triggerResetZoom);
}

if (typeof Chart !== 'undefined') {
    Chart.defaults.font.family = "'IBM Plex Sans', system-ui, sans-serif";
}
