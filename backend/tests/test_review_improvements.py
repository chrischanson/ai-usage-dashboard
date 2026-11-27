"""Tests covering correctness, efficiency, and security improvements."""
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from fastapi.testclient import TestClient

import api as api_mod
import codex_quota
import opencode_quota
from adapters.sqlite_adapter import SqliteAdapter
from claude_quota import normalize_claude_quota
from config import Config
from db import (
    _latest_cache,
    clear_caches,
    downsample_history,
    history,
    history_by_source,
    init_schema,
    latest_quota,
    latest_usage,
    prune,
    record_observation,
    record_quota,
    record_status,
    window_summary,
)
from integrity import check_integrity
from parsers import codex as codex_parser_mod
from parsers import opencode as opencode_parser_mod
from parsers.base import ModelUsage, ParserResult, SourceUnavailable
from parsers.opencode import OpenCodeParser, find_opencode_bin
from quota_parser import _agy_group_key, normalize_agy_quota
from util import parse_iso_seconds, parse_iso_timestamp


class UtilTests(unittest.TestCase):
    def test_parse_iso_timestamp_converts_timezone_offsets_to_utc(self):
        # 2030-01-01T00:00:00Z == 2030-01-01T05:30:00+05:30 == 2029-12-31T18:00:00-06:00
        utc_ts = parse_iso_timestamp('2030-01-01T00:00:00Z')
        ist_ts = parse_iso_timestamp('2030-01-01T05:30:00+05:30')
        cst_ts = parse_iso_timestamp('2029-12-31T18:00:00-06:00')
        naive_ts = parse_iso_timestamp('2030-01-01T00:00:00')
        self.assertGreater(utc_ts, 0)
        self.assertEqual(utc_ts, ist_ts)
        self.assertEqual(utc_ts, cst_ts)
        self.assertEqual(utc_ts, naive_ts)
        self.assertEqual(parse_iso_timestamp(''), 0)
        self.assertEqual(parse_iso_timestamp('not-a-timestamp'), 0)

    def test_parse_iso_seconds_handles_non_utc_offset(self):
        future_utc = datetime.now(timezone.utc) + timedelta(hours=2)
        tz_minus_6 = timezone(timedelta(hours=-6))
        iso_with_offset = future_utc.astimezone(tz_minus_6).isoformat()
        remaining = parse_iso_seconds(iso_with_offset)
        self.assertGreaterEqual(remaining, 7190)
        self.assertLessEqual(remaining, 7210)
        self.assertEqual(parse_iso_seconds('2000-01-01T00:00:00Z'), 0)

    def test_find_opencode_bin_explicit_fallback_and_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake_bin = os.path.join(tmp, 'opencode')
            with open(fake_bin, 'w') as f:
                f.write('#!/bin/sh\nexit 0\n')
            os.chmod(fake_bin, 0o755)

            self.assertEqual(find_opencode_bin(fake_bin), fake_bin)
            self.assertIsNone(find_opencode_bin(os.path.join(tmp, 'missing-opencode')))

            home_opencode = os.path.join(tmp, '.opencode', 'bin', 'opencode')
            os.makedirs(os.path.dirname(home_opencode))
            with open(home_opencode, 'w') as f:
                f.write('#!/bin/sh\nexit 0\n')
            os.chmod(home_opencode, 0o755)

            with mock.patch('shutil.which', return_value=None), \
                 mock.patch.object(opencode_parser_mod, '_BIN_FALLBACKS',
                                   (home_opencode, os.path.join(tmp, 'other'))):
                self.assertEqual(find_opencode_bin('opencode'), home_opencode)

            with mock.patch('shutil.which', return_value=None), \
                 mock.patch.object(opencode_parser_mod, '_BIN_FALLBACKS', ()):
                self.assertIsNone(find_opencode_bin('opencode'))
                parser = OpenCodeParser(opencode_bin='opencode')
                with self.assertRaises(SourceUnavailable) as ctx:
                    parser.parse()
                self.assertIn('USAGE_OPENCODE_BIN', str(ctx.exception))


class OpenCodeJsonAndCacheTests(unittest.TestCase):
    def setUp(self):
        opencode_parser_mod._LAST_PARSE = None
        opencode_quota._CACHE = None

    def tearDown(self):
        opencode_parser_mod._LAST_PARSE = None
        opencode_quota._CACHE = None

    def test_json_parse_aggregates_variants_and_reasoning_tokens(self):
        payload = {
            'sessions': 12,
            'prompts': 30,
            'steps': 45,
            'cost': 1.25,
            'tokens': {
                'input': 1500,
                'output': 400,
                'reasoning': 100,
                'cache': {'read': 5000, 'write': 200},
            },
            'models': [
                {
                    'model': {'providerID': 'anthropic', 'id': 'claude-sonnet-4', 'variant': 'high'},
                    'steps': 50,
                    'cost': 1.00,
                    'tokens': {'input': 1000, 'output': 250, 'reasoning': 80,
                               'cache': {'read': 3000, 'write': 150}},
                },
                {
                    'model': {'providerID': 'anthropic', 'id': 'claude-sonnet-4', 'variant': 'low'},
                    'steps': 15,
                    'cost': 0.20,
                    'tokens': {'input': 300, 'output': 100, 'reasoning': 20,
                               'cache': {'read': 2000, 'write': 50}},
                },
                {
                    'model': {'providerID': 'openai', 'id': 'gpt-5'},
                    'steps': 10,
                    'cost': 0.05,
                    'tokens': {'input': 200, 'output': 50, 'reasoning': 0},
                },
            ],
        }
        parser = OpenCodeParser()
        res = parser._parse_json_content(json.dumps(payload))
        self.assertEqual(res.sessions, 12)
        self.assertEqual(res.messages, 75)
        self.assertEqual(res.input_tokens, 1500)
        self.assertEqual(res.output_tokens, 500)  # 400 output + 100 reasoning
        self.assertEqual(res.cache_read, 5000)
        self.assertEqual(res.cache_write, 200)
        self.assertEqual(len(res.models), 2)
        by_name = {m.model_name: m for m in res.models}
        sonnet = by_name['anthropic/claude-sonnet-4']
        self.assertEqual(sonnet.input_tokens, 1300)
        self.assertEqual(sonnet.output_tokens, 450)  # (250+80) + (100+20)
        self.assertEqual(sonnet.messages, 65)
        self.assertAlmostEqual(sonnet.cost, 1.20)
        # Integrity check #3 invariant: source tokens equal sum of model tokens.
        self.assertEqual(res.input_tokens, sum(m.input_tokens for m in res.models))
        self.assertEqual(res.output_tokens, sum(m.output_tokens for m in res.models))

    def test_parse_falls_back_to_legacy_table_and_caches_cost_without_respawn(self):
        legacy_box = (
            "┌────────── OVERVIEW ────────────────────┐\n"
            "│Sessions                         10     │\n"
            "│Messages                         25     │\n"
            "└────────────────────────────────────────┘\n"
            "┌────────── COST & TOKENS ───────────────┐\n"
            "│Input                         10.0K     │\n"
            "│Output                         2.0K     │\n"
            "│Cache Read                     1.0K     │\n"
            "│Cache Write                       0     │\n"
            "└────────────────────────────────────────┘\n"
            "┌────────── MODEL USAGE ─────────────────┐\n"
            "│ anthropic/claude-sonnet-4              │\n"
            "│  Messages                       25     │\n"
            "│  Input Tokens                10.0K     │\n"
            "│  Output Tokens                2.0K     │\n"
            "│  Cost                        $3.50     │\n"
            "└────────────────────────────────────────┘\n"
        )
        json_fail = subprocess.CompletedProcess(
            args=['/fake/opencode', 'stats', '--models', '--all', '--json'],
            returncode=1,
            stdout='',
            stderr='unknown flag --json',
        )
        legacy_ok = subprocess.CompletedProcess(
            args=['/fake/opencode', 'stats', '--models'],
            returncode=0,
            stdout=legacy_box,
            stderr='',
        )
        with mock.patch.object(opencode_parser_mod, 'find_opencode_bin', return_value='/fake/opencode'), \
             mock.patch('subprocess.run', side_effect=[json_fail, legacy_ok]) as run_mock:
            res = OpenCodeParser().parse()
            self.assertEqual(run_mock.call_count, 2)
            self.assertEqual(res.sessions, 10)
            self.assertEqual(res.input_tokens, 10000)
            self.assertEqual(len(res.models), 1)
            self.assertAlmostEqual(res.models[0].cost, 3.50)

            # Immediately fetching OpenCode quota cost must reuse the cached parse
            # and spawn ZERO additional subprocesses.
            run_mock.reset_mock()
            quota_res = opencode_quota.fetch_opencode_cost()
            self.assertEqual(run_mock.call_count, 0)
            self.assertAlmostEqual(quota_res['total_cost'], 3.50)


