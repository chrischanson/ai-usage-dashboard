// Reads CSS custom properties from the DOM and exposes the COLORS map plus
// resolved token values for Chart.js. Flushed on source load and theme switch.

import { getSources } from './sources.js';

let cachedColors = null;
let cachedTokens = null;

function getToken(name) {
    if (typeof getComputedStyle !== 'function' || typeof document === 'undefined') return '';
    const value = getComputedStyle(document.documentElement).getPropertyValue(name);
    return value ? value.trim() : '';
}

function isDarkTheme() {
    return Boolean(
        typeof document !== 'undefined'
        && document.documentElement
        && document.documentElement.dataset
        && document.documentElement.dataset.theme === 'dark'
    );
}

function initializeTokens() {
    if (cachedTokens !== null) return cachedTokens;

    const tokens = {
        isDark: isDarkTheme(),
        ink: getToken('--ink'),
        inkDim: getToken('--ink-dim'),
        inkFaint: getToken('--ink-faint'),
        line: getToken('--line'),
        edge: getToken('--edge'),
        surface: getToken('--surface'),
        surface2: getToken('--surface-2'),
        signal: getToken('--signal'),
        sliceTint: getToken('--slice-tint') || '#f8fafc',
        dv5: getToken('--dv-5'),
        dv6: getToken('--dv-6'),
        dv7: getToken('--dv-7'),
        dvOther: getToken('--dv-other'),
    };

    const sources = getSources();
    sources.forEach(src => {
        tokens[`${src.name}Color`] = getToken(`--src-${src.name}`) || src.color;
    });

    cachedTokens = tokens;
    return tokens;
}

function initializeColors() {
    if (cachedColors !== null) return cachedColors;

    const tokens = initializeTokens();
    const makeLineFill = (color) => `color-mix(in oklch, ${color} 22%, transparent)`;

    const colors = {};
    const sources = getSources();

    const donutPalette = sources.map(src => tokens[`${src.name}Color`]);
    donutPalette.push(tokens.dv5, tokens.dv6, tokens.dv7);

    sources.forEach((src, index) => {
        const nextSrc = sources[(index + 1) % sources.length];
        const srcColor = tokens[`${src.name}Color`];
        const nextSrcColor = tokens[`${nextSrc.name}Color`];

        colors[src.name] = {
            accent: srcColor,
            line: srcColor,
            lineFill: makeLineFill(srcColor),
            outLine: nextSrcColor,
            outFill: makeLineFill(nextSrcColor),
            donut: donutPalette,
        };
    });

    colors.combined = {
        accent: tokens.signal,
        donut: donutPalette,
    };

    cachedColors = colors;
    return colors;
}

export const COLORS = new Proxy({}, {
    get(target, prop) {
        const colors = initializeColors();
        return colors[prop];
    },
});

export function TOKENS() {
    return initializeTokens();
}

export function resetCache() {
    cachedTokens = null;
    cachedColors = null;
}
