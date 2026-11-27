export function setCard(id, val, label) {
    const el = document.getElementById(id);
    if (el) {
        el.classList.remove('skeleton', 'skeleton-text');
        if (label) {
            el.textContent = '';
            const span = document.createElement('span');
            span.className = 'card-label';
            span.textContent = label;
            el.append(span, String(val));
        } else {
            el.textContent = val;
        }
    }
}

export function showLoadingSkeleton() {
    document.querySelectorAll('.skeleton').forEach(el => {
        el.style.display = '';
    });
}

export function hideAllSkeletons() {
    document.querySelectorAll('.skeleton').forEach(el => {
        el.style.display = 'none';
    });
}

export function renderEmptyState(target) {
    if (target === 'overview') {
        setCard('total-sessions', '--');
        setCard('total-messages', '--');
        setCard('input-tokens', '--');
        setCard('output-tokens', '--');
        setCard('cache-reads', '--');
        setCard('total-cost', '--');
        const sessionsMeta = document.getElementById('sessions-meta');
        if (sessionsMeta) sessionsMeta.textContent = '--';
        const tokensMeta = document.getElementById('tokens-meta');
        if (tokensMeta) tokensMeta.textContent = '--';
        const cacheMeta = document.getElementById('cache-meta');
        if (cacheMeta) cacheMeta.textContent = '--';
        const inBar = document.getElementById('tokens-in-bar');
        if (inBar) inBar.style.width = '0%';
        const cacheBar = document.getElementById('cache-hit-bar');
        if (cacheBar) cacheBar.style.width = '0%';
    } else if (target === 'models') {
        const tbody = document.getElementById('models-tbody');
        if (tbody) {
            tbody.innerHTML = '<tr><td colspan="7" class="empty-state"><div class="empty-state-icon">&#128202;</div><p>No data collected yet. Polling runs every 10 minutes.</p></td></tr>';
        }
        const cards = document.getElementById('models-cards');
        if (cards) {
            cards.innerHTML = '<div class="empty-state"><p>No data collected yet. Polling runs every 10 minutes.</p></div>';
        }
        const countEl = document.getElementById('models-count');
        if (countEl) countEl.textContent = '0';
        const donutMeta = document.getElementById('donut-summary');
        if (donutMeta) donutMeta.textContent = '';
        setCard('total-cost', '--');
        const costMeta = document.getElementById('cost-meta');
        if (costMeta) costMeta.textContent = 'API-equivalent estimate';
    }
}