class QuotaNormalizerAndSlugTests(unittest.TestCase):
    def test_agy_group_key_keeps_named_gemini_pools_distinct(self):
        self.assertEqual(_agy_group_key('Gemini Models'), 'gemini_models')
        self.assertEqual(_agy_group_key('Gemini'), 'gemini_models')
        self.assertEqual(_agy_group_key('Gemini 4 Argon'), 'argon_models')
        self.assertEqual(_agy_group_key('Gemini 4 Carbon'), 'gemini_4_carbon')
        self.assertEqual(_agy_group_key('Claude / GPT'), 'claude_gpt_models')

    def test_agy_and_claude_normalizers_populate_reset_at(self):
        agy_norm = normalize_agy_quota({
            'plan': 'Pro',
            'gemini_models': {
                'five_hour_limit': {'used': 20, 'total': 100, 'remaining_pct': 80.0,
                                    'refreshes_in': 1800, 'reset_at': 1900000000},
            },
        })
        self.assertEqual(agy_norm['_plan'], 'Pro')
        self.assertEqual(agy_norm['gemini_models']['five_hour_limit']['reset_at'], 1900000000)
        self.assertEqual(agy_norm['gemini_models']['five_hour_limit']['refreshes_in_seconds'], 1800)

        claude_norm = normalize_claude_quota({
            'subscription_type': 'max',
            'five_hour': {'utilization': 15.0, 'resets_at': '2030-01-01T00:00:00Z'},
            'seven_day': {'utilization': 40.0, 'resets_at': '2030-01-02T00:00:00Z'},
        })
        self.assertEqual(claude_norm['_plan'], 'Claude Max')
        self.assertEqual(claude_norm['session']['five_hour']['reset_at'], parse_iso_timestamp('2030-01-01T00:00:00Z'))
        self.assertEqual(claude_norm['weekly']['all_models']['reset_at'], parse_iso_timestamp('2030-01-02T00:00:00Z'))

    def test_codex_normalizer_handles_legacy_billing_payload(self):
        norm = codex_quota.normalize_quota({
            'plan': 'pro',
            'total_used_usd': 25.0,
            'hard_limit_usd': 100.0,
            'remaining_usd': 75.0,
        })
        self.assertEqual(norm['_plan'], 'pro')
        self.assertAlmostEqual(norm['openai']['cost']['used'], 25.0)
        self.assertAlmostEqual(norm['openai']['cost']['total'], 100.0)
        self.assertAlmostEqual(norm['openai']['cost']['remaining'], 75.0)


