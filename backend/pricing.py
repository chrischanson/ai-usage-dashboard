"""Claude API list pricing, for estimating dollar cost from token counts.

Only Claude models are priced here: they're the one source (claude.py) that
reads raw per-model token counts straight from Anthropic transcripts, so the
math is a direct application of Anthropic's own published rates. Other
sources report their own cost (opencode, agy) or aren't priced at all here
(codex uses OpenAI models, whose pricing isn't tracked in this project).

Rates are $ per million tokens. Cache read/write aren't separately published
per model; Anthropic's standard multipliers on the base input rate are
~0.1x for a cache read and ~1.25x for a cache write (5-minute TTL) - see
https://platform.claude.com/docs/en/build-with-claude/prompt-caching.
"""

import re

CACHE_READ_MULTIPLIER = 0.1
CACHE_WRITE_MULTIPLIER = 1.25

_DATE_SUFFIX_RE = re.compile(r'-\d{8}$')

# (input $/Mtok, output $/Mtok)
CLAUDE_PRICING = {
    'claude-fable-5-2': (10.00, 50.00),
    'claude-fable-5': (10.00, 50.00),
    'claude-mythos-5': (10.00, 50.00),
    'claude-opus-5-5': (5.00, 25.00),
    'claude-opus-5': (5.00, 25.00),
    'claude-opus-4-8': (5.00, 25.00),
    'claude-opus-4-7': (5.00, 25.00),
    'claude-opus-4-6': (5.00, 25.00),
    'claude-opus-4-5': (5.00, 25.00),
    'claude-sonnet-5-5': (3.00, 15.00),
    'claude-sonnet-5': (3.00, 15.00),
    'claude-sonnet-4-6': (3.00, 15.00),
    'claude-sonnet-4-5': (3.00, 15.00),
    'claude-3-7-sonnet': (3.00, 15.00),
    'claude-3-5-sonnet': (3.00, 15.00),
    'claude-haiku-5-5': (1.00, 5.00),
    'claude-haiku-5': (1.00, 5.00),
    'claude-haiku-4-5': (1.00, 5.00),
    'claude-3-5-haiku': (0.80, 4.00),
}


def estimate_claude_cost(model_name: str, input_tokens: int, output_tokens: int,
                          cache_read: int = 0, cache_write: int = 0) -> float:
    """Estimate $ cost for one model's cumulative token counts.

    Strips trailing ``-YYYYMMDD`` snapshot suffixes and ``-thinking`` variant
    tags before lookup, while returning 0.0 for genuinely unrecognized models
    rather than guessing.
    """
    if not model_name or not isinstance(model_name, str):
        return 0.0
    key = model_name.strip().lower()
    if key.endswith('-thinking'):
        key = key[:-9]
    rates = CLAUDE_PRICING.get(key)
    if not rates:
        key = _DATE_SUFFIX_RE.sub('', key)
        rates = CLAUDE_PRICING.get(key)
    if not rates:
        return 0.0
    input_rate, output_rate = rates
    cost = (input_tokens or 0) * input_rate / 1_000_000
    cost += (output_tokens or 0) * output_rate / 1_000_000
    cost += (cache_read or 0) * input_rate * CACHE_READ_MULTIPLIER / 1_000_000
    cost += (cache_write or 0) * input_rate * CACHE_WRITE_MULTIPLIER / 1_000_000
    return cost


_ISO_DATE_SUFFIX_RE = re.compile(r'-\d{4}-\d{2}-\d{2}$')

# OpenAI / Codex published API list rates: (input $/Mtok, output $/Mtok, cached_input_multiplier)
CODEX_PRICING = {
    'gpt-5.6': (2.00, 10.00, 0.10),
    'gpt-5.5': (2.00, 10.00, 0.10),
    'gpt-5.4': (2.00, 10.00, 0.10),
    'gpt-5.4-mini': (0.40, 1.60, 0.10),
    'gpt-5.3': (1.75, 10.00, 0.10),
    'gpt-5.2': (1.75, 10.00, 0.10),
    'gpt-5.1': (1.25, 10.00, 0.10),
    'gpt-5': (1.25, 10.00, 0.10),
    'gpt-5-mini': (0.25, 2.00, 0.10),
    'gpt-5-nano': (0.05, 0.40, 0.10),
    'codex-mini': (1.50, 6.00, 0.25),
    'codex-mini-latest': (1.50, 6.00, 0.25),
    'gpt-4.1': (2.00, 8.00, 0.25),
    'gpt-4.1-mini': (0.40, 1.60, 0.25),
    'gpt-4.1-nano': (0.10, 0.40, 0.25),
    'gpt-4o': (2.50, 10.00, 0.50),
    'gpt-4o-mini': (0.15, 0.60, 0.50),
    'o3': (2.00, 8.00, 0.25),
    'o3-pro': (20.00, 80.00, 0.25),
    'o3-mini': (1.10, 4.40, 0.50),
    'o4-mini': (1.10, 4.40, 0.25),
}


def estimate_codex_cost(model_name: str, input_tokens: int, output_tokens: int,
                        cache_read: int = 0, cache_write: int = 0) -> float:
    """Estimate API-equivalent $ cost for OpenAI / Codex models from exact token splits."""
    if not model_name or not isinstance(model_name, str):
        return 0.0
    key = model_name.strip().lower()
    if key.startswith('openai/'):
        key = key[7:]
    key = _ISO_DATE_SUFFIX_RE.sub('', _DATE_SUFFIX_RE.sub('', key))

    rates = CODEX_PRICING.get(key)
    if not rates:
        # Strip Codex tier/effort suffixes such as -codex-max, -codex, -terra, -high
        for suffix in ('-codex-max', '-codex-mini', '-codex', '-terra', '-high', '-medium', '-low'):
            if key.endswith(suffix):
                candidate = key[:-len(suffix)]
                if suffix == '-codex-mini':
                    candidate = candidate + '-mini'
                rates = CODEX_PRICING.get(candidate)
                if rates:
                    break
    if not rates:
        return 0.0

    input_rate, output_rate, cache_mult = rates
    cost = (input_tokens or 0) * input_rate / 1_000_000
    cost += (output_tokens or 0) * output_rate / 1_000_000
    cost += (cache_read or 0) * input_rate * cache_mult / 1_000_000
    cost += (cache_write or 0) * input_rate / 1_000_000
    return cost
