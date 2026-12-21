"""Tests for Dalton prices.json, -oauth matching, dalton-prod, agy_enum_names, and state dir."""

from __future__ import annotations

import datetime as dt
import io
import json
import os
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import create_autospec, patch

import model_usage_cost_cli as cli
import usage_sources as s


class TestDaltonProdAndPricing(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_effective_from_date_selects_argon_price_by_record_timestamp(self):
        # Argon reads the shipped supplement (its 2026-12-01 record must stay); Carbon left it, so a tmp fixture.
        prices = cli.load_prices()
        fixture = self._write_supplement_file(
            [
                {"provider": "antigravity-cli-gateway", "model": "gemini-4-carbon", "effective_from": None, "input": 2.0, "cacheWrite": 0.0, "cacheRead": 0.1, "output": 10.0},
                {"provider": "antigravity-cli-gateway", "model": "gemini-4-carbon", "effective_from": "2026-12-01", "input": 4.0, "cacheWrite": 0.0, "cacheRead": 0.2, "output": 20.0},
            ],
            name="effective_from_fixture.json",
        )
        carbon_prices = cli.load_prices(fixture)
        ts_nov30 = dt.datetime(2026, 11, 30, 23, 59, tzinfo=s.UTC).timestamp()
        ts_dec01 = dt.datetime(2026, 12, 1, 0, 0, tzinfo=s.UTC).timestamp()

        v = (1_000_000, 0, 0, 0)
        c_nov, _, _, _ = cli.resolve_record_cost(None, prices, "google", "gemini-4-argon", v, {"unit": "model-invocation"}, ts=ts_nov30)
        c_dec, _, _, _ = cli.resolve_record_cost(None, prices, "google", "gemini-4-argon", v, {"unit": "model-invocation"}, ts=ts_dec01)
        self.assertAlmostEqual(c_nov, 2.0)
        self.assertAlmostEqual(c_dec, 4.0)

        out_v = (0, 0, 0, 1_000_000)
        self.assertAlmostEqual(
            cli.resolve_record_cost(None, carbon_prices, "antigravity-cli-gateway", "gemini-4-carbon", out_v, {"unit": "model-response"}, ts=ts_nov30)[0],
            10.0,
        )
        self.assertAlmostEqual(
            cli.resolve_record_cost(None, carbon_prices, "antigravity-cli-gateway", "gemini-4-carbon", out_v, {"unit": "model-response"}, ts=ts_dec01)[0],
            20.0,
        )

    def test_oauth_and_thinking_suffix_matching(self):
        fixture = self._write_supplement_file(
            [
                {"provider": "google", "model": "gemini-4-argon", "effective_from": None, "input": 2.0, "cacheWrite": 0.0, "cacheRead": 0.1, "output": 10.0},
                {"provider": "claude-cli-gateway", "model": "claude-opus-5-5", "effective_from": None, "input": 4.0, "cacheWrite": 8.0, "cacheRead": 0.2, "output": 20.0},
            ],
            name="oauth_suffix_fixture.json",
        )
        prices = cli.load_prices(fixture)
        ts_nov30 = dt.datetime(2026, 11, 25, 12, 0, tzinfo=s.UTC).timestamp()

        self.assertEqual(
            cli.model_price_candidates("gemini-4-argon-high-oauth"),
            ["gemini-4-argon-high-oauth", "gemini-4-argon-high", "gemini-4-argon"],
        )
        _, _, _, pr = cli.resolve_record_cost(
            None,
            prices,
            "google",
            "gemini-4-argon-high-oauth",
            (1_000_000, 0, 0, 0),
            {"strip_oauth": True},
            ts=ts_nov30,
        )
        self.assertIsNotNone(pr)
        self.assertAlmostEqual(pr["input"], 2.0)

        _, _, _, pr_med = cli.resolve_record_cost(
            None,
            prices,
            "claude-cli-gateway",
            "claude-opus-5-5-medium-oauth",
            (1_000_000, 0, 0, 0),
            {"strip_oauth": True},
            ts=ts_nov30,
        )
        self.assertIsNotNone(pr_med)
        self.assertAlmostEqual(pr_med["input"], 4.0)

        cost, _, _, _ = cli.resolve_record_cost(
            None,
            prices,
            "google",
            "gemini-4-argon-low-oauth",
            (1_000_000, 0, 0, 0),
            {"unit": "model-invocation", "strip_oauth": True},
            ts=ts_nov30,
        )
        self.assertAlmostEqual(cost, 2.0)

    def test_no_public_price_excluded_from_total_cost_with_reference_only(self):
        fixture = self._write_supplement_file(
            [
                {
                    "provider": "muse-cli-gateway",
                    "model": "muse-wonder-full-1.0",
                    "effective_from": None,
                    "input": None,
                    "cacheRead": None,
                    "cacheWrite": 0.0,
                    "output": None,
                    "reference_only": {"model": "muse-wonder-1.0", "input": 4.0, "cacheRead": 0.2, "output": 20.0},
                },
                {"provider": "openai", "model": "gpt-6-luna", "effective_from": None, "input": 0.1, "cacheWrite": 0.125, "cacheRead": 0.01, "output": 0.5},
            ],
            name="no_public_fixture.json",
        )
        prices = cli.load_prices(fixture)
        now = dt.datetime(2026, 11, 20, 12, 0, tzinfo=s.UTC).timestamp()
        e = s.Evidence(now - 86400, now)
        e.put("muse", "r1", now - 100, "muse-cli-gateway", "muse-wonder-full-1.0", "muse-cli(手动)", (500_000, 0, 500_000, 100_000), unit="model-response")
        e.put("openclaw", "r2", now - 100, "openai", "gpt-6-luna", "openclaw", (1_000_000, 0, 0, 0), unit="model-response")

        w = cli.window_result(list(e.records.values()), now, 1, prices)
        by_m = {r["model"]: r for r in w["rows"]}
        muse_row = by_m["muse-wonder-full-1.0"]
        self.assertIsNone(muse_row["cost_usd"])
        self.assertTrue(muse_row["no_public_price"])
        self.assertEqual(muse_row["unpriced_tokens"], 1_100_000)
        self.assertEqual(muse_row["reference_model"], "muse-wonder-1.0")
        self.assertIsNotNone(muse_row["reference_cost_usd"])
        self.assertGreater(muse_row["reference_cost_usd"], 0.0)
        # Reference cost must NEVER enter priced_cost_usd
        luna_cost = by_m["gpt-6-luna"]["cost_usd"]
        self.assertIsNotNone(luna_cost)
        self.assertAlmostEqual(w["totals"]["priced_cost_usd"], luna_cost)
        self.assertEqual(w["totals"]["unpriced_tokens"], 1_100_000)

    def test_grok_min_prompt_tokens_tier_is_loaded(self):
        prices = cli.load_prices()
        now = dt.datetime(2026, 11, 20, 12, 0, tzinfo=s.UTC).timestamp()
        low, _, _, _ = cli.resolve_record_cost(None, prices, "xai", "grok-4.7-build", (100_000, 0, 0, 0), {"unit": "model-response"}, ts=now)
        high, _, _, _ = cli.resolve_record_cost(None, prices, "xai", "grok-4.7-build", (250_000, 0, 0, 0), {"unit": "model-response"}, ts=now)
        self.assertAlmostEqual(low, 0.4)
        self.assertAlmostEqual(high, 1.5)

    def test_dalton_prod_failure_reports_error_not_zero(self):
        now = dt.datetime(2026, 11, 20, 12, 0, tzinfo=s.UTC).timestamp()
        e = s.Evidence(now - 7 * 86400, now)
        err = urllib.error.URLError("connection refused")
        mock_fetch = create_autospec(s.fetch_dalton_prod_by_model, side_effect=err)
        with patch.dict(os.environ, {"DALTON_BACKEND_URL": "http://127.0.0.1:8000", "INTERNAL_SERVICE_TOKEN": "tok-secret"}), \
             patch.object(s, "fetch_dalton_prod_by_model", mock_fetch):
            ok = s.scan_dalton_prod(e, window_days=7.0, window_since=now - 7 * 86400, window_until=now)
        self.assertFalse(ok)
        self.assertIsNotNone(e.dalton_prod)
        self.assertFalse(e.dalton_prod["ok"])
        self.assertIn("connection refused", e.dalton_prod["error"])
        self.assertNotIn("tok-secret", e.dalton_prod["error"])
        self.assertEqual(e.records, {})

    def test_dalton_prod_records_do_not_dedup_against_local_gateway(self):
        now = dt.datetime(2026, 11, 20, 12, 0, tzinfo=s.UTC).timestamp()
        e = s.Evidence(now - 7 * 86400, now)
        # Add a local gateway observation with identical model/token count
        e.put("gateway", "gw1", now - 3600, "claude-cli-gateway", "claude-opus-5-5", "openclaw", (1000, 0, 500, 200), request="r1", start=now - 3605)
        mock_fetch = create_autospec(
            s.fetch_dalton_prod_by_model,
            return_value={
                "models": [
                    {
                        "model": "claude-opus-5-5-oauth",
                        "calls": 3,
                        "fresh_input": 1000,
                        "cache_read": 500,
                        "cache_write": 0,
                        "output": 200,
                        "total_tokens": 1700,
                        "runs": 2,
                    }
                ],
                "totals": {"calls": 3, "runs": 2, "fresh_input": 1000, "cache_read": 500, "cache_write": 0, "output": 200, "total_tokens": 1700},
            },
        )
        with patch.dict(os.environ, {"DALTON_BACKEND_URL": "http://127.0.0.1:8000", "INTERNAL_SERVICE_TOKEN": "tok"}), \
             patch.object(s, "fetch_dalton_prod_by_model", mock_fetch):
            ok = s.scan_dalton_prod(e, window_days=7.0, window_since=now - 7 * 86400, window_until=now)
        self.assertTrue(ok)
        records, held = s.reconcile(e)
        self.assertFalse(held)
        self.assertEqual(len(records), 2)
        self.assertEqual(s.summed(records), (2000, 0, 1000, 400))

    def test_agy_enum_names_file_resolves_and_prices_record(self):
        enum_file = self.tmp / "agy_enum_names.json"
        enum_file.write_text(json.dumps({"1417": "gemini-4-argon"}), encoding="utf-8")
        now = dt.datetime(2026, 11, 20, 12, 0, tzinfo=s.UTC).timestamp()
        e = s.Evidence(now - 86400, now)
        e.put("agy", "resp1", now - 10, "antigravity-cli-gateway", "agy-enum-1417", "agy-cli(含网关)", (1_000_000, 0, 0, 0), conversation="c1", enum=1417, unit="model-response")

        with patch.dict(os.environ, {"DALTON_AGY_ENUM_NAMES_FILE": str(enum_file)}):
            records, held = s.reconcile(e)
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["model"], "gemini-4-argon")
        self.assertNotIn("agy_model_unresolved", e.issues)
        prices = cli.load_prices()
        w = cli.window_result(records, now, 1, prices)
        self.assertAlmostEqual(w["totals"]["priced_cost_usd"], 2.0)

    def test_bundled_enum_1417_and_d_variant_merge_into_one_argon_row(self):
        now = dt.datetime(2026, 11, 20, 12, 0, tzinfo=s.UTC).timestamp()
        e = s.Evidence(now - 86400, now)
        e.put("agy", "r1", now - 30, "antigravity-cli-gateway", "gemini-4-argon", "agy-cli(含网关)", (1_000_000, 0, 0, 0), conversation="c1", enum=1417, unit="model-response")
        e.put("agy", "r2", now - 20, "antigravity-cli-gateway", "agy-enum-1417", "agy-cli(含网关)", (1_000_000, 0, 0, 0), conversation="c2", enum=1417, unit="model-response")
        e.put("agy", "r3", now - 10, "antigravity-cli-gateway", "gemini-4-argon-d", "agy-cli(含网关)", (1_000_000, 0, 0, 0), conversation="c3", enum=1417, unit="model-response")
        e.put("gateway", "gw1", now - 5, "antigravity-cli-gateway", "gemini-4-argon-d", "agy-cli(含网关)", (1_000_000, 0, 0, 0), unit="model-request")

        records, held = s.reconcile(e)
        self.assertEqual([r["model"] for r in records], ["gemini-4-argon"] * 4)
        self.assertNotIn("agy_model_unresolved", e.issues)
        prices = cli.load_prices()
        w = cli.window_result(records, now, 1, prices, by_model=True)
        self.assertEqual(len(w["rows"]), 1)
        self.assertEqual(w["rows"][0]["model"], "gemini-4-argon")
        self.assertEqual(w["rows"][0]["tokens"], 4_000_000)
        self.assertAlmostEqual(w["rows"][0]["cost_usd"], 8.0)
        self.assertEqual(w["totals"]["unpriced_tokens"], 0)

    def test_no_openclaw_json_required_and_state_dir_configurable(self):
        fake_home = self.tmp / "empty-home"
        fake_home.mkdir()
        custom_state = self.tmp / "custom-state"
        with patch.dict(
            os.environ,
            {
                "HOME": str(fake_home),
                "DALTON_USAGE_STATE_DIR": str(custom_state),
                "DALTON_BACKEND_URL": "",
                "INTERNAL_SERVICE_TOKEN": "",
            },
        ):
            self.assertEqual(cli.default_state_dir(), custom_state)
            self.assertEqual(Path(cli.default_ledger_path()), custom_state / "evidence.sqlite")
            out_buf = io.StringIO()
            with patch("sys.argv", ["model_usage_cost_cli.py", "--json", "summary", "--days", "1", "--no-ledger"]), \
                 patch("sys.stdout", out_buf):
                rc = cli.main()
            self.assertEqual(rc, 0)
            payload = json.loads(out_buf.getvalue())
            self.assertTrue(payload["ok"])
            self.assertFalse(payload["dalton_prod"]["ok"])
            self.assertEqual(payload["coverage"]["missing_sources"].get("rollout-openclaw"), "来源目录不存在")
            self.assertEqual(payload["coverage"]["missing_sources"].get("claude-gateway"), "来源目录不存在")

    def test_collect_broker_subcommand_collects_volatile_sources_into_ledger(self):
        fake_home = self.tmp / "broker-home"
        fake_home.mkdir()
        custom_state = self.tmp / "broker-state"
        with patch.dict(
            os.environ,
            {
                "HOME": str(fake_home),
                "DALTON_USAGE_STATE_DIR": str(custom_state),
            },
        ):
            out_buf = io.StringIO()
            with patch("sys.argv", ["model_usage_cost_cli.py", "collect-broker", "--days", "2", "--json"]), \
                 patch("sys.stdout", out_buf):
                rc = cli.main()
            self.assertEqual(rc, 0)
            payload = json.loads(out_buf.getvalue())
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["missing_sources"].get("claude-gateway"), "来源目录不存在")
            self.assertTrue((custom_state / "evidence.sqlite").is_file())

    def test_dalton_prod_daily_buckets_split_across_price_effective_date(self):
        # Weekly cron at Saturday 12:00 HKT = 04:00 UTC crosses 2026-12-01.
        since_ts = dt.datetime(2026, 11, 28, 4, 0, tzinfo=s.UTC).timestamp()
        until_ts = dt.datetime(2026, 12, 5, 4, 0, tzinfo=s.UTC).timestamp()
        e = s.Evidence(since_ts, until_ts)
        mock_fetch = create_autospec(
            s.fetch_dalton_prod_by_model,
            return_value={
                "bucket": "day",
                "timezone": "UTC",
                "models": [
                    {
                        "date": "2026-11-30",
                        "model": "gemini-4-argon-high-oauth",
                        "calls": 10,
                        "fresh_input": 1_000_000,
                        "cache_read": 0,
                        "cache_write": 0,
                        "output": 0,
                        "total_tokens": 1_000_000,
                        "runs": 5,
                    },
                    {
                        "date": "2026-12-01",
                        "model": "gemini-4-argon-high-oauth",
                        "calls": 12,
                        "fresh_input": 1_000_000,
                        "cache_read": 0,
                        "cache_write": 0,
                        "output": 0,
                        "total_tokens": 1_000_000,
                        "runs": 6,
                    },
                ],
                "totals": {"calls": 22, "runs": 10, "fresh_input": 2_000_000, "cache_read": 0, "cache_write": 0, "output": 0, "total_tokens": 2_000_000},
            },
        )
        with patch.dict(os.environ, {"DALTON_BACKEND_URL": "http://127.0.0.1:8000", "INTERNAL_SERVICE_TOKEN": "tok"}), \
             patch.object(s, "fetch_dalton_prod_by_model", mock_fetch):
            ok = s.scan_dalton_prod(e, window_days=7.0, window_since=since_ts, window_until=until_ts)
        self.assertTrue(ok)
        self.assertEqual(mock_fetch.call_args.kwargs["bucket"], "day")
        records, held = s.reconcile(e)
        self.assertFalse(held)
        self.assertEqual(len(records), 2)
        prices = cli.load_prices()
        w = cli.window_result(records, until_ts, 7, prices, by_model=True)
        # 1M on 2026-11-30 ($2) + 1M on 2026-12-01 ($4) = $6
        self.assertAlmostEqual(w["totals"]["priced_cost_usd"], 6.0)
        self.assertEqual(w["totals"]["records"], 2)
        self.assertEqual(w["totals"]["calls"], 22)
        self.assertEqual(len(w["rows"]), 1)
        self.assertAlmostEqual(w["rows"][0]["cost_usd"], 6.0)

    def test_by_model_keeps_local_and_dalton_prod_rows_separate(self):
        now = dt.datetime(2026, 11, 20, 12, 0, tzinfo=s.UTC).timestamp()
        e = s.Evidence(now - 7 * 86400, now)
        e.put("claude", "local1", now - 60, "anthropic", "claude-opus-5-5", "openclaw", (100, 0, 0, 0))
        e.put("dalton-prod", "dp1", now - 30, "anthropic", "claude-opus-5-5", s.DALTON_PROD_CHANNEL, (1000, 0, 0, 0), calls=15, runs=4, dalton_prod=True, strip_oauth=True)
        records, _ = s.reconcile(e)
        prices = cli.load_prices()
        w = cli.window_result(records, now, 7, prices, by_model=True)
        self.assertEqual(len(w["rows"]), 2)
        by_origin = {r["dalton_prod"]: r for r in w["rows"]}
        self.assertEqual(by_origin[False]["tokens"], 100)
        self.assertEqual(by_origin[False]["source"], "openclaw")
        self.assertEqual(by_origin[True]["tokens"], 1000)
        self.assertEqual(by_origin[True]["source"], s.DALTON_PROD_CHANNEL)
        self.assertEqual(w["totals"]["tokens"], 1100)
        self.assertEqual(w["totals"]["calls"], 16)

    def test_reconcile_preserves_effort_for_agy_and_gateway_and_keeps_unknown_empty(self):
        now = dt.datetime(2026, 11, 20, 12, 0, tzinfo=s.UTC).timestamp()
        e = s.Evidence(now - 7 * 86400, now)
        # 1. agy DB record with explicit effort suffix -> preserved before normalization
        e.put("agy", "a1", now - 500, "antigravity-cli-gateway", "gemini-4-neon-high", "agy-cli(含网关)", (100_000, 0, 50_000, 10_000), conversation="c1", enum=1420, unit="model-response")
        # 2. agy DB enum record reconciled with gateway carrying effort suffix -> inherits gateway effort
        e.put("agy", "a2", now - 400, "antigravity-cli-gateway", "agy-enum-1417", "agy-cli(含网关)", (200_000, 0, 0, 20_000), conversation="c2", enum=1417, unit="model-response")
        e.put("gateway", "gw2", now - 400, "antigravity-cli-gateway", "gemini-4-argon-medium", "openclaw", (200_000, 0, 0, 20_000), request="req2", start=now - 402, conversation="c2", unit="gateway-request")
        # 3. agy DB record with no effort suffix -> stays empty (becomes unknown bucket in tracker)
        e.put("agy", "a3", now - 300, "antigravity-cli-gateway", "gemini-4-neon", "agy-cli(含网关)", (50_000, 0, 0, 5_000), conversation="c3", enum=1421, unit="model-response")
        # 4. unreconciled antigravity gateway record with effort suffix -> preserved before normalization
        e.put("gateway", "gw4", now - 200, "antigravity-cli-gateway", "claude-opus-5-5-low", "openclaw", (80_000, 0, 20_000, 10_000), request="req4", start=now - 202, unit="gateway-request")
        # 5. Dalton prod record for same series -> must never merge with local in layer 1
        e.put("dalton-prod", "dp1", now - 100, "google", "gemini-4-neon-high-oauth", s.DALTON_PROD_CHANNEL, (300_000, 0, 0, 30_000), calls=12, runs=4, dalton_prod=True, strip_oauth=True)

        records, held = s.reconcile(e)
        self.assertEqual(held, [])
        by_id = {r["id"]: r for r in records}
        self.assertEqual(by_id["agy:a1"]["model"], "gemini-4-neon")
        self.assertEqual(by_id["agy:a1"]["meta"].get("effort"), "high")
        self.assertEqual(by_id["agy:a2"]["model"], "gemini-4-argon")
        self.assertEqual(by_id["agy:a2"]["source"], "openclaw")
        self.assertEqual(by_id["agy:a2"]["meta"].get("effort"), "medium")
        self.assertEqual(by_id["agy:a3"]["model"], "gemini-4-neon")
        self.assertIsNone(by_id["agy:a3"]["meta"].get("effort"))
        self.assertEqual(by_id["gateway:gw4"]["model"], "claude-opus-5-5")
        self.assertEqual(by_id["gateway:gw4"]["meta"].get("effort"), "low")

        prices = cli.load_prices()
        w = cli.window_result(records, now, 7, prices, by_model=True)
        # 4 rows: local neon stays unsplit (carrying exact effort_breakdown with high & unknown),
        # local argon (medium), local opus (low), and dalton neon-high-oauth.
        self.assertEqual(len(w["rows"]), 4)
        self.assertEqual(
            {(r["dalton_prod"], r["model"]) for r in w["rows"]},
            {
                (False, "gemini-4-neon"),
                (False, "gemini-4-argon"),
                (False, "claude-opus-5-5"),
                (True, "gemini-4-neon-high-oauth"),
            },
        )
        by_key = {(r["dalton_prod"], r["model"]): r for r in w["rows"]}
        self.assertEqual(set(by_key[(False, "gemini-4-neon")]["effort_breakdown"].keys()), {"high", "unknown"})
        self.assertEqual(set(by_key[(False, "gemini-4-argon")]["effort_breakdown"].keys()), {"medium"})
        self.assertEqual(set(by_key[(False, "claude-opus-5-5")]["effort_breakdown"].keys()), {"low"})
        self.assertEqual(w["totals"]["tokens"], 160_000 + 220_000 + 55_000 + 110_000 + 330_000)

    def test_scan_agy_reads_real_sqlite_gen_metadata_and_preserves_effort(self):
        import sqlite3
        from test_usage_accounting import pb

        now = dt.datetime(2026, 11, 20, 12, 0, tzinfo=s.UTC).timestamp()

        def make_agy_db(path, *, gen_entries, step_entries):
            c = sqlite3.connect(path)
            c.execute("CREATE TABLE steps(idx INTEGER, metadata BLOB)")
            if gen_entries is not None:
                c.execute("CREATE TABLE gen_metadata(data BLOB)")
                for name_bytes, m_code in gen_entries:
                    meta = pb([
                        (19, name_bytes),
                        (20, pb([(1, b"model_enum"), (2, f"MODEL_PLACEHOLDER_M{m_code}".encode())])),
                    ])
                    c.execute("INSERT INTO gen_metadata VALUES (?)", (pb([(1, meta)]),))
            for idx, enum_id, fresh, cr, out, ts_val, resp_id in step_entries:
                usage = pb([(1, enum_id), (2, fresh), (3, out), (5, cr), (11, resp_id)])
                metadata = pb([(8, pb([(1, int(ts_val))])), (9, usage)])
                c.execute("INSERT INTO steps VALUES (?, ?)", (idx, metadata))
            c.commit()
            c.close()

        # DB 1: explicit effort suffix in gen_metadata (no gateway logs!)
        db1 = self.tmp / "conv_neon_high.db"
        make_agy_db(
            db1,
            gen_entries=[(b"gemini-4-neon-high", 420)],
            step_entries=[(1, 1420, 100_000, 50_000, 10_000, now - 300, b"resp-neon-high")],
        )
        # DB 2: no effort suffix in gen_metadata -> remains unknown
        db2 = self.tmp / "conv_argon_unsuffixed.db"
        make_agy_db(
            db2,
            gen_entries=[(b"gemini-4-argon", 417)],
            step_entries=[(1, 1417, 200_000, 0, 20_000, now - 250, b"resp-argon-nosuf")],
        )
        # DB 3: no gen_metadata, same enum 1420 -> inherits unambiguous 'high' from DB 1 during reconcile
        db3 = self.tmp / "conv_enum_only.db"
        make_agy_db(
            db3,
            gen_entries=None,
            step_entries=[(1, 1420, 40_000, 10_000, 5_000, now - 200, b"resp-enum-inherit")],
        )
        # DB 4: ambiguous efforts for same enum 1425 -> must NOT guess effort
        db4 = self.tmp / "conv_ambiguous.db"
        make_agy_db(
            db4,
            gen_entries=[(b"gemini-4-carbon-high", 425), (b"gemini-4-carbon-medium", 425)],
            step_entries=[(1, 1425, 30_000, 0, 5_000, now - 150, b"resp-carbon-ambig")],
        )

        roots = {k: [] for k in s.ROOTS}
        roots["agy-db"] = [str(db1), str(db2), str(db3), str(db4)]
        e = s.Evidence(now - 86400, now)
        with patch.object(s, "ROOTS", roots):
            s.scan_agy(e)

        self.assertEqual(e.records["agy:resp-neon-high"]["model"], "gemini-4-neon")
        self.assertEqual(e.records["agy:resp-neon-high"]["meta"].get("effort"), "high")
        self.assertEqual(e.records["agy:resp-argon-nosuf"]["model"], "gemini-4-argon")
        self.assertIsNone(e.records["agy:resp-argon-nosuf"]["meta"].get("effort"))
        self.assertEqual(e.records["agy:resp-carbon-ambig"]["model"], "gemini-4-carbon")
        self.assertIsNone(e.records["agy:resp-carbon-ambig"]["meta"].get("effort"))

        records, held = s.reconcile(e)
        self.assertEqual(held, [])
        by_id = {r["id"]: r for r in records}
        self.assertEqual(by_id["agy:resp-enum-inherit"]["model"], "gemini-4-neon")
        self.assertEqual(by_id["agy:resp-enum-inherit"]["meta"].get("effort"), "high")

        prices = cli.load_prices()
        w = cli.window_result(records, now, 1, prices, by_model=True)
        by_m = {r["model"]: r for r in w["rows"]}
        self.assertEqual(list(by_m["gemini-4-neon"]["effort_breakdown"].keys()), ["high"])
        self.assertEqual(by_m["gemini-4-neon"]["effort_breakdown"]["high"]["total_tokens"], 160_000 + 55_000)
        self.assertEqual(list(by_m["gemini-4-argon"]["effort_breakdown"].keys()), ["unknown"])
        self.assertEqual(list(by_m["gemini-4-carbon"]["effort_breakdown"].keys()), ["unknown"])

    def test_reconcile_does_not_copy_gateway_effort_across_conflicting_series(self):
        import sqlite3
        from test_usage_accounting import pb, iso, write

        now = dt.datetime(2026, 11, 20, 12, 0, tzinfo=s.UTC).timestamp()

        # Real SQLite agy-db with Carbon (no effort suffix)
        db_carbon = self.tmp / "conv_carbon.db"
        c = sqlite3.connect(db_carbon)
        c.execute("CREATE TABLE steps(idx INTEGER, metadata BLOB)")
        c.execute("CREATE TABLE gen_metadata(data BLOB)")
        meta = pb([(19, b"gemini-4-carbon"), (20, pb([(1, b"model_enum"), (2, b"MODEL_PLACEHOLDER_M425")]))])
        c.execute("INSERT INTO gen_metadata VALUES (?)", (pb([(1, meta)]),))
        usage = pb([(1, 1425), (2, 100_000), (3, 10_000), (5, 50_000), (11, b"resp-carbon-1")])
        c.execute("INSERT INTO steps VALUES (1, ?)", (pb([(8, pb([(1, int(now - 100))])), (9, usage)]),))
        c.commit()
        c.close()

        # Real legacy agy-gateway log WITHOUT conversationId carrying Neon high & matching token vector
        gw_log = self.tmp / "antigravity-cli-gateway.stdout.log"
        write(
            gw_log,
            [
                {"event": "start", "request": "req-conflict", "model": "gemini-4-neon-high", "ts": iso(now - 105)},
                {
                    "event": "done",
                    "request": "req-conflict",
                    "model": "gemini-4-neon-high",
                    "ts": iso(now - 100),
                    "usage_raw": {
                        "input_tokens": 100_000,
                        "cache_write_tokens": 0,
                        "cache_read_tokens": 50_000,
                        "output_tokens": 10_000,
                    },
                },
            ],
            prefix="[AGYGW] ",
        )

        # Also a second DB + gateway pair on the SAME series (Carbon + carbon-medium) -> SHOULD copy medium
        db_carbon2 = self.tmp / "conv_carbon_match.db"
        c2 = sqlite3.connect(db_carbon2)
        c2.execute("CREATE TABLE steps(idx INTEGER, metadata BLOB)")
        c2.execute("CREATE TABLE gen_metadata(data BLOB)")
        c2.execute("INSERT INTO gen_metadata VALUES (?)", (pb([(1, meta)]),))
        usage2 = pb([(1, 1425), (2, 70_000), (3, 7_000), (5, 20_000), (11, b"resp-carbon-2")])
        c2.execute("INSERT INTO steps VALUES (1, ?)", (pb([(8, pb([(1, int(now - 50))])), (9, usage2)]),))
        c2.commit()
        c2.close()

        gw_log2 = self.tmp / "antigravity-cli-gateway-2.stdout.log"
        write(
            gw_log2,
            [
                {"event": "start", "request": "req-match", "model": "gemini-4-carbon-medium", "ts": iso(now - 55)},
                {
                    "event": "done",
                    "request": "req-match",
                    "model": "gemini-4-carbon-medium",
                    "ts": iso(now - 50),
                    "usage_raw": {
                        "input_tokens": 70_000,
                        "cache_write_tokens": 0,
                        "cache_read_tokens": 20_000,
                        "output_tokens": 7_000,
                    },
                },
            ],
            prefix="[AGYGW] ",
        )

        roots = {k: [] for k in s.ROOTS}
        roots["agy-db"] = [str(db_carbon), str(db_carbon2)]
        roots["agy-gateway"] = [str(gw_log), str(gw_log2)]
        e = s.Evidence(now - 86400, now)
        with patch.object(s, "ROOTS", roots):
            s.scan_agy(e)
            s.scan_gateway(e, "agy-gateway", cli.DEFAULT_SPLIT)

        records, held = s.reconcile(e)
        self.assertEqual(held, [])
        by_id = {r["id"]: r for r in records}
        # Conflicting series (Neon gateway -> Carbon DB): MUST NOT copy 'high'
        self.assertEqual(by_id["agy:resp-carbon-1"]["model"], "gemini-4-carbon")
        self.assertIsNone(by_id["agy:resp-carbon-1"]["meta"].get("effort"))
        # Matching series (Carbon gateway -> Carbon DB): DOES copy 'medium'
        self.assertEqual(by_id["agy:resp-carbon-2"]["model"], "gemini-4-carbon")
        self.assertEqual(by_id["agy:resp-carbon-2"]["meta"].get("effort"), "medium")

    def test_reconcile_defers_gateway_effort_until_final_enum_resolution_rejects_cross_series(self):
        import sqlite3
        from test_usage_accounting import pb, iso, write

        now = dt.datetime(2026, 11, 20, 12, 0, tzinfo=s.UTC).timestamp()

        # Two agy-db files with NO gen_metadata referencing enum 1417 (maps to gemini-4-argon in agy_enum_names.json)
        db1 = self.tmp / "conv_enum1417_a.db"
        c1 = sqlite3.connect(db1)
        c1.execute("CREATE TABLE steps(idx INTEGER, metadata BLOB)")
        u1 = pb([(1, 1417), (2, 100_000), (3, 10_000), (5, 20_000), (11, b"resp-1417-a")])
        c1.execute("INSERT INTO steps VALUES (1, ?)", (pb([(8, pb([(1, int(now - 200))])), (9, u1)]),))
        c1.commit()
        c1.close()

        db2 = self.tmp / "conv_enum1417_b.db"
        c2 = sqlite3.connect(db2)
        c2.execute("CREATE TABLE steps(idx INTEGER, metadata BLOB)")
        u2 = pb([(1, 1417), (2, 80_000), (3, 8_000), (5, 10_000), (11, b"resp-1417-b")])
        c2.execute("INSERT INTO steps VALUES (1, ?)", (pb([(8, pb([(1, int(now - 100))])), (9, u2)]),))
        c2.commit()
        c2.close()

        # Third agy-db with unknown enum 1999 (stays agy-enum-1999 when conflicting gateways exist)
        db3 = self.tmp / "conv_enum1999_a.db"
        c3 = sqlite3.connect(db3)
        c3.execute("CREATE TABLE steps(idx INTEGER, metadata BLOB)")
        u3 = pb([(1, 1999), (2, 50_000), (3, 5_000), (5, 0), (11, b"resp-1999-a")])
        c3.execute("INSERT INTO steps VALUES (1, ?)", (pb([(8, pb([(1, int(now - 60))])), (9, u3)]),))
        c3.commit()
        c3.close()

        db4 = self.tmp / "conv_enum1999_b.db"
        c4 = sqlite3.connect(db4)
        c4.execute("CREATE TABLE steps(idx INTEGER, metadata BLOB)")
        u4 = pb([(1, 1999), (2, 60_000), (3, 6_000), (5, 0), (11, b"resp-1999-b")])
        c4.execute("INSERT INTO steps VALUES (1, ?)", (pb([(8, pb([(1, int(now - 30))])), (9, u4)]),))
        c4.commit()
        c4.close()

        # Legacy gateway logs WITHOUT conversationId:
        # enum 1417 gets conflicting Neon high & Carbon medium -> agy_enum_names resolves both to gemini-4-argon
        # enum 1999 gets conflicting Neon high & Carbon low -> stays unresolved agy-enum-1999
        gw_log = self.tmp / "antigravity-cli-gateway.stdout.log"
        write(
            gw_log,
            [
                {"event": "start", "request": "r-a", "model": "gemini-4-neon-high", "ts": iso(now - 205)},
                {
                    "event": "done",
                    "request": "r-a",
                    "model": "gemini-4-neon-high",
                    "ts": iso(now - 200),
                    "usage_raw": {"input_tokens": 100_000, "cache_write_tokens": 0, "cache_read_tokens": 20_000, "output_tokens": 10_000},
                },
                {"event": "start", "request": "r-b", "model": "gemini-4-carbon-medium", "ts": iso(now - 105)},
                {
                    "event": "done",
                    "request": "r-b",
                    "model": "gemini-4-carbon-medium",
                    "ts": iso(now - 100),
                    "usage_raw": {"input_tokens": 80_000, "cache_write_tokens": 0, "cache_read_tokens": 10_000, "output_tokens": 8_000},
                },
                {"event": "start", "request": "r-c", "model": "gemini-4-neon-high", "ts": iso(now - 65)},
                {
                    "event": "done",
                    "request": "r-c",
                    "model": "gemini-4-neon-high",
                    "ts": iso(now - 60),
                    "usage_raw": {"input_tokens": 50_000, "cache_write_tokens": 0, "cache_read_tokens": 0, "output_tokens": 5_000},
                },
                {"event": "start", "request": "r-d", "model": "gemini-4-carbon-low", "ts": iso(now - 35)},
                {
                    "event": "done",
                    "request": "r-d",
                    "model": "gemini-4-carbon-low",
                    "ts": iso(now - 30),
                    "usage_raw": {"input_tokens": 60_000, "cache_write_tokens": 0, "cache_read_tokens": 0, "output_tokens": 6_000},
                },
            ],
            prefix="[AGYGW] ",
        )

        roots = {k: [] for k in s.ROOTS}
        roots["agy-db"] = [str(db1), str(db2), str(db3), str(db4)]
        roots["agy-gateway"] = [str(gw_log)]
        e = s.Evidence(now - 86400, now)
        with patch.object(s, "ROOTS", roots):
            s.scan_agy(e)
            s.scan_gateway(e, "agy-gateway", cli.DEFAULT_SPLIT)

        records, held = s.reconcile(e)
        self.assertEqual(held, [])
        by_id = {r["id"]: r for r in records}
        # Argon records MUST NOT retain Neon's high or Carbon's medium
        self.assertEqual(by_id["agy:resp-1417-a"]["model"], "gemini-4-argon")
        self.assertIsNone(by_id["agy:resp-1417-a"]["meta"].get("effort"))
        self.assertEqual(by_id["agy:resp-1417-b"]["model"], "gemini-4-argon")
        self.assertIsNone(by_id["agy:resp-1417-b"]["meta"].get("effort"))
        # Unresolved agy-enum-1999 MUST NOT retain Neon's high or Carbon's low
        self.assertEqual(by_id["agy:resp-1999-a"]["model"], "agy-enum-1999")
        self.assertIsNone(by_id["agy:resp-1999-a"]["meta"].get("effort"))
        self.assertEqual(by_id["agy:resp-1999-b"]["model"], "agy-enum-1999")
        self.assertIsNone(by_id["agy:resp-1999-b"]["meta"].get("effort"))

    def test_window_result_preserves_unrounded_row_and_effort_breakdown_usd(self):
        import sqlite3
        from test_usage_accounting import pb

        now = dt.datetime(2026, 11, 20, 12, 0, tzinfo=s.UTC).timestamp()

        def make_db(name, model_b, m_code, fresh, cr, ts_val, resp_b):
            p = self.tmp / name
            c = sqlite3.connect(p)
            c.execute("CREATE TABLE steps(idx INTEGER, metadata BLOB)")
            c.execute("CREATE TABLE gen_metadata(data BLOB)")
            meta = pb([(19, model_b), (20, pb([(1, b"model_enum"), (2, f"MODEL_PLACEHOLDER_M{m_code}".encode())]))])
            c.execute("INSERT INTO gen_metadata VALUES (?)", (pb([(1, meta)]),))
            usage = pb([(1, 1000 + m_code), (2, fresh), (3, 0), (5, cr), (11, resp_b)])
            c.execute("INSERT INTO steps VALUES (1, ?)", (pb([(8, pb([(1, int(ts_val))])), (9, usage)]),))
            c.commit()
            c.close()
            return str(p)

        # high has 5,000 fresh + 2 cache_read ($0.0150003), medium has 1 cache_read ($0.00000015).
        # CLI JSON preserves exact unrounded floats; rounding happens only at final rendering.
        roots = {k: [] for k in s.ROOTS}
        roots["agy-db"] = [
            make_db("r3_hi.db", b"gemini-4-neon-high", 420, 5_000, 2, now - 200, b"r3-hi"),
            make_db("r3_med.db", b"gemini-4-neon-medium", 421, 0, 1, now - 100, b"r3-med"),
        ]
        e = s.Evidence(now - 86400, now)
        with patch.object(s, "ROOTS", roots):
            s.scan_agy(e)
        records, held = s.reconcile(e)
        self.assertEqual(held, [])
        neon_fixture = self._write_supplement_file(
            [{"provider": "antigravity-cli-gateway", "model": "gemini-4-neon", "effective_from": None, "input": 3.0, "cacheWrite": 0.0, "cacheRead": 0.15, "output": 15.0}],
            name="neon_fixture.json",
        )
        w = cli.window_result(records, now, 1, cli.load_prices(neon_fixture), by_model=True)
        self.assertEqual(len(w["rows"]), 1)
        row = w["rows"][0]
        self.assertAlmostEqual(row["cost_usd"], 0.01500045, delta=1e-12)
        bd = row["effort_breakdown"]
        self.assertAlmostEqual(bd["high"]["cost_usd"], 0.0150003, delta=1e-12)
        self.assertAlmostEqual(bd["medium"]["cost_usd"], 0.00000015, delta=1e-12)
        self.assertAlmostEqual(
            sum(b["cost_usd"] for b in bd.values()),
            row["cost_usd"],
            delta=1e-12,
        )

    def test_summary_json_includes_antigravity_series_from_dalton_prod_or_fallback(self):
        fake_home = self.tmp / "series-home"
        fake_home.mkdir()
        custom_state = self.tmp / "series-state"
        with patch.dict(
            os.environ,
            {
                "HOME": str(fake_home),
                "DALTON_USAGE_STATE_DIR": str(custom_state),
                "DALTON_BACKEND_URL": "",
                "INTERNAL_SERVICE_TOKEN": "",
            },
        ):
            out_buf = io.StringIO()
            with patch("sys.argv", ["model_usage_cost_cli.py", "--json", "summary", "--days", "1", "--no-ledger"]), \
                 patch("sys.stdout", out_buf):
                rc = cli.main()
            self.assertEqual(rc, 0)
            payload = json.loads(out_buf.getvalue())
            self.assertIsInstance(payload.get("antigravity_series"), list)
            series_ids = {item["series_id"] for item in payload["antigravity_series"]}
            self.assertIn("antigravity-oauth:gemini-4-neon", series_ids)
            self.assertIn("antigravity-oauth:claude-opus-5-5", series_ids)

        # Also verify scan_dalton_prod captures live antigravity_series from backend payload
        now = dt.datetime(2026, 11, 20, 12, 0, tzinfo=s.UTC).timestamp()
        e = s.Evidence(now - 86400, now)
        custom_series = [{"series_id": "antigravity-oauth:gemini-4-nova", "series_prefix": "gemini-4-nova", "display_name": "Gemini 4 Nova", "qualified_display_name": "Gemini 4 Nova (Antigravity)", "variants": {"high": "gemini-4-nova-high-oauth"}}]
        mock_fetch = create_autospec(
            s.fetch_dalton_prod_by_model,
            return_value={
                "models": [],
                "antigravity_series": custom_series,
                "totals": {"calls": 0, "runs": 0, "fresh_input": 0, "cache_read": 0, "cache_write": 0, "output": 0, "total_tokens": 0},
            },
        )
        with patch.dict(os.environ, {"DALTON_BACKEND_URL": "http://127.0.0.1:8000", "INTERNAL_SERVICE_TOKEN": "tok"}), \
             patch.object(s, "fetch_dalton_prod_by_model", mock_fetch):
            self.assertTrue(s.scan_dalton_prod(e, window_days=1.0, window_since=now - 86400, window_until=now))
        self.assertEqual(e.antigravity_series, custom_series)

    def test_layered_override_precedence_is_reported_and_reference_cost(self):
        import price_catalog_schema as schema

        prices = cli.load_prices()
        now = dt.datetime(2026, 11, 20, 12, 0, tzinfo=s.UTC).timestamp()

        # Build workspace override with:
        # 1) New model NOT in bundled catalog -> must NOT count as provider_reported_cost_records
        # 2) Existing bundled model marked explicit input: null with custom reference_only -> overrides bundled priced entry & reference_cost_of
        # 3) Existing bundled model with future effective_from -> falls through to bundled catalog before that date
        ws = self.tmp / "ws-override"
        override_path = schema.resolve_prices_override_path(ws)
        override_path.parent.mkdir(parents=True, exist_ok=True)
        override_doc = {
            "schema_version": 1,
            "prices": [
                {
                    "provider": "openai",
                    "model": "override-only-model",
                    "effective_from": None,
                    "input": 3.0,
                    "cacheWrite": 0.0,
                    "cacheRead": 0.3,
                    "output": 12.0,
                },
                {
                    "provider": "muse-cli-gateway",
                    "model": "muse-wonder-full-1.0",
                    "effective_from": None,
                    "input": None,
                    "note": "override no-public",
                    "reference_only": {
                        "model": "override-ref-model",
                        "input": 5.0,
                        "cacheWrite": 0.0,
                        "cacheRead": 0.5,
                        "output": 20.0,
                    },
                },
                {
                    "provider": "google",
                    "model": "gemini-4-argon",
                    "effective_from": "2026-12-15",
                    "input": 9.0,
                    "cacheWrite": 0.0,
                    "cacheRead": 0.9,
                    "output": 30.0,
                },
            ],
        }
        override_path.write_text(json.dumps(override_doc), encoding="utf-8")

        override_prices, ov_meta = cli.load_price_override(ws)
        self.assertIsNotNone(override_prices)
        self.assertTrue(ov_meta["override_applied"])
        self.assertIsNone(ov_meta["override_warning"])

        e = s.Evidence(now - 86400, now)
        e.put("openclaw", "ov1", now - 300, "openai", "override-only-model", "openclaw", (1_000_000, 0, 0, 500_000), unit="model-response")
        e.put("muse", "ov2", now - 200, "muse-cli-gateway", "muse-wonder-full-1.0", "muse-cli(手动)", (1_000_000, 0, 0, 0), unit="model-response")
        e.put("dalton-prod", "ov3", now - 100, "google", "gemini-4-argon", s.DALTON_PROD_CHANNEL, (1_000_000, 0, 0, 0), calls=1, runs=1, dalton_prod=True, strip_oauth=True)

        w = cli.window_result(list(e.records.values()), now, 1, prices, by_model=True, override_prices=override_prices)
        by_m = {r["model"]: r for r in w["rows"]}

        # (1) Override-only model: priced by override ($3 + $6 = $9), NOT provider_reported
        self.assertAlmostEqual(by_m["override-only-model"]["cost_usd"], 9.0)
        self.assertEqual(by_m["override-only-model"]["provider_reported_cost_records"], 0)
        self.assertEqual(by_m["override-only-model"]["price_sources"], ["override"])
        self.assertEqual(w["totals"]["provider_reported_cost_records"], 0)
        self.assertIn("override-only-model", w["totals"]["override_models"])

        # (2) Override input: null with reference_only beats bundled reference_only and records override hit layer
        self.assertIsNone(by_m["muse-wonder-full-1.0"]["cost_usd"])
        self.assertTrue(by_m["muse-wonder-full-1.0"]["no_public_price"])
        self.assertEqual(by_m["muse-wonder-full-1.0"]["price_sources"], ["override"])
        self.assertIn("muse-wonder-full-1.0", w["totals"]["override_models"])
        self.assertEqual(by_m["muse-wonder-full-1.0"]["reference_model"], "override-ref-model")
        self.assertAlmostEqual(by_m["muse-wonder-full-1.0"]["reference_cost_usd"], 5.0)
        ref_usd, ref_model, ref_note = cli.reference_cost_of(
            prices,
            "muse-cli-gateway",
            "muse-wonder-full-1.0",
            (1_000_000, 0, 0, 0),
            ts=now,
            override_prices=override_prices,
        )
        self.assertAlmostEqual(ref_usd, 5.0)
        self.assertEqual(ref_model, "override-ref-model")
        self.assertEqual(ref_note, "override no-public")

        # (3) Future effective_from in override falls through to bundled catalog ($2 on 2026-11-20)
        self.assertAlmostEqual(by_m["gemini-4-argon"]["cost_usd"], 2.0)
        self.assertEqual(by_m["gemini-4-argon"]["price_sources"], ["catalog"])
        # On 2026-12-20 the override entry takes effect ($9)
        ts_dec20 = dt.datetime(2026, 12, 20, 12, 0, tzinfo=s.UTC).timestamp()
        cost_dec20, _, src_dec20, _ = cli.resolve_record_cost(
            override_prices,
            prices,
            "google",
            "gemini-4-argon",
            (1_000_000, 0, 0, 0),
            {"strip_oauth": True},
            ts=ts_dec20,
        )
        self.assertAlmostEqual(cost_dec20, 9.0)
        self.assertEqual(src_dec20, "override")

    def test_corrupt_or_symlink_override_falls_back_with_warning(self):
        import price_catalog_schema as schema

        # Corrupt JSON
        ws_bad = self.tmp / "ws-bad"
        bad_file = schema.resolve_prices_override_path(ws_bad)
        bad_file.parent.mkdir(parents=True, exist_ok=True)
        bad_file.write_text("{corrupt", encoding="utf-8")
        ov, meta = cli.load_price_override(ws_bad)
        self.assertIsNone(ov)
        self.assertFalse(meta["override_applied"])
        self.assertIsNotNone(meta["override_warning"])
        self.assertIn(schema.PRICES_OVERRIDE_REL_PATH, meta["override_warning"])

        # Missing input key in override
        ws_missing = self.tmp / "ws-missing-input"
        m_file = schema.resolve_prices_override_path(ws_missing)
        m_file.parent.mkdir(parents=True, exist_ok=True)
        m_file.write_text(json.dumps({"prices": [{"provider": "openai", "model": "x", "output": 1.0}]}), encoding="utf-8")
        ov2, meta2 = cli.load_price_override(ws_missing)
        self.assertIsNone(ov2)
        self.assertIn("input", meta2["override_warning"])

        # Symlink override rejected safely
        ws_sym = self.tmp / "ws-sym"
        sym_file = schema.resolve_prices_override_path(ws_sym)
        sym_file.parent.mkdir(parents=True, exist_ok=True)
        target = self.tmp / "outside.json"
        target.write_text(json.dumps({"prices": [{"provider": "openai", "model": "x", "input": 1.0, "output": 2.0}]}), encoding="utf-8")
        sym_file.symlink_to(target)
        ov3, meta3 = cli.load_price_override(ws_sym)
        self.assertIsNone(ov3)
        self.assertIn("symlink", meta3["override_warning"])

    def test_oversized_int_rate_override_is_corrupt_and_falls_back(self):
        import price_catalog_schema as schema

        ws_huge = self.tmp / "ws-huge-int"
        huge_file = schema.resolve_prices_override_path(ws_huge)
        huge_file.parent.mkdir(parents=True, exist_ok=True)
        huge_file.write_text(
            json.dumps(
                {
                    "prices": [
                        {
                            "provider": "openai",
                            "model": "huge-int-rate",
                            "input": 10**400,
                            "output": 1.0,
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )
        ov, meta = cli.load_price_override(ws_huge)
        self.assertIsNone(ov)
        self.assertFalse(meta["override_applied"])
        self.assertIsNotNone(meta["override_warning"])
        self.assertIn(schema.PRICES_OVERRIDE_REL_PATH, meta["override_warning"])

    def test_null_input_with_negative_tier_threshold_is_corrupt_and_falls_back(self):
        import price_catalog_schema as schema

        ws_neg_tier = self.tmp / "ws-null-neg-tier"
        neg_file = schema.resolve_prices_override_path(ws_neg_tier)
        neg_file.parent.mkdir(parents=True, exist_ok=True)
        neg_file.write_text(
            json.dumps(
                {
                    "prices": [
                        {
                            "provider": "openai",
                            "model": "null-input-neg-tier",
                            "input": None,
                            "tiers": [{"from": -100, "input": 1.0}],
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )
        ov, meta = cli.load_price_override(ws_neg_tier)
        self.assertIsNone(ov)
        self.assertFalse(meta["override_applied"])
        self.assertIsNotNone(meta["override_warning"])
        self.assertIn(schema.PRICES_OVERRIDE_REL_PATH, meta["override_warning"])

    def test_four_layer_precedence_app_cost_unpriced_and_not_provider_reported(self):
        import price_catalog_schema as schema

        fixture = self._write_supplement_file(
            [
                {"provider": "deepseek", "model": "deepseek-flash", "effective_from": None, "input": 0.15, "cacheWrite": 0.0, "cacheRead": 0.003, "output": 0.6},
                {"provider": "zai", "model": "glm-5.3", "effective_from": None, "input": 1.4, "cacheWrite": 0.0, "cacheRead": 0.26, "output": 4.4},
                {"provider": "zai", "model": "glm-5.3-flash", "effective_from": None, "input": 0.15, "cacheWrite": 0.0, "cacheRead": 0.03, "output": 0.5},
            ],
            name="four_layer_fixture.json",
        )
        prices = cli.load_prices(fixture)

        now = dt.datetime(2026, 12, 10, 12, 0, tzinfo=s.UTC).timestamp()
        ws = self.tmp / "ws-four-layer"
        override_path = schema.resolve_prices_override_path(ws)
        override_path.parent.mkdir(parents=True, exist_ok=True)
        override_path.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "prices": [
                        {
                            "provider": "deepseek",
                            "model": "deepseek-layer-1-override",
                            "effective_from": None,
                            "input": 2.0,
                            "cacheWrite": 0.0,
                            "cacheRead": 0.2,
                            "output": 8.0,
                        },
                        {
                            "provider": "dalton-prod",
                            "model": "override-explicit-null",
                            "effective_from": None,
                            "input": None,
                        },
                    ],
                }
            ),
            encoding="utf-8",
        )
        override_prices, _ = cli.load_price_override(ws)

        mock_fetch = create_autospec(
            s.fetch_dalton_prod_by_model,
            return_value={
                "bucket": "day",
                "timezone": "UTC",
                "models": [
                    # Production Layer 1: override wins over app_cost_usd and catalog
                    {
                        "date": "2026-12-09",
                        "model": "deepseek-layer-1-override",
                        "calls": 2,
                        "fresh_input": 1_000_000,
                        "cache_read": 0,
                        "cache_write": 0,
                        "output": 0,
                        "total_tokens": 1_000_000,
                        "runs": 1,
                        "app_cost_usd": 99.0,
                    },
                    # Production Layer 1 explicit input: null stops lookup (never falls through to app_cost_usd)
                    {
                        "date": "2026-12-09",
                        "model": "override-explicit-null",
                        "calls": 1,
                        "fresh_input": 500_000,
                        "cache_read": 0,
                        "cache_write": 0,
                        "output": 0,
                        "total_tokens": 500_000,
                        "runs": 1,
                        "app_cost_usd": 12.34,
                    },
                    # Production Layer 2: app_cost_usd wins over bundled prices.json (deepseek-flash IS in prices.json!)
                    # across 3 days with fractional unrounded amounts + partial app_unpriced_tokens
                    {
                        "date": "2026-12-07",
                        "model": "deepseek-flash",
                        "calls": 4,
                        "fresh_input": 100_000,
                        "cache_read": 50_000,
                        "cache_write": 0,
                        "output": 10_000,
                        "total_tokens": 160_000,
                        "runs": 2,
                        "app_cost_usd": 0.0010004,
                        "app_unpriced_tokens": 12_000,
                    },
                    {
                        "date": "2026-12-08",
                        "model": "deepseek-flash",
                        "calls": 4,
                        "fresh_input": 100_000,
                        "cache_read": 50_000,
                        "cache_write": 0,
                        "output": 10_000,
                        "total_tokens": 160_000,
                        "runs": 2,
                        "app_cost_usd": 0.0010004,
                    },
                    {
                        "date": "2026-12-09",
                        "model": "deepseek-flash",
                        "calls": 4,
                        "fresh_input": 100_000,
                        "cache_read": 50_000,
                        "cache_write": 0,
                        "output": 10_000,
                        "total_tokens": 160_000,
                        "runs": 2,
                        "app_cost_usd": 0.00100023,
                        "app_unpriced_tokens": 8_000,
                    },
                    # Production Layer 2 valid $0.0 priced card -> stays priced at $0.0 (not unpriced!)
                    {
                        "date": "2026-12-09",
                        "model": "prod-free-zero",
                        "calls": 1,
                        "fresh_input": 100_000,
                        "cache_read": 0,
                        "cache_write": 0,
                        "output": 20_000,
                        "total_tokens": 120_000,
                        "runs": 1,
                        "app_cost_usd": 0.0,
                    },
                    # Production Layer 3: no app_cost_usd -> falls back to bundled prices.json (glm-5.3 @ $1.40/M in)
                    {
                        "date": "2026-12-09",
                        "model": "glm-5.3",
                        "calls": 2,
                        "fresh_input": 1_000_000,
                        "cache_read": 0,
                        "cache_write": 0,
                        "output": 0,
                        "total_tokens": 1_000_000,
                        "runs": 1,
                        "app_unpriced_tokens": 1_000_000,
                    },
                    # Production Layer 4: no override, no app_cost_usd, not in catalog -> unpriced
                    {
                        "date": "2026-12-09",
                        "model": "unknown-prod-model",
                        "calls": 1,
                        "fresh_input": 200_000,
                        "cache_read": 0,
                        "cache_write": 0,
                        "output": 50_000,
                        "total_tokens": 250_000,
                        "runs": 1,
                        "app_unpriced_tokens": 250_000,
                    },
                ],
                "totals": {
                    "calls": 19,
                    "runs": 10,
                    "fresh_input": 3_100_000,
                    "cache_read": 150_000,
                    "cache_write": 0,
                    "output": 100_000,
                    "total_tokens": 3_350_000,
                },
            },
        )

        e = s.Evidence(now - 7 * 86400, now)
        # Local (non-dalton-prod) record for deepseek-flash with app_cost_usd in meta:
        # Layer 2 app_cost MUST NOT apply to local; local uses bundled prices.json ($0.15/M -> $0.015).
        e.put(
            "openclaw",
            "local-uses-catalog",
            now - 3600,
            "deepseek",
            "deepseek-flash",
            "openclaw",
            (100_000, 0, 0, 0),
            unit="model-response",
            app_cost_usd=5.55,
        )
        with patch.dict(os.environ, {"DALTON_BACKEND_URL": "http://127.0.0.1:8000", "INTERNAL_SERVICE_TOKEN": "tok"}), \
             patch.object(s, "fetch_dalton_prod_by_model", mock_fetch):
            self.assertTrue(s.scan_dalton_prod(e, window_days=7.0, window_since=now - 7 * 86400, window_until=now))

        records, held = s.reconcile(e)
        self.assertFalse(held)
        w = cli.window_result(records, now, 7, prices, by_model=True, override_prices=override_prices)
        by_key = {(r["dalton_prod"], r["model"]): r for r in w["rows"]}

        # Production Layer 1: override wins ($2.0, not $99.0)
        l1 = by_key[(True, "deepseek-layer-1-override")]
        self.assertAlmostEqual(l1["cost_usd"], 2.0, delta=1e-9)
        self.assertEqual(l1["price_sources"], ["override"])

        # Production Layer 1 explicit input: null stops lookup (never falls through to app_cost)
        l1_null = by_key[(True, "override-explicit-null")]
        self.assertIsNone(l1_null["cost_usd"])
        self.assertTrue(l1_null["no_public_price"])
        self.assertEqual(l1_null["unpriced_tokens"], 500_000)
        self.assertEqual(l1_null["price_sources"], ["override"])

        # Production Layer 2: app_cost beats bundled prices.json and keeps raw unrounded sum
        l2_app = by_key[(True, "deepseek-flash")]
        expected_ds_cost = 0.0010004 + 0.0010004 + 0.00100023
        self.assertAlmostEqual(l2_app["cost_usd"], expected_ds_cost, delta=1e-12)
        self.assertEqual(l2_app["unpriced_tokens"], 20_000)
        self.assertEqual(l2_app["price_sources"], ["app_cost"])
        self.assertEqual(l2_app["cost_basis"], "app-recorded-cost")
        self.assertEqual(l2_app["provider_reported_cost_records"], 0)
        self.assertIn("deepseek-flash", w["totals"]["app_cost_models"])

        # Production Layer 2: valid $0.0 priced card stays priced ($0.0, 0 unpriced)
        l2_free = by_key[(True, "prod-free-zero")]
        self.assertEqual(l2_free["cost_usd"], 0.0)
        self.assertEqual(l2_free["unpriced_tokens"], 0)
        self.assertEqual(l2_free["price_sources"], ["app_cost"])
        self.assertIn("prod-free-zero", w["totals"]["app_cost_models"])

        # Production Layer 3: bundled catalog fallback when app_cost_usd is absent ($1.40 for 1M input)
        l3_cat = by_key[(True, "glm-5.3")]
        self.assertAlmostEqual(l3_cat["cost_usd"], 1.4, delta=1e-9)
        self.assertEqual(l3_cat["unpriced_tokens"], 0)
        self.assertEqual(l3_cat["price_sources"], ["catalog"])

        # Production Layer 4: unpriced when neither override, app_cost, nor catalog matches
        l4 = by_key[(True, "unknown-prod-model")]
        self.assertIsNone(l4["cost_usd"])
        self.assertEqual(l4["unpriced_tokens"], 250_000)
        self.assertEqual(l4["price_sources"], ["unpriced"])

        # Local record ignores app_cost_usd ($5.55) and uses bundled catalog ($0.015)
        loc = by_key[(False, "deepseek-flash")]
        self.assertAlmostEqual(loc["cost_usd"], 0.015, delta=1e-9)
        self.assertEqual(loc["unpriced_tokens"], 0)
        self.assertEqual(loc["price_sources"], ["catalog"])

        # Totals check (raw unrounded)
        self.assertEqual(w["totals"]["provider_reported_cost_records"], 0)
        self.assertEqual(w["totals"]["unpriced_tokens"], 500_000 + 20_000 + 250_000)
        self.assertAlmostEqual(
            w["totals"]["priced_cost_usd"],
            2.0 + expected_ds_cost + 0.0 + 1.4 + 0.015,
            delta=1e-12,
        )

    def test_cache_write_billed_at_cache_write_rate_and_fallback_when_omitted(self):
        import price_catalog_schema as schema

        fixture = self._write_supplement_file(
            [
                {"provider": "claude-cli-gateway", "model": "claude-opus-5-5", "effective_from": None, "input": 4.0, "cacheWrite": 8.0, "cacheRead": 0.2, "output": 20.0},
            ],
            name="cache_write_fixture.json",
        )
        prices = cli.load_prices(fixture)
        now = dt.datetime(2026, 12, 10, 12, 0, tzinfo=s.UTC).timestamp()

        # claude-opus-5-5 in bundled catalog: input=4.0, cacheWrite=8.0, cacheRead=0.2, output=20.0
        # 500k fresh ($2.0) + 300k cache_write ($2.4, NOT $1.2 at input rate!) + 200k cache_read ($0.04) + 100k output ($2.0) = $6.44
        mock_fetch = create_autospec(
            s.fetch_dalton_prod_by_model,
            return_value={
                "bucket": "day",
                "timezone": "UTC",
                "models": [
                    {
                        "date": "2026-12-09",
                        "model": "claude-opus-5-5-oauth",
                        "calls": 2,
                        "fresh_input": 500_000,
                        "cache_write": 300_000,
                        "cache_read": 200_000,
                        "output": 100_000,
                        "total_tokens": 1_100_000,
                        "runs": 1,
                    }
                ],
                "totals": {
                    "calls": 2,
                    "runs": 1,
                    "fresh_input": 500_000,
                    "cache_write": 300_000,
                    "cache_read": 200_000,
                    "output": 100_000,
                    "total_tokens": 1_100_000,
                },
            },
        )
        e = s.Evidence(now - 7 * 86400, now)
        with patch.dict(os.environ, {"DALTON_BACKEND_URL": "http://127.0.0.1:8000", "INTERNAL_SERVICE_TOKEN": "tok"}), \
             patch.object(s, "fetch_dalton_prod_by_model", mock_fetch):
            self.assertTrue(s.scan_dalton_prod(e, window_days=7.0, window_since=now - 7 * 86400, window_until=now))

        records, held = s.reconcile(e)
        self.assertFalse(held)
        w = cli.window_result(records, now, 7, prices, by_model=True)
        row = w["rows"][0]
        self.assertEqual(row["fresh"], 500_000)
        self.assertEqual(row["cache_write"], 300_000)
        self.assertEqual(row["cache_read"], 200_000)
        self.assertEqual(row["output"], 100_000)
        self.assertAlmostEqual(row["cost_usd"], 6.44, delta=1e-9)

        # Entry without cacheWrite parsed via price_catalog_schema.parse_price_entry falls back to 0.0
        prov, mod, parsed_entry = schema.parse_price_entry(
            {"provider": "custom", "model": "no-cw-model", "input": 4.0, "cacheRead": 0.4, "output": 10.0}
        )
        no_cw_catalog = {(prov, mod): [parsed_entry]}
        usd_no_cw, unpriced_no_cw, src_no_cw, _ = cli.resolve_record_cost(
            None,
            no_cw_catalog,
            "custom",
            "no-cw-model",
            (500_000, 300_000, 200_000, 100_000),
            ts=now,
        )
        self.assertEqual(src_no_cw, "catalog")
        self.assertEqual(unpriced_no_cw, 0)
        # 500k*4 + 300k*0 + 200k*0.4 + 100k*10 = 2.0 + 0 + 0.08 + 1.0 = 3.08
        self.assertAlmostEqual(usd_no_cw, 3.08, delta=1e-9)

    def _write_supplement_file(self, prices_list, name="supplement_prices.json"):
        p = self.tmp / name
        p.write_text(
            json.dumps({"schema_version": 1, "currency": "USD", "unit": "per_1m_tokens", "prices": prices_list}),
            encoding="utf-8",
        )
        return p

    def test_backend_card_conversion_rules_cover_all_categories(self):
        now = dt.datetime(2026, 12, 20, 12, 0, tzinfo=s.UTC).timestamp()
        payload = {
            "schema_version": 1,
            "catalog_revision": 7,
            "generated_at": "2026-12-20T08:00:00Z",
            "currency": "USD",
            "unit": "per_1m_tokens",
            "models": [
                # 1. Whole-request input-threshold tiered card (with dual cache write on tiers)
                {
                    "model_key": "tiered-model",
                    "provider": "openai",
                    "model_id": "tiered-model",
                    "aliases": ["tiered-alias"],
                    "billing": "cash",
                    "input_pricing_mode": "input_dependent",
                    "output_pricing_mode": "input_dependent",
                    "input_tiers": [
                        {"max_tokens": 100000, "rate": 1.0, "cached_input": 0.1, "cache_5m": 1.25, "cache_1h": 2.0},
                        {"max_tokens": None, "rate": 3.0, "cached_input": 0.3, "cache_5m": 3.75, "cache_1h": 6.0},
                    ],
                    "output_tiers": [
                        {"max_tokens": 100000, "rate": 4.0},
                        {"max_tokens": None, "rate": 12.0},
                    ],
                },
                # 2. Dual cache write flat card (must pick 1h tier)
                {
                    "model_key": "claude-dual-cw-model",
                    "provider": "anthropic",
                    "model_id": "claude-dual-cw-model",
                    "aliases": [],
                    "billing": "cash",
                    "input": 4.0,
                    "cached_input": 0.2,
                    "cache_5m": 5.0,
                    "cache_1h": 8.0,
                    "output": 20.0,
                },
                # 3. Peak / off-peak card (must use peak rates and carry peak_estimate flag)
                {
                    "model_key": "peak-model",
                    "provider": "deepseek",
                    "model_id": "peak-model",
                    "aliases": [],
                    "billing": "cash",
                    "input": 0.3,
                    "cached_input": 0.006,
                    "output": 1.2,
                    "peak_utc": [[1, 4]],
                    "off_peak": {"input": 0.15, "cached_input": 0.003, "output": 0.6},
                },
                # 4. Unsupported cards (progressive, output-independent, 2d_matrix, unknown mode)
                {
                    "model_key": "prog-model",
                    "provider": "dashscope",
                    "model_id": "prog-model",
                    "aliases": [],
                    "billing": "cash",
                    "input_tiers": [
                        {"max_tokens": 100000, "rate": 1.0},
                        {"max_tokens": 500000, "rate": 2.0},
                    ],
                    "output_tiers": [
                        {"max_tokens": 100000, "rate": 4.0},
                        {"max_tokens": 500000, "rate": 8.0},
                    ],
                    "output_pricing_mode": "input_dependent",
                },
                {
                    "model_key": "out-indep-model",
                    "provider": "openai",
                    "model_id": "out-indep-model",
                    "aliases": [],
                    "billing": "cash",
                    "input": 1.0,
                    "output_tiers": [{"max_tokens": 10000, "rate": 2.0}, {"max_tokens": None, "rate": 4.0}],
                },
                {
                    "model_key": "matrix-model",
                    "provider": "z-ai",
                    "model_id": "matrix-model",
                    "aliases": [],
                    "billing": "cash",
                    "pricing_mode": "2d_matrix",
                    "matrix": [{"input_max": None, "output_max": None, "input": 1.0, "output": 2.0}],
                },
                {
                    "model_key": "mystery-mode-model",
                    "provider": "xai",
                    "model_id": "mystery-mode-model",
                    "aliases": [],
                    "billing": "cash",
                    "pricing_mode": "quantum_tier",
                    "input": 1.0,
                    "output": 2.0,
                },
                # 5. Estimated / notional / reference cards
                {
                    "model_key": "est-model-oauth",
                    "provider": "muse-oauth",
                    "model_id": "est-model",
                    "aliases": [],
                    "billing": "subscription",
                    "input": 2.0,
                    "cached_input": 0.5,
                    "output": 6.0,
                    "estimated": True,
                },
                {
                    "model_key": "ref-model-oauth",
                    "provider": "xai-oauth",
                    "model_id": "ref-model",
                    "aliases": [],
                    "billing": "subscription",
                    "input": 2.0,
                    "cached_input": 0.5,
                    "output": 6.0,
                    "notional_ref": "grok-4.7",
                },
                {
                    "model_key": "sk-est-model",
                    "provider": "xai",
                    "model_id": "sk-est-model",
                    "aliases": [],
                    "billing": "cash",
                    "input": 1.5,
                    "output": 4.5,
                    "source_kind": "estimated",
                },
            ],
        }
        backend_prices, backend_meta = cli.convert_backend_pricing_snapshot(payload)
        self.assertEqual(backend_meta["unsupported_count"], 4)

        # (1) Tiered card: tier-0 at top level, tier-1 from = 100001, all 4 rates populated
        t_entry = cli.match_price_entry(backend_prices, "openai", "tiered-alias", ts=now)
        self.assertIsNotNone(t_entry)
        self.assertEqual(t_entry["input"], 1.0)
        self.assertEqual(t_entry["cacheWrite"], 2.0)
        self.assertEqual(t_entry["cacheRead"], 0.1)
        self.assertEqual(t_entry["output"], 4.0)
        self.assertEqual(t_entry["tiers"], [{"from": 100001, "input": 3.0, "cacheWrite": 6.0, "cacheRead": 0.3, "output": 12.0}])
        # Boundary check: 100000 stays in tier 0, 100001 switches whole request to tier 1
        c_low = cli._compute_entry_usd(t_entry, (100_000, 0, 0, 10_000), {"unit": "model-response"})
        c_high = cli._compute_entry_usd(t_entry, (100_001, 0, 0, 10_000), {"unit": "model-response"})
        self.assertAlmostEqual(c_low, (100_000 * 1.0 + 10_000 * 4.0) / 1e6, delta=1e-12)
        self.assertAlmostEqual(c_high, (100_001 * 3.0 + 10_000 * 12.0) / 1e6, delta=1e-12)

        # (2) Dual cache write picks 1h tier ($8.0/M, not $5.0/M) and Antigravity gateway maps Claude -> Anthropic
        cw_entry = cli.match_price_entry(backend_prices, "antigravity-cli-gateway", "claude-dual-cw-model", ts=now)
        self.assertIsNotNone(cw_entry)
        self.assertEqual(cw_entry["cacheWrite"], 8.0)
        self.assertEqual(cw_entry["cache_write_basis"], "1h")

        # (3) Peak/off-peak picks peak rates and sets peak_estimate marker
        pk_entry = cli.match_price_entry(backend_prices, "deepseek", "peak-model", ts=now)
        self.assertIsNotNone(pk_entry)
        self.assertEqual(pk_entry["input"], 0.3)
        self.assertEqual(pk_entry["cacheRead"], 0.006)
        self.assertEqual(pk_entry["output"], 1.2)
        self.assertTrue(pk_entry["peak_estimate"])

        # (4) Unsupported cards block stale supplement entries (never fall back!)
        supplement = {
            ("dashscope", "prog-model"): [{"input": 9.9, "cacheWrite": 0.0, "cacheRead": 0.0, "output": 9.9, "effective_from": None, "public_price": True}],
            ("openai", "out-indep-model"): [{"input": 9.9, "cacheWrite": 0.0, "cacheRead": 0.0, "output": 9.9, "effective_from": None, "public_price": True}],
            ("z-ai", "matrix-model"): [{"input": 9.9, "cacheWrite": 0.0, "cacheRead": 0.0, "output": 9.9, "effective_from": None, "public_price": True}],
            ("xai", "mystery-mode-model"): [{"input": 9.9, "cacheWrite": 0.0, "cacheRead": 0.0, "output": 9.9, "effective_from": None, "public_price": True}],
        }
        merged = cli.merge_price_catalogs(backend_prices, supplement)
        e = s.Evidence(now - 86400, now)
        for prov, mod in supplement:
            e.put("test", f"{prov}:{mod}", now - 60, prov, mod, "test", (100_000, 0, 0, 10_000), unit="model-response")
        w = cli.window_result(list(e.records.values()), now, 1, merged, by_model=True)
        for row in w["rows"]:
            self.assertIsNone(row["cost_usd"])
            self.assertEqual(row["unpriced_tokens"], 110_000)
            self.assertTrue(row["no_public_price"])
        self.assertEqual(
            set(w["totals"]["unsupported_backend_models"]),
            {"prog-model", "out-indep-model", "matrix-model", "mystery-mode-model"},
        )

        # (5) Estimated / notional_ref / source_kind="estimated" carry estimated marker & note
        for prov, mod in (("muse-oauth", "est-model-oauth"), ("xai-oauth", "ref-model-oauth"), ("xai", "sk-est-model")):
            est_entry = cli.match_price_entry(backend_prices, prov, mod, ts=now)
            self.assertIsNotNone(est_entry)
            self.assertTrue(est_entry["estimated"])
            self.assertIn("估算", est_entry["note"])

    def test_backend_priority_over_supplement_and_coding_plan_isolation(self):
        supplement_file = self._write_supplement_file(
            [
                {
                    "provider": "antigravity-cli-gateway",
                    "model": "claude-prio-test",
                    "effective_from": None,
                    "input": 99.0,
                    "cacheWrite": 0.0,
                    "cacheRead": 0.0,
                    "output": 99.0,
                },
                {
                    "provider": "google",
                    "model": "supplement-only-model",
                    "effective_from": None,
                    "input": 5.0,
                    "cacheWrite": 0.0,
                    "cacheRead": 0.5,
                    "output": 10.0,
                },
            ]
        )
        backend_payload = {
            "schema_version": 1,
            "catalog_revision": 42,
            "generated_at": "2026-12-21T01:02:03Z",
            "currency": "USD",
            "unit": "per_1m_tokens",
            "models": [
                {
                    "model_key": "claude-prio-test",
                    "provider": "anthropic",
                    "model_id": "claude-prio-test",
                    "aliases": [],
                    "billing": "cash",
                    "input": 4.0,
                    "cached_input": 0.2,
                    "output": 20.0,
                },
                {
                    "model_key": "glm-coding-only",
                    "provider": "z-ai",
                    "model_id": "glm-coding-only",
                    "aliases": [],
                    "billing": "cash",
                    "input": 1.4,
                    "cached_input": 0.26,
                    "output": 4.4,
                },
                {
                    "model_key": "glm-coding-present",
                    "provider": "z-ai-cn-coding",
                    "model_id": "glm-coding-present",
                    "aliases": [],
                    "billing": "cash",
                    "input": 1.14,
                    "cached_input": 0.29,
                    "output": 4.0,
                },
            ],
        }
        mock_fetch = create_autospec(s.fetch_dalton_model_pricing, return_value=backend_payload)
        with patch.dict(
            os.environ,
            {
                "DALTON_BACKEND_URL": "http://127.0.0.1:8000",
                "INTERNAL_SERVICE_TOKEN": "tok-prio-secret",
                "DALTON_PRICES_FILE": str(supplement_file),
            },
        ), patch.object(s, "fetch_dalton_model_pricing", mock_fetch):
            issues = []
            prices, meta = cli.load_effective_price_catalog(issue_fn=lambda c, d: issues.append((c, d)))

        self.assertEqual(issues, [])
        self.assertEqual(meta["source"], "backend")
        self.assertTrue(meta["backend_ok"])
        self.assertIsNone(meta["backend_error"])
        self.assertEqual(meta["catalog_revision"], 42)
        self.assertEqual(meta["generated_at"], "2026-12-21T01:02:03Z")
        self.assertEqual(meta["supplement_entry_count"], 2)

        # Backend Anthropic card shadows supplement antigravity-cli-gateway entry ($4.0, NOT $99.0)
        prio = cli.match_price_entry(prices, "antigravity-cli-gateway", "claude-prio-test")
        self.assertEqual(prio["input"], 4.0)
        self.assertNotIn(("antigravity-cli-gateway", "claude-prio-test"), prices)

        # Supplement-only entry remains available
        supp = cli.match_price_entry(prices, "google", "supplement-only-model")
        self.assertEqual(supp["input"], 5.0)

        # ZCode Coding Plan matches z-ai-cn-coding only; missing card stays unpriced (never uses z-ai)
        self.assertEqual(
            cli.match_price_entry(prices, "builtin:bigmodel-coding-plan", "GLM-coding-present")["input"],
            1.14,
        )
        self.assertIsNone(
            cli.match_price_entry(prices, "builtin:bigmodel-coding-plan", "GLM-coding-only")
        )

    def test_backend_pricing_fetch_failures_disclose_source_and_redact_token(self):
        secret = "super-secret-token-xyz-999"
        empty_supp = self._write_supplement_file([], name="empty_supp.json")

        def run_case(env_extra, side_effect=None):
            fake_home = self.tmp / "fail-home"
            fake_home.mkdir(exist_ok=True)
            env = {
                "HOME": str(fake_home),
                "DALTON_PRICES_FILE": str(empty_supp),
                "DALTON_BACKEND_URL": "http://127.0.0.1:8000",
                "INTERNAL_SERVICE_TOKEN": secret,
            }
            env.update(env_extra)
            mock_get = create_autospec(s._dalton_internal_get_json, side_effect=side_effect)
            with patch.dict(os.environ, env), patch.object(s, "_dalton_internal_get_json", mock_get):
                out_buf = io.StringIO()
                with patch("sys.argv", ["model_usage_cost_cli.py", "--json", "summary", "--days", "1", "--no-ledger"]), \
                     patch("sys.stdout", out_buf):
                    rc = cli.main()
            self.assertEqual(rc, 0)
            return json.loads(out_buf.getvalue()), mock_get

        # 1. Missing env var
        p_missing, m_missing = run_case({"DALTON_BACKEND_URL": ""})
        m_missing.assert_not_called()
        self.assertEqual(p_missing["price_catalog"]["source"], "supplement_only")
        self.assertFalse(p_missing["price_catalog"]["backend_ok"])
        self.assertIn("dalton_pricing_unavailable", p_missing["coverage"]["issues"])
        self.assertNotIn(secret, str(p_missing["price_catalog"]["backend_error"]))

        # 2. HTTP 503 with token leaked in reason
        http_503 = urllib.error.HTTPError(
            "http://127.0.0.1:8000/api/v1/dalton/internal/model-pricing",
            503,
            f"Service Unavailable tok={secret}",
            {},
            None,
        )
        p_503, _ = run_case({}, side_effect=http_503)
        self.assertEqual(p_503["price_catalog"]["source"], "supplement_only")
        self.assertFalse(p_503["price_catalog"]["backend_ok"])
        self.assertIn("dalton_pricing_fetch_failed", p_503["coverage"]["issues"])
        self.assertIn("503", p_503["price_catalog"]["backend_error"])
        self.assertNotIn(secret, p_503["price_catalog"]["backend_error"])
        self.assertIn("[REDACTED]", p_503["price_catalog"]["backend_error"])

        # 3. Timeout with token leaked in message
        p_timeout, _ = run_case({}, side_effect=TimeoutError(f"timed out {secret}"))
        self.assertEqual(p_timeout["price_catalog"]["source"], "supplement_only")
        self.assertFalse(p_timeout["price_catalog"]["backend_ok"])
        self.assertIn("dalton_pricing_fetch_failed", p_timeout["coverage"]["issues"])
        self.assertNotIn(secret, p_timeout["price_catalog"]["backend_error"])
        self.assertIn("[REDACTED]", p_timeout["price_catalog"]["backend_error"])

        # 4. Invalid JSON
        p_json, _ = run_case({}, side_effect=json.JSONDecodeError(f"Expecting value {secret}", "{bad", 1))
        self.assertEqual(p_json["price_catalog"]["source"], "supplement_only")
        self.assertFalse(p_json["price_catalog"]["backend_ok"])
        self.assertIn("dalton_pricing_fetch_failed", p_json["coverage"]["issues"])
        self.assertNotIn(secret, p_json["price_catalog"]["backend_error"])
        self.assertIn("[REDACTED]", p_json["price_catalog"]["backend_error"])

        # 5. Unsupported schema_version (real fetch_dalton_model_pricing validation runs!)
        mock_bad_ver = create_autospec(
            s._dalton_internal_get_json,
            return_value={"schema_version": 2, "models": []},
        )
        fake_home = self.tmp / "fail-home"
        with patch.dict(
            os.environ,
            {
                "HOME": str(fake_home),
                "DALTON_PRICES_FILE": str(empty_supp),
                "DALTON_BACKEND_URL": "http://127.0.0.1:8000",
                "INTERNAL_SERVICE_TOKEN": secret,
            },
        ), patch.object(s, "_dalton_internal_get_json", mock_bad_ver):
            out_buf = io.StringIO()
            with patch("sys.argv", ["model_usage_cost_cli.py", "--json", "prices"]), \
                 patch("sys.stdout", out_buf):
                rc = cli.main()
        self.assertEqual(rc, 0)
        p_ver = json.loads(out_buf.getvalue())
        self.assertEqual(p_ver["price_catalog"]["source"], "supplement_only")
        self.assertFalse(p_ver["price_catalog"]["backend_ok"])
        self.assertIn("dalton_pricing_fetch_failed", p_ver["issues"])
        self.assertIn("schema_version=1", p_ver["price_catalog"]["backend_error"])

    def test_explicit_prices_flag_skips_backend_for_prices_and_summary(self):
        explicit = self._write_supplement_file(
            [
                {
                    "provider": "openai",
                    "model": "hist-model",
                    "effective_from": None,
                    "input": 2.5,
                    "cacheWrite": 0.0,
                    "cacheRead": 0.25,
                    "output": 7.5,
                }
            ],
            name="explicit.json",
        )
        fake_home = self.tmp / "hist-home"
        fake_home.mkdir()
        mock_fetch = create_autospec(s.fetch_dalton_model_pricing, side_effect=AssertionError("must not call backend"))
        with patch.dict(
            os.environ,
            {
                "HOME": str(fake_home),
                "DALTON_BACKEND_URL": "http://127.0.0.1:8000",
                "INTERNAL_SERVICE_TOKEN": "tok",
            },
        ), patch.object(s, "fetch_dalton_model_pricing", mock_fetch):
            for argv in (
                ["model_usage_cost_cli.py", "--prices", str(explicit), "--json", "prices"],
                ["model_usage_cost_cli.py", "--prices", str(explicit), "--json", "summary", "--days", "1", "--no-ledger"],
            ):
                out_buf = io.StringIO()
                with patch("sys.argv", argv), patch("sys.stdout", out_buf):
                    rc = cli.main()
                self.assertEqual(rc, 0)
                payload = json.loads(out_buf.getvalue())
                self.assertEqual(payload["price_catalog"]["source"], "explicit_file")
                self.assertIsNone(payload["price_catalog"]["backend_ok"])
        mock_fetch.assert_not_called()

    def test_incomplete_read_falls_back_and_discloses_for_pricing_and_usage(self):
        import http.client

        secret = "tok-incomplete-secret-888"
        empty_supp = self._write_supplement_file([], name="empty_incomplete.json")
        fake_home = self.tmp / "incomplete-home"
        fake_home.mkdir()
        err = http.client.IncompleteRead(b'{"schema', 10)
        # Usage fetch falls back cleanly with dalton_prod_fetch_failed
        now = dt.datetime(2026, 12, 20, 12, 0, tzinfo=s.UTC).timestamp()
        e = s.Evidence(now - 86400, now)
        mock_usage_get = create_autospec(s._dalton_internal_get_json, side_effect=err)
        with patch.dict(
            os.environ,
            {"DALTON_BACKEND_URL": "http://127.0.0.1:8000", "INTERNAL_SERVICE_TOKEN": secret},
        ), patch.object(s, "_dalton_internal_get_json", mock_usage_get):
            ok = s.scan_dalton_prod(e, window_days=1.0, window_since=now - 86400, window_until=now)
        self.assertFalse(ok)
        self.assertIn("dalton_prod_fetch_failed", e.issues)
        self.assertIn("IncompleteRead", e.dalton_prod["error"])

        # Pricing fetch falls back to supplement and discloses dalton_pricing_fetch_failed
        mock_price_get = create_autospec(s._dalton_internal_get_json, side_effect=err)
        with patch.dict(
            os.environ,
            {
                "HOME": str(fake_home),
                "DALTON_PRICES_FILE": str(empty_supp),
                "DALTON_BACKEND_URL": "http://127.0.0.1:8000",
                "INTERNAL_SERVICE_TOKEN": secret,
            },
        ), patch.object(s, "_dalton_internal_get_json", mock_price_get):
            out_buf = io.StringIO()
            with patch("sys.argv", ["model_usage_cost_cli.py", "--json", "summary", "--days", "1", "--no-ledger"]), \
                 patch("sys.stdout", out_buf):
                rc = cli.main()
        self.assertEqual(rc, 0)
        payload = json.loads(out_buf.getvalue())
        self.assertEqual(payload["price_catalog"]["source"], "supplement_only")
        self.assertFalse(payload["price_catalog"]["backend_ok"])
        self.assertIn("dalton_pricing_fetch_failed", payload["coverage"]["issues"])
        self.assertNotIn(secret, payload["price_catalog"]["backend_error"])

    def test_window_rows_carry_estimated_price_flag(self):
        now = dt.datetime(2026, 11, 20, 12, 0, tzinfo=s.UTC).timestamp()
        prices = {("openai", "gpt-6-luna"): [{"input": 1.0, "cacheWrite": 0.0, "cacheRead": 0.1, "output": 4.0, "effective_from": None, "public_price": True, "note": "估算", "estimated": True}]}
        e = s.Evidence(now - 86400, now)
        e.put("openclaw", "r1", now - 100, "openai", "gpt-6-luna", "openclaw", (1000, 0, 0, 100), unit="model-response")
        w = cli.window_result(list(e.records.values()), now, 1, prices)
        self.assertTrue(w["rows"][0]["price_estimated"])

    def test_single_request_unit_selects_tier_at_100001_input(self):
        pr = {
            "input": 1.0,
            "cacheWrite": 0.0,
            "cacheRead": 0.1,
            "output": 4.0,
            "tiers": [{"from": 100001, "input": 3.0, "cacheWrite": 0.0, "cacheRead": 0.3, "output": 12.0}],
        }
        v_hi = (100_001, 0, 0, 10_000)
        expected_hi = (100_001 * 3.0 + 10_000 * 12.0) / 1e6
        expected_lo = (100_001 * 1.0 + 10_000 * 4.0) / 1e6
        self.assertAlmostEqual(
            cli._compute_entry_usd(pr, v_hi, {"unit": "gateway-request"}),
            expected_lo,
            delta=1e-12,
        )
        self.assertAlmostEqual(
            cli._compute_entry_usd(pr, v_hi, {"unit": "model-invocation", "calls": 1}),
            expected_hi,
            delta=1e-12,
        )
        # Aggregate daily dalton-prod bucket must stay on base tier
        self.assertAlmostEqual(
            cli._compute_entry_usd(pr, v_hi, {"unit": "model-invocation", "dalton_prod": True, "calls": 5}),
            expected_lo,
            delta=1e-12,
        )

    def test_unsupported_backend_card_blocks_suffixed_supplement_entry(self):
        backend_payload = {
            "schema_version": 1,
            "catalog_revision": 1,
            "generated_at": "2026-12-21T00:00:00Z",
            "models": [
                {
                    "model_key": "glm-5.3",
                    "provider": "z-ai-cn-coding",
                    "model_id": "glm-5.3",
                    "aliases": [],
                    "billing": "cash",
                    "pricing_mode": "2d_matrix",
                    "matrix": [{"input_max": None, "output_max": None, "input": 1.0, "output": 2.0}],
                }
            ],
        }
        backend_prices, _ = cli.convert_backend_pricing_snapshot(backend_payload)
        supplement = {
            ("zai", "glm-5.3-high"): [
                {"input": 9.9, "cacheWrite": 0.0, "cacheRead": 0.0, "output": 9.9, "effective_from": None, "public_price": True}
            ]
        }
        merged = cli.merge_price_catalogs(backend_prices, supplement)
        self.assertNotIn(("zai", "glm-5.3-high"), merged)
        self.assertIsNone(cli.match_price_entry(merged, "zai", "glm-5.3-high"))

    def test_unknown_bigmodel_coding_endpoint_stays_unpriced(self):
        backend_prices = {
            ("z-ai-cn-coding", "glm-5.3"): [{"input": 1.14, "cacheWrite": 0.0, "cacheRead": 0.29, "output": 4.0, "effective_from": None, "public_price": True}],
            ("zai", "glm-5.3"): [{"input": 1.4, "cacheWrite": 0.0, "cacheRead": 0.26, "output": 4.4, "effective_from": None, "public_price": True}],
        }
        self.assertIsNotNone(cli.match_price_entry(backend_prices, "builtin:bigmodel-coding-plan", "GLM-5.3"))
        self.assertIsNotNone(cli.match_price_entry(backend_prices, "account:bigmodel-individual-coding-plan", "GLM-5.3"))
        self.assertIsNone(cli.match_price_entry(backend_prices, "account:bigmodel-unknown-coding", "GLM-5.3"))

    def test_subscription_card_always_marked_estimated_even_when_official(self):
        entry = cli.convert_backend_pricing_card(
            {
                "model_key": "sub-official-oauth",
                "provider": "antigravity-oauth",
                "model_id": "sub-official",
                "aliases": [],
                "billing": "subscription",
                "input": 3.0,
                "cached_input": 0.15,
                "output": 15.0,
                "source_kind": "official",
                "estimated": False,
            }
        )
        self.assertTrue(entry["estimated"])
        self.assertIn("估算", entry["note"])

    def test_unsupported_card_issue_deduplicated_across_windows(self):
        fake_home = self.tmp / "multi-win-home"
        fake_home.mkdir()
        empty_supp = self._write_supplement_file([], name="empty_multi_win.json")
        now_dt = dt.datetime(2026, 12, 20, 12, 0, tzinfo=s.UTC)
        now_iso = now_dt.isoformat()
        backend_pricing = {
            "schema_version": 1,
            "catalog_revision": 3,
            "generated_at": now_iso,
            "currency": "USD",
            "unit": "per_1m_tokens",
            "models": [
                {
                    "model_key": "qwen-matrix",
                    "provider": "dashscope",
                    "model_id": "qwen-matrix",
                    "aliases": [],
                    "billing": "cash",
                    "pricing_mode": "2d_matrix",
                    "matrix": [{"input_max": None, "output_max": None, "input": 1.0, "output": 2.0}],
                }
            ],
        }
        usage_payload = {
            "models": [
                {
                    "date": "2026-12-20",
                    "model": "qwen-matrix",
                    "calls": 1,
                    "fresh_input": 1000,
                    "cache_write": 0,
                    "cache_read": 0,
                    "output": 100,
                    "total_tokens": 1100,
                    "runs": 1,
                }
            ],
            "totals": {"calls": 1, "runs": 1, "fresh_input": 1000, "cache_write": 0, "cache_read": 0, "output": 100, "total_tokens": 1100},
        }
        mock_pricing = create_autospec(s.fetch_dalton_model_pricing, return_value=backend_pricing)
        mock_usage = create_autospec(s.fetch_dalton_prod_by_model, return_value=usage_payload)
        with patch.dict(
            os.environ,
            {
                "HOME": str(fake_home),
                "DALTON_PRICES_FILE": str(empty_supp),
                "DALTON_BACKEND_URL": "http://127.0.0.1:8000",
                "INTERNAL_SERVICE_TOKEN": "tok-win",
            },
        ), patch.object(s, "fetch_dalton_model_pricing", mock_pricing), \
             patch.object(s, "fetch_dalton_prod_by_model", mock_usage), \
             patch.object(s, "infer_dalton_provider", create_autospec(s.infer_dalton_provider, return_value="dashscope")):
            out_buf = io.StringIO()
            with patch(
                "sys.argv",
                ["model_usage_cost_cli.py", "--json", "summary", "--windows", "1,7,30", "--as-of", now_iso, "--no-ledger"],
            ), patch("sys.stdout", out_buf):
                rc = cli.main()
        self.assertEqual(rc, 0)
        payload = json.loads(out_buf.getvalue())
        self.assertEqual(payload["coverage"]["issues"].get("backend_pricing_unsupported_card"), 1)

    def test_backend_config_reader_strips_and_validation_lives_in_fetch(self):
        with patch.dict(
            os.environ,
            {"DALTON_BACKEND_URL": "  http://127.0.0.1:8000///  ", "INTERNAL_SERVICE_TOKEN": "  tok-abc  "},
        ):
            self.assertEqual(s.read_dalton_backend_config(), ("http://127.0.0.1:8000", "tok-abc"))

        # Validation lives in fetch_dalton_model_pricing only (not duplicated in converter)
        mock_get = create_autospec(s._dalton_internal_get_json, return_value={"schema_version": 2, "models": []})
        with patch.object(s, "_dalton_internal_get_json", mock_get):
            with self.assertRaises(ValueError):
                s.fetch_dalton_model_pricing("http://127.0.0.1:8000", "tok-abc")
        prices, meta = cli.convert_backend_pricing_snapshot({"schema_version": 2, "models": []})
        self.assertEqual(prices, {})
        self.assertEqual(meta["backend_entry_count"], 0)


if __name__ == "__main__":
    unittest.main()