class CodexVersionAndLegacyLogsTests(unittest.TestCase):
    def setUp(self):
        codex_parser_mod._THREAD_STATS_CACHE = (0.0, '', None)

    def tearDown(self):
        codex_parser_mod._THREAD_STATS_CACHE = (0.0, '', None)

    def test_resolve_state_db_natural_numeric_version_sort(self):
        with tempfile.TemporaryDirectory() as tmp:
            for v in (2, 5, 10):
                open(os.path.join(tmp, f'state_{v}.sqlite'), 'w').close()
            explicit = os.path.join(tmp, 'custom.sqlite')
            open(explicit, 'w').close()

            with mock.patch.object(codex_parser_mod, 'CODEX_STATE_PATTERN',
                                   os.path.join(tmp, 'state_*.sqlite')), \
                 mock.patch.object(codex_parser_mod, 'CODEX_STATE_DB',
                                   os.path.join(tmp, 'state_5.sqlite')):
                # Must pick state_10.sqlite, NOT state_5.sqlite!
                self.assertEqual(
                    codex_parser_mod.resolve_state_db(),
                    os.path.join(tmp, 'state_10.sqlite'),
                )
                self.assertEqual(codex_parser_mod.resolve_state_db(explicit), explicit)

    def test_get_thread_stats_single_query_aggregation(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_file = os.path.join(tmp, 'state_6.sqlite')
            conn = sqlite3.connect(db_file)
            conn.execute('CREATE TABLE threads (id TEXT, model TEXT, tokens_used INT)')
            conn.executemany(
                'INSERT INTO threads VALUES (?, ?, ?)',
                [('t1', 'gpt-5', 1200), ('t2', 'gpt-5', 800), ('t3', 'o3', 500)],
            )
            conn.commit()
            conn.close()

            rows, total_sessions, total_tokens = codex_parser_mod.get_thread_stats(db_file)
            self.assertEqual(total_sessions, 3)
            self.assertEqual(total_tokens, 2500)
            by_model = {m: (s, t) for m, s, t in rows}
            self.assertEqual(by_model['gpt-5'], (2, 2000))

    def test_legacy_logs_fallback_requires_opt_in_env(self):
        with tempfile.TemporaryDirectory() as tmp:
            logs_db = os.path.join(tmp, 'logs_2.sqlite')
            conn = sqlite3.connect(logs_db)
            conn.execute('CREATE TABLE logs (id INTEGER PRIMARY KEY, feedback_log_body TEXT)')
            now = int(time.time())
            payload = json.dumps({
                'type': 'codex.rate_limits',
                'plan_type': 'chatgptplusplan',
                'rate_limits': {
                    'primary': {'used_percent': 35.0, 'window_minutes': 300, 'reset_at': now + 600},
                },
            }, separators=(',', ':'))
            conn.execute('INSERT INTO logs (feedback_log_body) VALUES (?)', (payload,))
            conn.commit()
            conn.close()

            with mock.patch.object(codex_quota, 'CODEX_LOGS', logs_db):
                with mock.patch.dict(os.environ, {}, clear=False):
                    os.environ.pop('USAGE_CODEX_LEGACY_LOGS', None)
                    self.assertIsNone(codex_quota._parse_logs_for_limits())

                with mock.patch.dict(os.environ, {'USAGE_CODEX_LEGACY_LOGS': '1'}):
                    parsed = codex_quota._parse_logs_for_limits()
                    self.assertIsNotNone(parsed)
                    self.assertAlmostEqual(parsed['primary_used_pct'], 35.0)


class DbPartialResetCacheAndPruneTests(unittest.TestCase):
    def setUp(self):
        _latest_cache.clear()
        self.conn = sqlite3.connect(':memory:')
        self.conn.row_factory = sqlite3.Row
        init_schema(self.conn)

    def tearDown(self):
        self.conn.close()
        _latest_cache.clear()

    def test_partial_multi_model_reset_preserves_model_sum_invariant(self):
        t0 = (int(time.time()) // 600) * 600 - 600
        t1 = t0 + 600
        # Cycle t0: Model A = 14,000, Model B = 6,000 -> Source = 20,000
        record_observation(
            self.conn, 'claude', t0,
            ParserResult(
                sessions=10, messages=20, input_tokens=20000, output_tokens=2000,
                models=[
                    ModelUsage(model_name='opus', input_tokens=14000, output_tokens=1400, messages=14),
                    ModelUsage(model_name='sonnet', input_tokens=6000, output_tokens=600, messages=6),
                ],
            ),
        )
        # Cycle t1: Model A's transcript directory is wiped (vanishes), while
        # Model B grows to 6,500 -> raw source total drops to 6,500 (< 20,000 * 0.5).
        record_observation(
            self.conn, 'claude', t1,
            ParserResult(
                sessions=4, messages=7, input_tokens=6500, output_tokens=650,
                models=[
                    ModelUsage(model_name='sonnet', input_tokens=6500, output_tokens=650, messages=7),
                ],
            ),
        )

        src_row = self.conn.execute(
            'SELECT input_tokens, output_tokens FROM usage_history WHERE source=? AND cycle_ts=?',
            ('claude', t1),
        ).fetchone()
        model_sum = self.conn.execute(
            'SELECT SUM(input_tokens) AS in_sum, SUM(output_tokens) AS out_sum '
            'FROM model_usage WHERE source=? AND cycle_ts=?',
            ('claude', t1),
        ).fetchone()

        # Rebased source total must equal 14,000 (carried opus) + 6,500 (sonnet) = 20,500,
        # NOT 20,000 + 6,500 = 26,500!
        self.assertEqual(src_row['input_tokens'], 20500)
        self.assertEqual(src_row['input_tokens'], model_sum['in_sum'])
        self.assertEqual(src_row['output_tokens'], 2050)
        self.assertEqual(src_row['output_tokens'], model_sum['out_sum'])

        report = check_integrity(self.conn)
        self.assertTrue(report['ok'], report['warnings'])
        self.assertEqual(report['checks']['model_sum_mismatches'], [])

    def test_record_quota_three_level_nesting_stores_composite_group(self):
        record_quota(self.conn, 'custom_src', 1000, {
            '_plan': 'Enterprise',
            'outer': {
                'inner': {
                    'daily_limit': {
                        'used': 25,
                        'limit': 100,
                        'remaining_pct': 75.0,
                        'refreshes_in_seconds': 3600,
                        'reset_at': 1900003600,
                    },
                },
            },
        })
        row = self.conn.execute(
            'SELECT source, model_group, limit_type, remaining_pct, reset_at FROM quota_snapshots'
        ).fetchone()
        self.assertEqual(row['source'], 'custom_src')
        self.assertEqual(row['model_group'], 'outer.inner')
        self.assertEqual(row['limit_type'], 'daily_limit')
        self.assertAlmostEqual(row['remaining_pct'], 75.0)
        self.assertEqual(row['reset_at'], 1900003600)

    def test_latest_usage_invalidates_cache_on_model_update_and_includes_delta_cost(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = os.path.join(tmp, 'test.db')
            conn = sqlite3.connect(db_path)
            conn.row_factory = sqlite3.Row
            init_schema(conn)
            try:
                record_observation(
                    conn, 'opencode', 1000,
                    ParserResult(
                        sessions=1, messages=2, input_tokens=100, output_tokens=50,
                        models=[ModelUsage(model_name='m1', input_tokens=100, output_tokens=50, cost=0.10)],
                    ),
                )
                record_observation(
                    conn, 'opencode', 1600,
                    ParserResult(
                        sessions=2, messages=4, input_tokens=300, output_tokens=150,
                        models=[ModelUsage(model_name='m1', input_tokens=300, output_tokens=150, cost=0.35)],
                    ),
                )
                first = latest_usage(conn, source='opencode', include_model_deltas=True)
                self.assertAlmostEqual(first['opencode']['models'][0]['cost'], 0.25)
                self.assertAlmostEqual(first['opencode']['model_deltas'][0]['cost'], 0.25)

                # Mutate model_usage cost on the same cycle_ts; fingerprint must invalidate cache.
                conn.execute(
                    'UPDATE model_usage SET cost = 0.60 WHERE source = ? AND cycle_ts = ?',
                    ('opencode', 1600),
                )
                conn.commit()
                second = latest_usage(conn, source='opencode', include_model_deltas=True)
                self.assertAlmostEqual(second['opencode']['models'][0]['cost'], 0.50)
                self.assertAlmostEqual(second['opencode']['model_deltas'][0]['cost'], 0.50)
            finally:
                conn.close()

    def test_prune_retains_per_model_anchor_and_prunes_quota_plans(self):
        now = int(time.time())
        old_t1 = now - 120 * 86400
        old_t2 = now - 100 * 86400
        recent_t = now - 3600

        # m_early only appeared before the cutoff; m_active appears before and after.
        record_observation(
            self.conn, 'agy', old_t1,
            ParserResult(
                sessions=1, messages=1, input_tokens=500, output_tokens=100,
                models=[
                    ModelUsage(model_name='m_early', input_tokens=200, output_tokens=40),
                    ModelUsage(model_name='m_active', input_tokens=300, output_tokens=60),
                ],
            ),
        )
        record_observation(
            self.conn, 'agy', old_t2,
            ParserResult(
                sessions=2, messages=2, input_tokens=800, output_tokens=160,
                models=[
                    ModelUsage(model_name='m_active', input_tokens=600, output_tokens=120),
                ],
            ),
        )
        record_observation(
            self.conn, 'agy', recent_t,
            ParserResult(
                sessions=3, messages=3, input_tokens=1000, output_tokens=200,
                models=[
                    ModelUsage(model_name='m_active', input_tokens=800, output_tokens=160),
                ],
            ),
        )
        record_quota(self.conn, 'agy', old_t1, {'_plan': 'OldPlan1'})
        record_quota(self.conn, 'agy', old_t2, {'_plan': 'OldPlan2'})
        record_quota(self.conn, 'agy', recent_t, {'_plan': 'CurrentPlan'})

        prune(self.conn, retention_days=90)

        # m_active's old_t1 row is pruned, old_t2 anchor is kept; m_early's old_t1 anchor is kept.
        kept_models = self.conn.execute(
            'SELECT model_name, cycle_ts FROM model_usage ORDER BY model_name, cycle_ts'
        ).fetchall()
        self.assertEqual(
            [(r['model_name'], r['cycle_ts']) for r in kept_models],
            [('m_active', old_t2), ('m_active', recent_t), ('m_early', old_t1)],
        )

        # quota_plans prunes old_t1 while keeping old_t2 (newest pre-cutoff) and recent_t.
        kept_plans = self.conn.execute(
            'SELECT cycle_ts, plan FROM quota_plans ORDER BY cycle_ts'
        ).fetchall()
        self.assertEqual(
            [(r['cycle_ts'], r['plan']) for r in kept_plans],
            [(old_t2, 'OldPlan2'), (recent_t, 'CurrentPlan')],
        )


class IntegrityLeftJoinAndBoundingTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(':memory:')
        self.conn.row_factory = sqlite3.Row
        init_schema(self.conn)

    def tearDown(self):
        self.conn.close()

    def test_left_join_catches_missing_model_cycle_without_flagging_modelless_source(self):
        now = int(time.time())
        # Source 'codex_lite' has never recorded model_usage -> must NOT warn.
        record_observation(self.conn, 'codex_lite', now, ParserResult(sessions=1, messages=1, input_tokens=5000))
        # Source 'claude' tracks models on cycle 1, then loses all model rows on cycle 2 -> MUST warn.
        record_observation(
            self.conn, 'claude', now - 600,
            ParserResult(
                sessions=1, messages=1, input_tokens=1000, output_tokens=100,
                models=[ModelUsage(model_name='sonnet', input_tokens=1000, output_tokens=100)],
            ),
        )
        self.conn.execute(
            'INSERT INTO usage_history (source, cycle_ts, sessions, messages, input_tokens, output_tokens, cache_read, cache_write) '
            'VALUES (?, ?, 2, 2, 2000, 200, 0, 0)',
            ('claude', now),
        )
        record_status(self.conn, 'claude', 'usage', now, True, None, 5.0)
        self.conn.commit()

        report = check_integrity(self.conn)
        self.assertEqual(len(report['checks']['model_sum_mismatches']), 1)
        self.assertEqual(report['checks']['model_sum_mismatches'][0]['source'], 'claude')
        self.assertTrue(any('claude' in w for w in report['warnings']))
        self.assertFalse(any('codex_lite' in w for w in report['warnings']))

    def test_since_cycle_bounds_pairing_while_keeping_staleness_global(self):
        now = int(time.time())
        ancient = now - 86400 * 5
        # Orphaned usage_history row (no collection_status) far in the past + stale source
        self.conn.execute(
            "INSERT INTO usage_history (source, cycle_ts, sessions, messages, input_tokens, output_tokens, cache_read, cache_write) "
            "VALUES ('agy', ?, 1, 1, 50, 0, 0, 0)",
            (ancient,),
        )
        self.conn.execute(
            "INSERT INTO usage_history (source, cycle_ts, sessions, messages, input_tokens, output_tokens, cache_read, cache_write) "
            "VALUES ('stale_src', ?, 1, 1, 100, 0, 0, 0)",
            (ancient,),
        )
        record_status(self.conn, 'stale_src', 'usage', ancient, True, None, 1.0)
        record_observation(self.conn, 'agy', now, ParserResult(sessions=1, messages=1, input_tokens=100))
        self.conn.commit()

        unbounded = check_integrity(self.conn)
        self.assertEqual(unbounded['checks']['rows_missing_status'], 1)

        bounded = check_integrity(self.conn, since_cycle=now - 3600)
        self.assertEqual(bounded['checks']['rows_missing_status'], 0)
        self.assertIn('stale_src', bounded['checks']['stale_sources'])


class ApiSecurityAndEndpointsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, 'api_test.db')
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        init_schema(conn)
        now = (int(time.time()) // 600) * 600
        record_observation(
            conn, 'opencode', now - 600,
            ParserResult(
                sessions=1, messages=2, input_tokens=100, output_tokens=50,
                models=[ModelUsage(model_name='m1', input_tokens=100, output_tokens=50, cost=0.10)],
            ),
        )
        record_observation(
            conn, 'opencode', now,
            ParserResult(
                sessions=2, messages=5, input_tokens=400, output_tokens=150,
                models=[ModelUsage(model_name='m1', input_tokens=400, output_tokens=150, cost=0.45)],
            ),
        )
        conn.close()
        api_mod._quota_cache.clear()
        api_mod._last_fetch_attempt.clear()
        _latest_cache.clear()
        cfg = Config(db_path=self.db_path, poll_interval=600, force_min_interval=10)
        self.client = TestClient(api_mod.create_app(cfg=cfg))

    def tearDown(self):
        self.tmp.cleanup()
        api_mod._quota_cache.clear()
        api_mod._last_fetch_attempt.clear()
        _latest_cache.clear()

    def test_security_headers_and_api_cache_control(self):
        resp = self.client.get('/api/usage/latest')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.headers.get('x-content-type-options'), 'nosniff')
        self.assertEqual(resp.headers.get('x-frame-options'), 'DENY')
        self.assertEqual(resp.headers.get('referrer-policy'), 'no-referrer')
        self.assertEqual(resp.headers.get('cache-control'), 'no-store')
        csp = resp.headers.get('content-security-policy', '')
        self.assertIn("default-src 'self'", csp)
        self.assertIn("frame-ancestors 'none'", csp)

        for icon_path, expected_ct in (
            ('/favicon.ico', 'image/x-icon'),
            ('/static/favicon.svg', 'image/svg+xml'),
            ('/static/apple-touch-icon.png', 'image/png'),
        ):
            icon_resp = self.client.get(icon_path)
            self.assertEqual(icon_resp.status_code, 200, icon_path)
            self.assertIn(expected_ct, icon_resp.headers.get('content-type', ''))
        self.assertEqual(self.client.head('/favicon.ico').status_code, 200)

    def test_single_source_latest_honors_deltas_query_param(self):
        resp = self.client.get('/api/usage/opencode/latest?deltas=true')
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        deltas = body['opencode']['model_deltas']
        self.assertEqual(len(deltas), 1)
        self.assertEqual(deltas[0]['input_tokens'], 300)
        self.assertAlmostEqual(deltas[0]['cost'], 0.35)

    def test_combined_forced_quota_persists_live_snapshot(self):
        import source_registry
        fake_entry = mock.Mock()
        fake_entry.has_quota = True
        fake_entry.quota_collector = lambda: {'total_cost': 9.75}
        fake_entry.quota_normalizer = opencode_quota.normalize_opencode_quota

        with mock.patch.object(source_registry, 'get_all_sources', return_value={'opencode': fake_entry}), \
             mock.patch.object(source_registry, 'get_source', return_value=fake_entry):
            resp = self.client.get('/api/quota/latest?force=true')
            self.assertEqual(resp.status_code, 200)
            data = resp.json()
            self.assertAlmostEqual(data['opencode']['opencode']['total_cost']['used'], 9.75)

        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            stored = latest_quota(conn, source='opencode')
            self.assertAlmostEqual(stored['opencode']['opencode']['total_cost']['used'], 9.75)
        finally:
            conn.close()

    def test_sqlite_adapter_blocks_parent_traversal_segments_only(self):
        with self.assertRaises(ValueError):
            SqliteAdapter('/tmp/../etc/passwd', 'SELECT 1')
        # Double dots inside a filename (not a '..' path segment) are safe.
        adapter = SqliteAdapter('/tmp/my..archive.sqlite', 'SELECT 1')
        self.assertEqual(adapter.db_path, '/tmp/my..archive.sqlite')


class FrontendEsModuleTests(unittest.TestCase):
    def test_combined_derive_window_alignment_and_source_color_sanitization(self):
        import shutil
        node_bin = shutil.which('node')
        if not node_bin:
            self.skipTest('node runtime not available')

        repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
        with tempfile.TemporaryDirectory() as tmp_js_root:
            shutil.copytree(
                os.path.join(repo_root, 'frontend', 'js'),
                os.path.join(tmp_js_root, 'frontend', 'js'),
            )
            with open(os.path.join(tmp_js_root, 'package.json'), 'w') as pkg:
                json.dump({'type': 'module'}, pkg)

            script = r"""
import path from 'node:path';
import assert from 'node:assert/strict';
import { pathToFileURL } from 'node:url';

const root = process.env.REPO_ROOT;
Object.defineProperty(globalThis, 'navigator', { value: { onLine: true }, configurable: true, writable: true });
globalThis.window = { innerWidth: 1280 };
globalThis.document = {
    documentElement: { style: { setProperty() {} } },
    head: { appendChild() {} },
    createElement: () => ({ style: {}, classList: { remove() {} }, append() {} }),
    getElementById: () => null,
};
globalThis.fetch = async () => ({
    ok: true,
    json: async () => [
        { name: 'agy', display_name: 'Antigravity', color: 'oklch(0.70 0.16 300)' },
        { name: 'opencode', display_name: 'OpenCode', color: 'red; background:url(javascript:1)' },
    ],
});

const sourcesMod = await import(pathToFileURL(path.join(root, 'frontend/js/sources.js')).href);
await sourcesMod.ready;
assert.equal(sourcesMod.getSourceColor('agy'), 'oklch(0.70 0.16 300)');
assert.notEqual(sourcesMod.getSourceColor('opencode'), 'red; background:url(javascript:1)');
assert.ok(sourcesMod.getSourceColor('opencode').startsWith('oklch('));

const { state } = await import(pathToFileURL(path.join(root, 'frontend/js/state.js')).href);
const { computeOverviewFromHistory, computeModelsFromHistory } = await import(
    pathToFileURL(path.join(root, 'frontend/js/derive.js')).href
);

state.currentSource = 'combined';
const history = {
    agy: [
        {
            timestamp: '2026-11-13 00:00:00',
            sessions: 10, messages: 20, input_tokens: 1000, output_tokens: 200, cache_read: 50,
            models: [{ model_name: 'gemini-2.5-pro', messages: 20, input_tokens: 1000, output_tokens: 200, cost: 0.10 }],
        },
        {
            timestamp: '2026-11-13 02:00:00',
            sessions: 12, messages: 28, input_tokens: 2500, output_tokens: 500, cache_read: 150,
            models: [{ model_name: 'gemini-2.5-pro', messages: 28, input_tokens: 2500, output_tokens: 500, cost: 0.25 }],
        },
    ],
    // Paused 30 days earlier — must NOT pollute today's 1d delta!
    opencode: [
        {
            timestamp: '2026-10-10 00:00:00',
            sessions: 1, messages: 5, input_tokens: 5000, output_tokens: 1000, cache_read: 0,
            models: [{ model_name: 'opencode/old-model', messages: 5, input_tokens: 5000, output_tokens: 1000, cost: 1.00 }],
        },
        {
            timestamp: '2026-10-10 06:00:00',
            sessions: 5, messages: 25, input_tokens: 15000, output_tokens: 3000, cache_read: 0,
            models: [{ model_name: 'opencode/old-model', messages: 25, input_tokens: 15000, output_tokens: 3000, cost: 3.00 }],
        },
    ],
};

const overview1d = computeOverviewFromHistory(history, '1d');
assert.equal(overview1d.sessions, 2);
assert.equal(overview1d.messages, 8);
assert.equal(overview1d.input_tokens, 1500);
assert.equal(overview1d.output_tokens, 300);
assert.equal(overview1d.cache_read, 100);

const models1d = computeModelsFromHistory(history, '1d');
assert.equal(models1d.length, 1);
assert.equal(models1d[0].model_name, 'gemini-2.5-pro');
assert.equal(models1d[0].input_tokens, 1500);
assert.equal(models1d[0].output_tokens, 300);

const { formatLabel, formatNum, formatCost } = await import(pathToFileURL(path.join(root, 'frontend/js/format.js')).href);
assert.equal(formatNum(6892220000), '6.89B');
assert.equal(formatNum(439100000), '439.10M');
assert.equal(formatCost(1973.22), '$1,973.22');
assert.equal(formatCost(0.004), '<$0.01');

const { renderMeterRow } = await import(pathToFileURL(path.join(root, 'frontend/js/ui/quota.js')).href);
const fullMeterHtml = renderMeterRow('Session (5h)', '100.0%', 100, 'green', 'Resets in 5 hr (Nov 20, 4:00 AM)');
assert.ok(!fullMeterHtml.includes('danger'), '100% remaining quota must not render danger ticks');
assert.equal((fullMeterHtml.match(/meter-tick filled ok/g) || []).length, 24);
assert.ok(fullMeterHtml.includes('>5 hr<'), 'inline refresh badge strips prefix and parenthetical timestamp');
const lowMeterHtml = renderMeterRow('Session (5h)', '12.5%', 12.5, 'red', '');
assert.equal((lowMeterHtml.match(/meter-tick filled danger/g) || []).length, 3);

const desktopLbl = formatLabel('2026-11-13 14:30:00');
assert.equal(typeof desktopLbl, 'string');
assert.ok(desktopLbl.length > 4);
globalThis.window.innerWidth = 480;
const mobileLbl = formatLabel('2026-11-13 14:30:00');
assert.equal(typeof mobileLbl, 'string');
assert.ok(mobileLbl.length > 4);
"""
            proc = subprocess.run(
                [node_bin, '--input-type=module', '-e', script],
                env={**os.environ, 'REPO_ROOT': tmp_js_root},
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)


class PerformanceOptimizationTests(unittest.TestCase):
    def setUp(self):
        clear_caches()
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, 'perf.db')
        self.conn = sqlite3.connect(self.db_path)
        self.conn.row_factory = sqlite3.Row
        init_schema(self.conn)

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()
        clear_caches()

    def test_incremental_series_cache_append_cross_source_and_same_cycle_replace(self):
        t0 = 1700000400
        record_observation(
            self.conn, 'agy', t0,
            ParserResult(
                sessions=1, messages=2, input_tokens=1000, output_tokens=200,
                models=[
                    ModelUsage(model_name='gemini-2.5-pro', messages=2, input_tokens=1000, output_tokens=200, cost=0.10),
                ],
            ),
        )
        record_observation(
            self.conn, 'agy', t0 + 600,
            ParserResult(
                sessions=2, messages=5, input_tokens=2500, output_tokens=500,
                models=[
                    ModelUsage(model_name='gemini-2.5-pro', messages=4, input_tokens=2000, output_tokens=400, cost=0.22),
                    ModelUsage(model_name='gemini-2.5-flash', messages=1, input_tokens=500, output_tokens=100, cost=0.02),
                ],
            ),
        )

        # Warm both usage and model caches for 'agy'
        u1 = latest_usage(self.conn, source='agy', include_model_deltas=True)
        self.assertEqual(u1['agy']['input_tokens'], 1500)
        self.assertEqual(u1['agy']['output_tokens'], 300)

        # Cross-source insert for 'claude' must not corrupt or break 'agy' cache
        record_observation(
            self.conn, 'claude', t0 + 600,
            ParserResult(
                sessions=1, messages=1, input_tokens=400, output_tokens=80,
                models=[ModelUsage(model_name='claude-sonnet-4', messages=1, input_tokens=400, output_tokens=80, cost=0.05)],
            ),
        )
        u_after_other = latest_usage(self.conn, source='agy')
        self.assertEqual(u_after_other['agy']['input_tokens'], 1500)

        # Incremental poll append on 'agy' (t0 + 1200)
        record_observation(
            self.conn, 'agy', t0 + 1200,
            ParserResult(
                sessions=3, messages=9, input_tokens=4200, output_tokens=900,
                models=[
                    ModelUsage(model_name='gemini-2.5-pro', messages=6, input_tokens=3000, output_tokens=600, cost=0.35),
                    ModelUsage(model_name='gemini-2.5-flash', messages=3, input_tokens=1200, output_tokens=300, cost=0.06),
                ],
            ),
        )
        u_appended = latest_usage(self.conn, source='agy', include_model_deltas=True)
        h_appended = history(self.conn, source='agy', with_models=False)
        self.assertEqual(len(h_appended), 3)
        self.assertEqual(u_appended['agy']['input_tokens'], 3200)
        self.assertEqual(h_appended[-1]['input_tokens'], 3200)
        self.assertEqual(h_appended[-1]['delta_input_tokens'], 1700)
        deltas_by_name = {m['model_name']: m for m in u_appended['agy']['model_deltas']}
        self.assertEqual(deltas_by_name['gemini-2.5-pro']['input_tokens'], 1000)
        self.assertEqual(deltas_by_name['gemini-2.5-flash']['input_tokens'], 700)

        # Same-cycle INSERT OR REPLACE on t0 + 1200 must invalidate and rebuild cleanly
        record_observation(
            self.conn, 'agy', t0 + 1200,
            ParserResult(
                sessions=3, messages=10, input_tokens=5000, output_tokens=1000,
                models=[
                    ModelUsage(model_name='gemini-2.5-pro', messages=7, input_tokens=3800, output_tokens=700, cost=0.42),
                    ModelUsage(model_name='gemini-2.5-flash', messages=3, input_tokens=1200, output_tokens=300, cost=0.06),
                ],
            ),
        )
        u_replaced = latest_usage(self.conn, source='agy')
        self.assertEqual(u_replaced['agy']['input_tokens'], 4000)
        models_by_name = {m['model_name']: m for m in u_replaced['agy']['models']}
        self.assertEqual(models_by_name['gemini-2.5-pro']['input_tokens'], 2800)

    def test_downsample_history_preserves_totals_spikes_and_12_cycle_tail(self):
        base_ts = 1700000400
        for i in range(600):
            cts = base_ts + i * 600
            # Inject a large 50,000-token burst at cycle 250
            burst = 50000 if i >= 250 else 0
            inp = 1000 + i * 100 + burst
            out = 200 + i * 20
            record_observation(
                self.conn, 'codex', cts,
                ParserResult(sessions=1 + i // 10, messages=1 + i, input_tokens=inp, output_tokens=out),
            )

        raw_rows = history(self.conn, source='codex', with_models=False)
        self.assertEqual(len(raw_rows), 600)
        ds_rows = downsample_history(raw_rows, max_points=80)
        self.assertLessEqual(len(ds_rows), 80)

        # Cumulative end total must match 100%
        self.assertEqual(ds_rows[-1]['input_tokens'], raw_rows[-1]['input_tokens'])
        self.assertEqual(ds_rows[-1]['output_tokens'], raw_rows[-1]['output_tokens'])

        # Sum of per-bucket deltas must equal sum of raw per-cycle deltas (no lost spikes)
        self.assertEqual(
            sum(r['delta_input_tokens'] for r in ds_rows),
            sum(r['delta_input_tokens'] for r in raw_rows),
        )
        self.assertGreaterEqual(max(r['delta_input_tokens'] for r in ds_rows), 50100)

        # Newest 12 cycles must be preserved verbatim at 10-min resolution for strip.js
        self.assertEqual(
            [r['cycle_ts'] for r in ds_rows[-12:]],
            [r['cycle_ts'] for r in raw_rows[-12:]],
        )

    def test_summary_and_batch_history_endpoints_handle_paused_sources(self):
        old_ts = 1700000400
        now_ts = old_ts + 30 * 86400

        # 'opencode' had lifetime activity 30 days ago, then paused completely
        record_observation(
            self.conn, 'opencode', old_ts,
            ParserResult(
                sessions=1, messages=5, input_tokens=5000, output_tokens=1000,
                models=[ModelUsage(model_name='opencode/old', messages=5, input_tokens=5000, output_tokens=1000, cost=0.50)],
            ),
        )
        record_observation(
            self.conn, 'opencode', old_ts + 600,
            ParserResult(
                sessions=3, messages=15, input_tokens=25000, output_tokens=4000,
                models=[ModelUsage(model_name='opencode/old', messages=15, input_tokens=25000, output_tokens=4000, cost=2.50)],
            ),
        )

        # 'agy' is active today across 3 cycles
        for idx, (inp, out, cost) in enumerate(((1000, 200, 0.10), (2200, 450, 0.22), (3500, 700, 0.35))):
            record_observation(
                self.conn, 'agy', now_ts + idx * 600,
                ParserResult(
                    sessions=10 + idx, messages=20 + idx * 4, input_tokens=inp, output_tokens=out,
                    models=[ModelUsage(model_name='gemini-2.5-pro', messages=20 + idx * 4, input_tokens=inp, output_tokens=out, cost=cost)],
                ),
            )

        cfg = Config(db_path=self.db_path, poll_interval=600, force_min_interval=10)
        client = TestClient(api_mod.create_app(cfg=cfg))

        # 1. Combined 1d summary includes ONLY today's 'agy' delta (paused 'opencode' contributes 0)
        resp_sum = client.get('/api/usage/summary?range=1d')
        self.assertEqual(resp_sum.status_code, 200)
        body_sum = resp_sum.json()
        self.assertEqual(body_sum['overview']['input_tokens'], 2500)
        self.assertEqual(body_sum['overview']['output_tokens'], 500)
        self.assertEqual(len(body_sum['models']), 1)
        self.assertEqual(body_sum['models'][0]['model_name'], 'gemini-2.5-pro')
        self.assertEqual(body_sum['models'][0]['source'], 'agy')
        self.assertEqual(body_sum['models'][0]['input_tokens'], 2500)

        # 2. Single-source 'opencode' 1d summary anchors to opencode's own newest cycle
        resp_oc = client.get('/api/usage/opencode/summary?range=1d')
        self.assertEqual(resp_oc.status_code, 200)
        self.assertEqual(resp_oc.json()['overview']['input_tokens'], 20000)

        # 3. Unknown source returns 404
        self.assertEqual(client.get('/api/usage/not-a-source/summary').status_code, 404)

        # 4. History omits per-cycle models by default, includes them with ?with_models=true
        resp_hist_slim = client.get('/api/usage/agy/history?range=1d')
        self.assertEqual(resp_hist_slim.status_code, 200)
        self.assertNotIn('models', resp_hist_slim.json()[-1])

        resp_hist_full = client.get('/api/usage/agy/history?range=1d&with_models=true')
        self.assertEqual(resp_hist_full.status_code, 200)
        self.assertIn('models', resp_hist_full.json()[-1])

        # 5. Batch by_source=true returns carry-in anchor for paused 'opencode'
        resp_batch = client.get('/api/usage/history?by_source=true&range=1d&max_points=400')
        self.assertEqual(resp_batch.status_code, 200)
        batch = resp_batch.json()
        self.assertEqual(len(batch['agy']), 3)
        # Paused opencode gets 1 carry-in anchor row holding its 20,000 derived cumulative total
        self.assertEqual(len(batch['opencode']), 1)
        self.assertEqual(batch['opencode'][0]['input_tokens'], 20000)

        # 6. Out-of-bounds max_points rejected by FastAPI validation
        self.assertEqual(client.get('/api/usage/history?max_points=-1').status_code, 422)
        self.assertEqual(client.get('/api/usage/history?max_points=999999').status_code, 422)

    def test_new_model_appearing_mid_window_preserves_first_cycle_and_blocks_phantom_spike(self):
        t0 = 1700000400
        # t0: baseline with opus only
        record_observation(
            self.conn, 'claude', t0,
            ParserResult(
                sessions=1, messages=5, input_tokens=100, output_tokens=500,
                models=[ModelUsage(model_name='claude-opus-5-5', messages=5, input_tokens=100, output_tokens=500, cost=0.05)],
            ),
        )
        # t0+600: opus grows +300 out, sonnet-5-5 newly appears with 200 out -> source grows +500 out
        record_observation(
            self.conn, 'claude', t0 + 600,
            ParserResult(
                sessions=2, messages=9, input_tokens=150, output_tokens=1000,
                models=[
                    ModelUsage(model_name='claude-opus-5-5', messages=7, input_tokens=130, output_tokens=800, cost=0.08),
                    ModelUsage(model_name='claude-sonnet-5-5', messages=2, input_tokens=20, output_tokens=200, cost=0.01),
                ],
            ),
        )
        # t0+1200: parser format update exposes pre-existing 'legacy-model' (50,000 out) while source_delta == 0
        record_observation(
            self.conn, 'claude', t0 + 1200,
            ParserResult(
                sessions=2, messages=9, input_tokens=150, output_tokens=1000,
                models=[
                    ModelUsage(model_name='claude-opus-5-5', messages=7, input_tokens=130, output_tokens=800, cost=0.08),
                    ModelUsage(model_name='claude-sonnet-5-5', messages=2, input_tokens=20, output_tokens=200, cost=0.01),
                    ModelUsage(model_name='legacy-model', messages=100, input_tokens=10000, output_tokens=50000, cost=5.00),
                ],
            ),
        )

        ws = window_summary(self.conn, source='claude', range_seconds=86400)
        self.assertEqual(ws['overview']['output_tokens'], 500)
        by_m = {m['model_name']: m for m in ws['models']}
        self.assertEqual(by_m['claude-opus-5-5']['output_tokens'], 300)
        self.assertEqual(by_m['claude-sonnet-5-5']['output_tokens'], 200)
        self.assertNotIn('legacy-model', by_m)

    def test_prune_noop_keeps_series_cache_warm_and_named_tz_parsed(self):
        t0 = (int(time.time()) // 600) * 600
        record_observation(
            self.conn, 'codex', t0,
            ParserResult(
                sessions=1, messages=1, input_tokens=500, output_tokens=0,
                models=[ModelUsage(model_name='gpt-5.6-terra', messages=1, input_tokens=500)],
            ),
        )
        latest_usage(self.conn, source='codex')
        self.assertGreater(len(_latest_cache), 0)

        # Pruning with nothing older than retention_days must NOT clear _latest_cache
        prune(self.conn, retention_days=90)
        self.assertGreater(len(_latest_cache), 0)

        # Named timezone reset strings emitted by `agy -p /usage` parse cleanly
        ts_cst = parse_iso_timestamp('2030-11-24 17:24 CST')
        ts_iso = parse_iso_timestamp('2030-11-24T23:24:00Z')
        self.assertEqual(ts_cst, ts_iso)


class CollectorUpgradesTests(unittest.TestCase):
    """Tests for upgraded usage & quota collectors across Codex, OpenCode, AGY, and Claude."""

    def test_codex_rollout_incremental_splits_tokens_and_reads_rollout_quota(self):
        from parsers.codex import CodexParser, _ROLLOUT_CACHE
        from pricing import estimate_codex_cost

        with tempfile.TemporaryDirectory() as tmp:
            rollout = os.path.join(tmp, 'rollout-1.jsonl')
            future_reset = int(time.time()) + 7200
            lines = [
                {'timestamp': '2026-11-20T10:00:00Z', 'type': 'turn_context',
                 'payload': {'model': 'gpt-5.6-terra'}},
                {'timestamp': '2026-11-20T10:00:05Z', 'type': 'event_msg',
                 'payload': {
                     'type': 'token_count',
                     'info': {'total_token_usage': {
                         'input_tokens': 1000, 'cached_input_tokens': 800,
                         'cache_write_input_tokens': 0, 'output_tokens': 150,
                         'reasoning_output_tokens': 50, 'total_tokens': 1150,
                     }},
                     'rate_limits': {
                         'limit_id': 'codex',
                         'plan_type': 'plus',
                         'primary': {'used_percent': 22.5, 'window_minutes': 300, 'resets_at': future_reset},
                     },
                 }},
                # Duplicate heartbeat with identical cumulative totals must NOT double-count
                {'timestamp': '2026-11-20T10:00:06Z', 'type': 'event_msg',
                 'payload': {
                     'type': 'token_count',
                     'info': {'total_token_usage': {
                         'input_tokens': 1000, 'cached_input_tokens': 800,
                         'cache_write_input_tokens': 0, 'output_tokens': 150,
                         'total_tokens': 1150,
                     }},
                 }},
            ]
            with open(rollout, 'w') as f:
                for obj in lines:
                    f.write(json.dumps(obj) + '\n')

            db_file = os.path.join(tmp, 'state_9.sqlite')
            conn = sqlite3.connect(db_file)
            conn.execute(
                'CREATE TABLE threads (id TEXT, model TEXT, tokens_used INT, rollout_path TEXT, updated_at INT)'
            )
            conn.execute(
                'INSERT INTO threads VALUES (?, ?, ?, ?, ?)',
                ('t1', 'gpt-5.6-terra', 1150, rollout, int(time.time())),
            )
            conn.commit()
            conn.close()

            try:
                r1 = CodexParser(state_db=db_file).parse()
                self.assertEqual(r1.sessions, 1)
                self.assertEqual(r1.messages, 1)
                self.assertEqual(r1.input_tokens, 200)   # 1000 - 800 cached
                self.assertEqual(r1.cache_read, 800)
                self.assertEqual(r1.output_tokens, 150)
                self.assertGreater(r1.models[0].cost, 0.0)
                self.assertAlmostEqual(
                    r1.models[0].cost,
                    estimate_codex_cost('gpt-5.6-terra', 200, 150, 800),
                )

                # Append a second turn in-place; incremental byte-offset seek picks up delta
                with open(rollout, 'a') as f:
                    f.write(json.dumps({
                        'timestamp': '2026-11-20T10:02:00Z', 'type': 'event_msg',
                        'payload': {
                            'type': 'token_count',
                            'info': {'total_token_usage': {
                                'input_tokens': 1500, 'cached_input_tokens': 1200,
                                'cache_write_input_tokens': 0, 'output_tokens': 250,
                                'total_tokens': 1750,
                            }},
                        },
                    }) + '\n')
                conn = sqlite3.connect(db_file)
                conn.execute('UPDATE threads SET tokens_used = 1750')
                conn.commit()
                conn.close()

                r2 = CodexParser(state_db=db_file).parse()
                self.assertEqual(r2.messages, 2)
                self.assertEqual(r2.input_tokens, 300)
                self.assertEqual(r2.cache_read, 1200)
                self.assertEqual(r2.output_tokens, 250)

                # Rollout quota fast-path reads snake_case rate_limits with zero subprocesses
                with mock.patch.object(codex_quota, 'CODEX_DB', db_file), \
                     mock.patch.object(codex_parser_mod, 'resolve_state_db', return_value=db_file), \
                     mock.patch.object(codex_quota.subprocess, 'Popen') as popen_spy:
                    rl = codex_quota._read_rollout_rate_limits(max_age_seconds=900.0)
                    popen_spy.assert_not_called()
                    self.assertIsNotNone(rl)
                    self.assertAlmostEqual(rl['primary_used_pct'], 22.5)
                    self.assertEqual(rl['plan_type'], 'plus')
            finally:
                _ROLLOUT_CACHE.pop(rollout, None)

    def test_opencode_direct_sqlite_incremental_and_session_deletion_retention(self):
        from parsers.opencode import _SQLITE_CACHE

        with tempfile.TemporaryDirectory() as tmp:
            oc_db = os.path.join(tmp, 'opencode.db')
            conn = sqlite3.connect(oc_db)
            conn.execute('CREATE TABLE session_v2 (id TEXT PRIMARY KEY, parent_id TEXT)')
            conn.execute('CREATE TABLE session_message (id TEXT PRIMARY KEY, session_id TEXT, type TEXT, data TEXT)')
            conn.executemany('INSERT INTO session_v2 VALUES (?, ?)', [('s1', None), ('s2', None), ('s2_child', 's2')])
            conn.executemany(
                'INSERT INTO session_message VALUES (?, ?, ?, ?)',
                [
                    ('m1', 's1', 'user', json.dumps({'text': 'hi'})),
                    ('m2', 's1', 'assistant', json.dumps({
                        'model': {'providerID': 'anthropic', 'id': 'claude-sonnet-5'},
                        'cost': 0.25,
                        'tokens': {'input': 1000, 'output': 200, 'reasoning': 50, 'cache': {'read': 400, 'write': 10}},
                    })),
                    ('m3', 's2', 'user', json.dumps({'text': 'yo'})),
                    ('m4', 's2', 'assistant', json.dumps({
                        'model': {'providerID': 'openai', 'id': 'gpt-5'},
                        'cost': 0.10,
                        'tokens': {'input': 500, 'output': 100, 'reasoning': 0, 'cache': {'read': 0, 'write': 0}},
                    })),
                ],
            )
            conn.commit()
            conn.close()

            try:
                p1 = OpenCodeParser(db_path=oc_db)
                r1 = p1.parse()
                self.assertEqual(r1.sessions, 2)  # s2_child has parent_id != None
                self.assertEqual(r1.messages, 4)  # 2 user prompts + 2 assistant steps
                self.assertEqual(r1.input_tokens, 1500)
                self.assertEqual(r1.output_tokens, 350)  # (200+50) + 100
                self.assertEqual(r1.cache_read, 400)
                self.assertAlmostEqual(sum(m.cost for m in r1.models), 0.35)

                # Delete session s1 and append a new assistant step to s2: counters must NOT drop!
                conn = sqlite3.connect(oc_db)
                conn.execute("DELETE FROM session_v2 WHERE id='s1'")
                conn.execute("DELETE FROM session_message WHERE session_id='s1'")
                conn.execute(
                    'INSERT INTO session_message VALUES (?, ?, ?, ?)',
                    ('m5', 's2', 'assistant', json.dumps({
                        'model': {'providerID': 'openai', 'id': 'gpt-5'},
                        'cost': 0.05,
                        'tokens': {'input': 300, 'output': 60, 'reasoning': 0, 'cache': {'read': 0, 'write': 0}},
                    })),
                )
                conn.commit()
                conn.close()

                p2 = OpenCodeParser(db_path=oc_db, state=json.loads(json.dumps(r1.state)))
                r2 = p2.parse()
                self.assertEqual(r2.sessions, 2)
                self.assertEqual(r2.messages, 5)
                self.assertEqual(r2.input_tokens, 1800)
                self.assertEqual(r2.output_tokens, 410)
                self.assertAlmostEqual(sum(m.cost for m in r2.models), 0.40)
            finally:
                _SQLITE_CACHE.pop(oc_db, None)

    def test_claude_oauth_refresh_in_memory_and_agy_wal_fingerprint_stability(self):
        import claude_quota as cq_mod
        import quota_parser as qp_mod
        from parsers.agy import AgyParser, _DB_CACHE as AGY_DB_CACHE, _ROW_WATERMARK_CACHE
        from setup_mock_sources import build_agy_protobuf

        with tempfile.TemporaryDirectory() as tmp:
            # 1. Expired Claude accessToken automatically refreshes via refreshToken in memory
            cred_file = os.path.join(tmp, 'creds.json')
            with open(cred_file, 'w') as f:
                json.dump({
                    'claudeAiOauth': {
                        'accessToken': 'expired-tok',
                        'refreshToken': 'valid-refresh-tok',
                        'expiresAt': 1000,
                        'subscriptionType': 'max',
                    }
                }, f)

            calls = []

            class _FakeResp:
                def __init__(self, body):
                    self._body = json.dumps(body).encode('utf-8')

                def read(self):
                    return self._body

                def __enter__(self):
                    return self

                def __exit__(self, *a):
                    return False

            def fake_urlopen(req, timeout=10):
                calls.append(req.full_url)
                if req.full_url == cq_mod.OAUTH_TOKEN_URL:
                    return _FakeResp({'access_token': 'fresh-mem-tok', 'expires_in': 3600})
                self.assertEqual(req.get_header('Authorization'), 'Bearer fresh-mem-tok')
                return _FakeResp({
                    'five_hour': {'utilization': 12.0, 'resets_at': '2030-01-01T00:00:00Z'},
                    'seven_day': {'utilization': 34.0, 'resets_at': '2030-01-05T00:00:00Z'},
                })

            cq_mod._OAUTH_MEM_CACHE.clear()
            try:
                with mock.patch.object(cq_mod, 'CREDENTIALS_PATH', cred_file), \
                     mock.patch.object(cq_mod.urllib.request, 'urlopen', side_effect=fake_urlopen):
                    q = cq_mod.fetch_claude_quota(network_timeout=3)
                    self.assertNotIn('error', q)
                    self.assertEqual(q['subscription_type'], 'max')
                    self.assertAlmostEqual(q['five_hour']['utilization'], 12.0)
                    self.assertEqual(calls, [cq_mod.OAUTH_TOKEN_URL, cq_mod.USAGE_URL])
            finally:
                cq_mod._OAUTH_MEM_CACHE.clear()

            # 2. AGY WAL-mode DB does NOT self-invalidate its -shm fingerprint on mode=ro close
            conv_dir = os.path.join(tmp, 'agy_conv')
            os.makedirs(conv_dir)
            wal_db = os.path.join(conv_dir, 'wal_session.db')
            wconn = sqlite3.connect(wal_db)
            wconn.execute('PRAGMA journal_mode=WAL')
            wconn.execute('CREATE TABLE gen_metadata (idx INTEGER, data BLOB)')
            wconn.execute(
                'INSERT INTO gen_metadata VALUES (0, ?)',
                (build_agy_protobuf(input_tokens=400, output_tokens=80, cache_read=20, model_name='gemini-3-flash'),),
            )
            wconn.commit()
            wconn.close()

            try:
                p = AgyParser(conv_dir=conv_dir, ide_conv_dir=conv_dir)
                p.parse()
                with mock.patch.object(AgyParser, '_extract_conv_usage', wraps=AgyParser._extract_conv_usage) as spy:
                    p.parse()
                    spy.assert_not_called()
            finally:
                AGY_DB_CACHE.pop((conv_dir, conv_dir, ''), None)
                _ROW_WATERMARK_CACHE.pop(wal_db, None)

            # 3. _try_connect_rpc stops after plain-HTTP 401 without attempting TLS handshake
            import urllib.error
            http_401 = urllib.error.HTTPError('http://127.0.0.1:9999', 401, 'Unauthorized', {}, None)
            errs = []
            with mock.patch.object(qp_mod.urllib.request, 'urlopen', side_effect=http_401) as u_spy:
                with self.assertRaises(Exception):
                    qp_mod._try_connect_rpc(9999, None, timeout=1, errors=errs)
                self.assertEqual(u_spy.call_count, 1)
                self.assertEqual(errs, ['http: HTTP 401'])


class SimplicityAndEfficiencyRegressionTests(unittest.TestCase):
    def test_latest_quota_batch_query_and_derived_history_track_reconstruction(self):
        conn = sqlite3.connect(':memory:')
        conn.row_factory = sqlite3.Row
        init_schema(conn)
        clear_caches()
        try:
            now = (int(time.time()) // 600) * 600
            record_quota(
                conn, 'agy', now - 600,
                {
                    '_plan': 'Google One AI Pro',
                    'gemini_models': {
                        'weekly': {'used': 10.0, 'total': 100.0, 'remaining_pct': 90.0, 'refreshes_in_seconds': 3600},
                    },
                },
            )
            record_quota(
                conn, 'agy', now,
                {
                    'gemini_models': {
                        'weekly': {'used': 20.0, 'total': 100.0, 'remaining_pct': 80.0, 'refreshes_in_seconds': 3000},
                    },
                },
            )
            record_quota(
                conn, 'codex', now,
                {
                    '_plan': 'pro',
                    'openai': {
                        'rate_limit': {'used': 25.0, 'total': 100.0, 'remaining_pct': 75.0, 'refreshes_in_seconds': 1800},
                    },
                },
            )
            conn.execute(
                "INSERT INTO quota_plans (source, cycle_ts, plan) VALUES ('claude', ?, 'max')",
                (now - 300,),
            )
            conn.commit()

            q = latest_quota(conn)
            self.assertAlmostEqual(q['agy']['gemini_models']['weekly']['remaining_pct'], 80.0)
            self.assertEqual(q['agy']['_plan'], 'Google One AI Pro')
            self.assertEqual(q['codex']['_plan'], 'pro')
            self.assertAlmostEqual(q['codex']['openai']['rate_limit']['remaining_pct'], 75.0)
            self.assertEqual(q['claude'], {'_plan': 'max'})

            # Track reconstruction in history(with_models=True) across a partial reset
            record_observation(
                conn, 'codex', now - 1200,
                ParserResult(
                    sessions=1, messages=2, input_tokens=500, output_tokens=100,
                    models=[ModelUsage(model_name='gpt-5', input_tokens=500, output_tokens=100)],
                ),
            )
            record_observation(
                conn, 'codex', now - 600,
                ParserResult(
                    sessions=2, messages=5, input_tokens=1200, output_tokens=300,
                    models=[ModelUsage(model_name='gpt-5', input_tokens=900, output_tokens=200),
                            ModelUsage(model_name='gpt-5-mini', input_tokens=300, output_tokens=100)],
                ),
            )
            record_observation(
                conn, 'codex', now,
                ParserResult(
                    sessions=1, messages=1, input_tokens=200, output_tokens=50,
                    models=[ModelUsage(model_name='gpt-5', input_tokens=200, output_tokens=50)],
                ),
            )

            rows = history(conn, source='codex', with_models=True, start_ts=now - 600)
            self.assertEqual(len(rows), 2)
            # First observation (500) sets baseline=0; growth across cycles 2+3 is 700 + 200 = 900
            self.assertEqual(rows[-1]['input_tokens'], 900)
            self.assertEqual(rows[-1]['delta_input_tokens'], 200)
            by_name = {m['model_name']: m for m in rows[-1]['models']}
            self.assertEqual(by_name['gpt-5']['input_tokens'], 600)
            self.assertEqual(by_name['gpt-5-mini']['input_tokens'], 300)
        finally:
            clear_caches()
            conn.close()

    def test_poller_concurrent_phases_and_codex_shared_thread_stats_cache(self):
        import threading
        import poller as poller_mod

        usage_barrier = threading.Barrier(2, timeout=2.0)
        quota_barrier = threading.Barrier(2, timeout=2.0)

        class _SlowParser:
            def __init__(self, tokens):
                self._tokens = tokens

            def parse(self):
                usage_barrier.wait()
                time.sleep(0.005)
                return ParserResult(
                    sessions=1, messages=1, input_tokens=self._tokens, output_tokens=10,
                    models=[ModelUsage(model_name='m1', input_tokens=self._tokens, output_tokens=10)],
                )

        def _slow_quota(val):
            def _fn():
                quota_barrier.wait()
                time.sleep(0.005)
                return {'openai': {'rate_limit': {'used': val, 'total': 100.0, 'remaining_pct': 100.0 - val}}}
            return _fn

        sources = {
            'codex': mock.Mock(
                parser=lambda state=None, **kw: _SlowParser(100),
                quota_collector=_slow_quota(10.0),
                quota_normalizer=lambda raw: {'_plan': 'pro', **raw},
                stateful=False,
            ),
            'claude': mock.Mock(
                parser=lambda state=None, **kw: _SlowParser(200),
                quota_collector=_slow_quota(20.0),
                quota_normalizer=lambda raw: {'_plan': 'max', **raw},
                stateful=False,
            ),
        }

        with tempfile.TemporaryDirectory() as tmp:
            db_path = os.path.join(tmp, 'poller.db')
            conn = sqlite3.connect(db_path)
            conn.row_factory = sqlite3.Row
            init_schema(conn)
            cfg = Config(db_path=db_path, poll_interval=600, retention_days=30)
            p = poller_mod.Poller(cfg)
            try:
                with mock.patch.object(poller_mod, 'get_all_sources', return_value=sources), \
                     mock.patch.object(poller_mod, 'get_source', side_effect=lambda s: sources.get(s)):
                    p.run_once(conn)

                statuses = conn.execute(
                    "SELECT source, kind, ok, duration_ms FROM collection_status ORDER BY source, kind"
                ).fetchall()
                self.assertEqual(len(statuses), 4)
                for row in statuses:
                    self.assertEqual(row['ok'], 1)
                    self.assertGreater(row['duration_ms'], 0.0)
            finally:
                conn.close()

            # CodexParser.parse() warms _THREAD_STATS_CACHE so _get_token_stats avoids SQLite
            rollout_path = os.path.join(tmp, 'rollout.jsonl')
            with open(rollout_path, 'w') as rf:
                rf.write(json.dumps({
                    'type': 'turn_context',
                    'payload': {'model': 'gpt-5'},
                }) + '\n')
                rf.write(json.dumps({
                    'type': 'event_msg',
                    'payload': {
                        'type': 'token_count',
                        'info': {'total_token_usage': {'input_tokens': 300, 'cached_input_tokens': 50, 'output_tokens': 25}},
                    },
                }) + '\n')

            state_db = os.path.join(tmp, 'state_5.sqlite')
            sconn = sqlite3.connect(state_db)
            sconn.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, model TEXT, tokens_used INTEGER, rollout_path TEXT, updated_at INTEGER)")
            sconn.execute(
                "INSERT INTO threads VALUES ('t1', 'gpt-5', 325, ?, ?)",
                (rollout_path, int(time.time())),
            )
            sconn.commit()
            sconn.close()

            old_cache = codex_parser_mod._THREAD_STATS_CACHE
            try:
                codex_parser_mod._THREAD_STATS_CACHE = (0.0, '', None)
                codex_parser_mod._ROLLOUT_CACHE.pop(rollout_path, None)
                parsed = codex_parser_mod.CodexParser(state_db=state_db).parse()
                self.assertEqual(parsed.input_tokens, 250)
                self.assertEqual(parsed.cache_read, 50)

                with mock.patch.object(codex_quota, 'CODEX_DB', state_db), \
                     mock.patch('parsers.codex.sqlite3.connect', side_effect=AssertionError('unexpected sqlite open')):
                    stats = codex_quota._get_token_stats()
                self.assertEqual(stats, {
                    'total_sessions': 1,
                    'total_tokens': 325,
                    'model_sessions': {'gpt-5': 1},
                })
            finally:
                codex_parser_mod._THREAD_STATS_CACHE = old_cache
                codex_parser_mod._ROLLOUT_CACHE.pop(rollout_path, None)

    def test_agy_plan_detection_refreshes_expired_oauth_token_and_caches(self):
        import quota_parser as qp_mod

        class _FakeResp:
            def __init__(self, payload):
                self._raw = json.dumps(payload).encode('utf-8')

            def read(self):
                return self._raw

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        calls = []

        def fake_urlopen(req, timeout=5):
            calls.append((req.full_url, req.get_header('Authorization')))
            if req.full_url == 'https://oauth2.googleapis.com/token':
                return _FakeResp({'access_token': 'fresh-agy-tok', 'expires_in': 3600})
            self.assertEqual(req.get_header('Authorization'), 'Bearer fresh-agy-tok')
            return _FakeResp({'paidTier': {'name': 'Gemini Code Assist in Google One AI Ultra'}})

        with tempfile.TemporaryDirectory() as tmp:
            tok_path = os.path.join(tmp, 'oauth.json')
            with open(tok_path, 'w') as f:
                json.dump({
                    'client_id': 'cid',
                    'token': {
                        'access_token': 'expired-tok',
                        'refresh_token': 'rtok',
                        'expires_at': 1000,
                    },
                }, f)

            qp_mod._AGY_OAUTH_MEM_CACHE.clear()
            qp_mod._PLAN_CACHE.clear()
            try:
                with mock.patch.dict(os.environ, {'USAGE_AGY_OAUTH_TOKEN_PATH': tok_path}), \
                     mock.patch.object(qp_mod.urllib.request, 'urlopen', fake_urlopen):
                    plan1 = qp_mod._detect_agy_plan(timeout=3)
                    plan2 = qp_mod._detect_agy_plan(timeout=3)
                self.assertEqual(plan1, 'Google One AI Ultra')
                self.assertEqual(plan2, 'Google One AI Ultra')
                self.assertEqual(len(calls), 2)
            finally:
                qp_mod._AGY_OAUTH_MEM_CACHE.clear()
                qp_mod._PLAN_CACHE.clear()

    def test_api_method_allowlist_and_csp_directives(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = os.path.join(tmp, 'method_test.db')
            cfg = Config(db_path=db_path, poll_interval=600)
            client = TestClient(api_mod.create_app(cfg=cfg))
            for method in ('POST', 'PUT', 'DELETE', 'TRACE'):
                resp = client.request(method, '/api/usage/latest')
                self.assertEqual(resp.status_code, 405, method)
                self.assertEqual(resp.json()['error']['code'], 'method_not_allowed')

            ok_resp = client.get('/health')
            self.assertEqual(ok_resp.status_code, 200)
            csp = ok_resp.headers.get('content-security-policy', '')
            self.assertIn("object-src 'none'", csp)
            self.assertIn("frame-ancestors 'none'", csp)
            self.assertIn("base-uri 'self'", csp)

    def test_frontend_row_time_ms_time_range_label_and_table_slug_validation(self):
        import shutil
        node_bin = shutil.which('node')
        if not node_bin:
            self.skipTest('node runtime not available')

        repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
        with tempfile.TemporaryDirectory() as tmp_js_root:
            shutil.copytree(
                os.path.join(repo_root, 'frontend', 'js'),
                os.path.join(tmp_js_root, 'frontend', 'js'),
            )
            with open(os.path.join(tmp_js_root, 'package.json'), 'w') as pkg:
                json.dump({'type': 'module'}, pkg)

            script = r"""
import path from 'node:path';
import assert from 'node:assert/strict';
import { pathToFileURL } from 'node:url';

const root = process.env.REPO_ROOT;
const els = new Map();
function makeEl(id) {
    if (!els.has(id)) {
        els.set(id, { id, textContent: '', innerHTML: '', style: {}, classList: { remove() {}, add() {} }, replaceChildren() {}, addEventListener() {} });
    }
    return els.get(id);
}
Object.defineProperty(globalThis, 'navigator', { value: { onLine: true }, configurable: true, writable: true });
globalThis.window = { innerWidth: 1280 };
globalThis.document = {
    documentElement: { style: { setProperty() {} } },
    head: { appendChild() {} },
    createElement: () => ({ style: {}, classList: { remove() {} }, append() {} }),
    getElementById: (id) => makeEl(id),
    querySelectorAll: () => [],
    querySelector: () => null,
};
globalThis.fetch = async () => ({
    ok: true,
    json: async () => [{ name: 'agy', display_name: 'Antigravity', color: 'oklch(0.70 0.16 300)' }],
});

const { state, hasValidHistory, RANGE_LABELS } = await import(pathToFileURL(path.join(root, 'frontend/js/state.js')).href);
const { rowTimeMs } = await import(pathToFileURL(path.join(root, 'frontend/js/format.js')).href);
const { renderOverview } = await import(pathToFileURL(path.join(root, 'frontend/js/ui/kpis.js')).href);
const { renderModels } = await import(pathToFileURL(path.join(root, 'frontend/js/ui/table.js')).href);

assert.equal(rowTimeMs({ cycle_ts: 1700000000, timestamp: 'not-a-date' }), 1700000000000);
assert.equal(rowTimeMs({ timestamp: '2026-11-13 00:00:00' }), Date.UTC(2026, 10, 13, 0, 0, 0));

state.currentSource = 'combined';
state.cachedHistory = [];
assert.equal(hasValidHistory(), false);
state.cachedHistory = { agy: [] };
assert.equal(hasValidHistory(), true);
state.currentSource = 'agy';
assert.equal(hasValidHistory(), false);
state.cachedHistory = [];
assert.equal(hasValidHistory(), true);

state.timeRange = '1d';
renderOverview({ sessions: 2, messages: 6, input_tokens: 100, output_tokens: 50, cache_read: 25, cache_write: 0 });
assert.equal(makeEl('time-range-label').textContent, RANGE_LABELS['1d']);

renderModels([
    { model_name: 'm-bad', source: 'bad slug"><img onerror=1>', input_tokens: 10, output_tokens: 5 },
    { model_name: 'm-ok', source: 'agy', input_tokens: 20, output_tokens: 10 },
]);
const tbodyHtml = makeEl('models-tbody').innerHTML;
assert.ok(!tbodyHtml.includes('badge-bad'));
assert.ok(!tbodyHtml.includes('<img'));
assert.ok(tbodyHtml.includes('class="badge badge-agy">agy</span>'));
"""
            res = subprocess.run(
                [node_bin, '--input-type=module', '-e', script],
                env={**os.environ, 'REPO_ROOT': tmp_js_root},
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(res.returncode, 0, msg=res.stderr or res.stdout)


if __name__ == '__main__':
    unittest.main()
