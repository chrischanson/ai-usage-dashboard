const FALLBACK_COLORS = [
    'oklch(0.56 0.245 296)', // electric violet
    'oklch(0.56 0.215 252)', // sky cobalt
    'oklch(0.56 0.178 156)', // vivid emerald
    'oklch(0.58 0.205 36)',  // vibrant coral
    'oklch(0.58 0.21  340)', // electric rose
    'oklch(0.58 0.16  205)', // bright cyan
];

const BUILTIN_THEMED_SOURCES = new Set(['agy', 'claude', 'codex', 'opencode']);

// Source ids end up in CSS custom property names, generated CSS class
// selectors, and DOM attributes/classes. The backend already enforces this
// slug shape at load time (backend/provider_loader.py); this is a
// belt-and-braces client-side guard against a stale/cached API response.
const VALID_ID_RE = /^[a-z0-9_-]+$/;
const SAFE_COLOR_RE = /^[#a-zA-Z0-9(),.%\s/_-]+$/;

let sources = [];

async function loadSources() {
    try {
        const resp = await fetch('/api/sources');
        if (!resp.ok) throw new Error('Failed to fetch sources');
        const data = await resp.json();

        const validData = data.filter(src => {
            const isValid = typeof src.name === 'string' && VALID_ID_RE.test(src.name);
            if (!isValid) {
                console.error('Skipping source with invalid id:', src && src.name);
            }
            return isValid;
        });

        let colorIdx = 0;
        sources = validData.map(src => {
            const rawColor = typeof src.color === 'string' && SAFE_COLOR_RE.test(src.color.trim())
                ? src.color.trim()
                : null;
            const color = rawColor || FALLBACK_COLORS[colorIdx++ % FALLBACK_COLORS.length];
            document.documentElement.style.setProperty(`--src-raw-${src.name}`, color);
            return {
                ...src,
                color
            };
        });

        // Built-in sources have polarity-tuned Light & Midnight Dark tokens in
        // index.css; custom YAML providers derive Light and brightened Dark
        // tokens automatically from --src-raw-<name>.
        const customTokenCss = sources
            .filter(src => !BUILTIN_THEMED_SOURCES.has(src.name))
            .map(src => `
                :root { --src-${src.name}: var(--src-raw-${src.name}); }
                [data-theme="dark"] { --src-${src.name}: color-mix(in oklch, var(--src-raw-${src.name}) 80%, white); }
            `).join('\n');

        const componentCss = sources.map(src => `
            .tab[data-source="${src.name}"] { --tab-accent: var(--src-${src.name}); }
            .tab.active[data-source="${src.name}"] { color: var(--ink); --tab-accent: var(--src-${src.name}); }
            .badge-${src.name} {
                --badge-accent: var(--src-${src.name});
                background: color-mix(in oklch, var(--src-${src.name}) 14%, var(--surface));
                color: color-mix(in oklch, var(--src-${src.name}) 76%, var(--ink));
                border: 1px solid color-mix(in oklch, var(--src-${src.name}) 32%, transparent);
            }
            .quota-group[data-source="${src.name}"] {
                --card-accent: var(--src-${src.name});
            }
            .source-${src.name} { color: var(--src-${src.name}); }
        `).join('\n');

        const style = document.createElement('style');
        style.textContent = (customTokenCss ? `@layer tokens {\n${customTokenCss}\n}\n` : '')
            + `@layer components {\n${componentCss}\n}`;
        document.head.appendChild(style);
    } catch (e) {
        console.error('Error loading sources:', e);
        sources = [];
    }
}

export const ready = loadSources();

export function getSources() {
    return sources;
}

export function getSourceNames() {
    return sources.map(s => s.name);
}

export function getSourceColor(name) {
    const src = sources.find(s => s.name === name);
    return src ? src.color : null;
}

export function getSourceDisplayName(name) {
    const src = sources.find(s => s.name === name);
    return src ? src.display_name : name;
}
