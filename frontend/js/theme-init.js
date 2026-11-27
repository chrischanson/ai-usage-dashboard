// Apply persisted or whitelisted query-param theme (default: Bright Vivid Light) before first paint.
try {
    const param = new URLSearchParams(window.location.search).get('theme');
    const saved = localStorage.getItem('dashboard_theme');
    const chosen = (param === 'dark' || param === 'light')
        ? param
        : ((saved === 'dark' || saved === 'light') ? saved : 'light');
    document.documentElement.dataset.theme = chosen;
} catch (_) {
    document.documentElement.dataset.theme = 'light';
}
