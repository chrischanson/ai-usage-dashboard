import { state, RANGE_LABELS } from '../state.js';
import { formatNum, clampPct } from '../format.js';
import { setCard } from './skeleton.js';

export function renderOverview(data) {
    const rangeLabelEl = document.getElementById('time-range-label');
    if (rangeLabelEl) rangeLabelEl.textContent = RANGE_LABELS[state.timeRange] || '';
    const sessions = Number(data.sessions) || 0;
    const messages = Number(data.messages) || 0;
    const inTok = Number(data.input_tokens) || 0;
    const outTok = Number(data.output_tokens) || 0;
    const cacheRead = Number(data.cache_read) || 0;
    const cacheWrite = Number(data.cache_write) || 0;

    setCard('total-sessions', formatNum(data.sessions));
    setCard('total-messages', formatNum(data.messages));
    setCard('input-tokens', formatNum(data.input_tokens));
    setCard('output-tokens', formatNum(data.output_tokens));
    setCard('cache-reads', formatNum(data.cache_read));

    const sessionsMeta = document.getElementById('sessions-meta');
    if (sessionsMeta) {
        if (sessions > 0 && messages > 0) {
            sessionsMeta.textContent = `${(messages / sessions).toFixed(1)} msgs / session avg`;
        } else if (messages > 0) {
            sessionsMeta.textContent = `${formatNum(messages)} recorded turns`;
        } else {
            sessionsMeta.textContent = 'No session activity in window';
        }
    }

    const totalTok = inTok + outTok;
    const inBar = document.getElementById('tokens-in-bar');
    const tokensMeta = document.getElementById('tokens-meta');
    if (totalTok > 0) {
        const inPct = clampPct((inTok / totalTok) * 100);
        const roundedIn = Math.round(inPct);
        if (inBar) inBar.style.width = `${inPct.toFixed(1)}%`;
        if (tokensMeta) {
            tokensMeta.textContent = `${formatNum(totalTok)} · ${roundedIn}% in / ${100 - roundedIn}% out`;
        }
    } else {
        if (inBar) inBar.style.width = '0%';
        if (tokensMeta) tokensMeta.textContent = 'No token traffic in window';
    }

    const cacheBar = document.getElementById('cache-hit-bar');
    const cacheMeta = document.getElementById('cache-meta');
    const promptContext = cacheRead + inTok;
    if (cacheRead > 0 && promptContext > 0) {
        const hitPct = clampPct((cacheRead / promptContext) * 100);
        if (cacheBar) cacheBar.style.width = `${hitPct.toFixed(1)}%`;
        if (cacheMeta) {
            const writePart = cacheWrite > 0 ? ` · ${formatNum(cacheWrite)} wr` : '';
            cacheMeta.textContent = `${hitPct.toFixed(1)}% prompt cache hit${writePart}`;
        }
    } else {
        if (cacheBar) cacheBar.style.width = '0%';
        if (cacheMeta) {
            cacheMeta.textContent = cacheWrite > 0
                ? `${formatNum(cacheWrite)} cache write tokens`
                : 'No cached reads in window';
        }
    }
}
