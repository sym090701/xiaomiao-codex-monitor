import unittest
import tempfile
from unittest.mock import AsyncMock, patch
from quota_server import normalize, Collector, create_app
from pathlib import Path
from aiohttp.test_utils import TestClient, TestServer


class QuotaServerTest(unittest.TestCase):
    def test_zero_and_missing_windows(self):
        usage = normalize({"rateLimits": {"primary": {
            "usedPercent": 0, "windowDurationMins": 300, "resetsAt": 1000}}}, now=900)
        self.assertEqual(usage["five_hour"]["remaining_percent"], 100)
        self.assertEqual(usage["five_hour"]["reset_after_seconds"], 100)
        self.assertIsNone(usage["weekly"])

    def test_select_codex_bucket_and_classify_reversed_windows(self):
        usage = normalize({"rateLimitsByLimitId": {"codex": {
            "primary": {"usedPercent": 20, "windowDurationMins": 10080},
            "secondary": {"usedPercent": 40, "windowDurationMins": 300}}}})
        self.assertEqual(usage["weekly"]["remaining_percent"], 80)
        self.assertEqual(usage["five_hour"]["remaining_percent"], 60)

    def test_stale_cache_never_claims_live_quota(self):
        collector = Collector("unused", 60)
        collector.payload = {"ok": True, "five_hour": {"reset_at_epoch": 1000}}
        collector.updated = 900
        with patch("quota_server.time.time", return_value=920):
            self.assertEqual(collector.snapshot()["usage"]["five_hour"]["reset_after_seconds"], 80)
            self.assertTrue(collector.snapshot()["usage"]["ok"])
            collector.failed = True
            self.assertFalse(collector.snapshot()["usage"]["ok"])
        self.assertNotIn("reset_after_seconds", collector.payload["five_hour"])


class TransportTest(unittest.IsolatedAsyncioTestCase):
    async def test_mac_auth_validation_and_expiry(self):
        collector = Collector("unused", 60)
        async def idle():
            import asyncio
            await asyncio.Future()
        token = "test-fixture-only-not-a-real-token-000000"
        metrics = {key: 1 for key in ("cpu_percent", "memory_percent", "memory_pressure_percent", "disk_percent",
                   "cpu_count", "load_1", "net_rx_mbps", "net_tx_mbps", "uptime_seconds",
                   "memory_used_gb", "memory_total_gb", "disk_used_gb", "disk_total_gb")}
        metrics.update(ok=True, host_name="test-mac", account_token="must-be-dropped")
        with patch.object(collector, "poll", idle):
            async with TestClient(TestServer(create_app(collector, token))) as client:
                response = await client.post("/api/mac/metrics", json=metrics)
                self.assertEqual(response.status, 401)
                headers = {"Authorization": "Bearer " + token}
                response = await client.post("/api/mac/metrics", json=metrics, headers=headers)
                self.assertEqual(response.status, 200)
                self.assertTrue(collector.performance()["ok"])
                self.assertNotIn("account_token", collector.performance())
                with patch("quota_server.time.monotonic", return_value=collector.mac_seen + 46):
                    self.assertFalse(collector.performance()["ok"])
                invalid = {**metrics, "cpu_percent": 101}
                response = await client.post("/api/mac/metrics", json=invalid, headers=headers)
                self.assertEqual(response.status, 400)

    async def test_device_receives_snapshot_and_no_mac_metrics(self):
        collector = Collector("unused", 60)
        collector.payload = {"ok": True, "five_hour": None, "weekly": None}
        collector.updated = 10**12
        async def idle():
            import asyncio
            await asyncio.Future()
        with patch.object(collector, "poll", idle):
            async with TestClient(TestServer(create_app(collector))) as client:
                response = await client.get("/usage")
                self.assertTrue((await response.json())["ok"])
                async with client.ws_connect("/ws?device=codexusage") as ws:
                    payload = await ws.receive_json(timeout=2)
                    self.assertEqual(payload["type"], "snapshot")
                    self.assertTrue(payload["screen_on"])
                    self.assertFalse(payload["performance"]["ok"])


class AutoPreheatTest(unittest.IsolatedAsyncioTestCase):
    async def test_completed_and_token_usage_match_accepted_turn(self):
        from test_preheat_cost_probe import FakeProcess
        fields = {"inputTokens": 100, "cachedInputTokens": 20, "outputTokens": 5,
                  "reasoningOutputTokens": 0, "totalTokens": 105}
        proc = FakeProcess([
            {"id": 3, "result": {"turn": {"id": "correct"}}},
            {"method": "turn/completed", "params": {"threadId": "t", "turn": {"id": "old", "status": "completed"}}},
            {"method": "thread/tokenUsage/updated", "params": {"threadId": "t", "turnId": "correct", "tokenUsage": {"last": fields}}},
            {"method": "turn/completed", "params": {"threadId": "t", "turn": {"id": "correct", "status": "completed"}}},
        ])
        collector = Collector("unused", 60)
        collector.payload = {"ok": True, "five_hour": {"used_percent": 0, "reset_at_epoch": 900}}
        with tempfile.TemporaryDirectory() as directory:
            p = collector.preheater
            p.state_file = Path(directory) / "state.json"
            p.state = {"thread_id": "t"}
            with patch("quota_server.time.time", return_value=920), \
                 patch("quota_server.asyncio.create_subprocess_exec", AsyncMock(return_value=proc)), \
                 patch("quota_server.read_limits", AsyncMock(return_value=collector.payload)), \
                 patch.object(p, "_rpc", AsyncMock()):
                result = await p.run(collector)
            self.assertTrue(result["ok"])
            self.assertEqual(p.state["last_token_usage"], fields)

    def test_cost_controls_preserve_default_and_can_opt_in(self):
        p = Collector("unused", 60).preheater
        p.preheat_model = ""
        p.preheat_effort = ""
        p.preheat_standard_tier = False
        default = p._turn_params("thread", "message")
        self.assertNotIn("model", default)
        self.assertNotIn("serviceTierForTurn", default)
        p.preheat_model, p.preheat_effort, p.preheat_standard_tier = "gpt-6-luna", "low", True
        params = p._turn_params("thread", "message")
        self.assertEqual(params["model"], "gpt-6-luna")
        self.assertEqual(params["effort"], "low")
        self.assertEqual(params["serviceTierForTurn"], "default")

    def test_usage_only_accepts_scoped_valid_events(self):
        p = Collector("unused", 60).preheater
        fields = {"inputTokens": 100, "cachedInputTokens": 20, "outputTokens": 5,
                  "reasoningOutputTokens": 0, "totalTokens": 105}
        event = {"method": "thread/tokenUsage/updated", "params": {"threadId": "thread",
                 "turnId": "turn", "tokenUsage": {"last": fields, "total": {}}}}
        self.assertEqual(p._token_usage(event, "thread"), ("turn", fields))
        self.assertIsNone(p._token_usage(event, "other"))
        event["params"]["tokenUsage"]["last"]["cachedInputTokens"] = 101
        self.assertIsNone(p._token_usage(event, "thread"))

    async def test_remote_active_window_fails_closed(self):
        collector = Collector("unused", 60)
        collector.payload = {"ok": True, "five_hour": {"used_percent": 10, "reset_at_epoch": 2000}}
        collector.updated = 920
        with tempfile.TemporaryDirectory() as directory:
            collector.preheater.state_file = Path(directory) / "state.json"
            with patch("quota_server.time.time", return_value=920):
                result = await collector.preheater.run(collector, source="remote")
            self.assertEqual(result["status"], "waiting_reset")

    async def test_retry_after_original_trigger_window_and_only_once(self):
        collector = Collector("unused", 60)
        collector.payload = {"ok": True, "five_hour": {"used_percent": 0, "reset_at_epoch": 900}}
        collector.updated = 2720
        with tempfile.TemporaryDirectory() as directory:
            p = collector.preheater
            p.state_file = Path(directory) / "state.json"
            p.auto_mode = "armed"
            p._prediction_cache = {"predicted_at_epoch": 13520}
            p._prediction_checked = 10**15
            p.state.update(auto_attempted_prediction=13520, auto_retry_count=0,
                           auto_last_result="failed", auto_retry_eligible=True,
                           auto_retry_after=2720, failure_cooldown_until=2720)
            with patch("quota_server.time.time", return_value=2720), \
                    patch.object(p, "run", return_value={"ok": True}) as run:
                await p.maybe_auto(collector)
                await p.maybe_auto(collector)
                run.assert_awaited_once()
            self.assertTrue(list((Path(directory) / "preheat-decisions").glob("*.ndjson")))

    async def test_uncertain_failure_never_retries(self):
        collector = Collector("unused", 60)
        collector.payload = {"ok": True, "five_hour": {"used_percent": 0}}
        collector.updated = 2720
        with tempfile.TemporaryDirectory() as directory:
            p = collector.preheater
            p.state_file = Path(directory) / "state.json"
            p.auto_mode = "armed"
            p._prediction_cache = {"predicted_at_epoch": 13520}
            p._prediction_checked = 10**15
            p.state.update(auto_attempted_prediction=13520, auto_retry_count=0,
                           auto_last_result="failed", auto_retry_eligible=False,
                           auto_last_error="RuntimeError@turn_wait",
                           auto_retry_after=2720)
            with patch("quota_server.time.time", return_value=2720), patch.object(p, "run") as run:
                await p.maybe_auto(collector)
                run.assert_not_called()
            self.assertEqual(p.state["auto_reason"], "uncertain_no_retry")

    async def test_turn_wait_timeout_retries_once_after_fresh_unchanged_window(self):
        collector = Collector("unused", 60)
        collector.payload = {"ok": True, "five_hour": {
            "used_percent": 0, "remaining_percent": 100, "reset_at_epoch": 900}}
        collector.updated = 2720
        with tempfile.TemporaryDirectory() as directory:
            p = collector.preheater
            p.state_file = Path(directory) / "state.json"
            p.auto_mode = "armed"
            p._prediction_cache = {"predicted_at_epoch": 13520}
            p._prediction_checked = 10**15
            p.state.update(auto_attempted_prediction=13520, auto_retry_count=0,
                           auto_last_result="failed", auto_retry_eligible=False,
                           auto_last_error="TimeoutError@turn_wait", auto_last_turn_at=2600,
                           auto_retry_after=2720, failure_cooldown_until=2720,
                           auto_daily_date="1970-01-01", auto_daily_count=1,
                           last_window_assessment={"before_reset": 900,
                                                   "before_remaining": 100})
            with patch("quota_server.time.time", return_value=2720), \
                    patch.object(p, "run", return_value={"ok": True}) as run:
                await p.maybe_auto(collector)
                await p.maybe_auto(collector)
                run.assert_awaited_once_with(collector, source="auto")
            self.assertEqual(p.state["auto_retry_count"], 1)
            self.assertEqual(p.state["auto_daily_count"], 1)

    async def test_turn_wait_timeout_does_not_retry_if_quota_window_changed(self):
        cases = [
            ({"remaining_percent": 100, "reset_at_epoch": 1100}, 2720),
            ({"remaining_percent": 99.9, "reset_at_epoch": 900}, 2720),
            ({"remaining_percent": 100, "reset_at_epoch": 900}, 2599),
        ]
        for current_window, updated in cases:
            with self.subTest(current_window=current_window, updated=updated):
                collector = Collector("unused", 60)
                collector.payload = {"ok": True, "five_hour": {
                    "used_percent": 0, **current_window}}
                collector.updated = updated
                with tempfile.TemporaryDirectory() as directory:
                    p = collector.preheater
                    p.state_file = Path(directory) / "state.json"
                    p.auto_mode = "armed"
                    p._prediction_cache = {"predicted_at_epoch": 13520}
                    p._prediction_checked = 10**15
                    p.state.update(auto_attempted_prediction=13520, auto_retry_count=0,
                                   auto_last_result="failed", auto_retry_eligible=False,
                                   auto_last_error="TimeoutError@turn_wait", auto_last_turn_at=2600,
                                   auto_retry_after=2720, failure_cooldown_until=2720,
                                   last_window_assessment={"before_reset": 900,
                                                           "before_remaining": 100})
                    with patch("quota_server.time.time", return_value=2720), \
                            patch.object(p, "run") as run:
                        await p.maybe_auto(collector)
                        run.assert_not_called()
                    self.assertEqual(p.state["auto_reason"], "uncertain_no_retry")

    def test_window_assessment_never_claims_activation(self):
        p = Collector("unused", 60).preheater
        a = {"five_hour": {"reset_at_epoch": 1000, "remaining_percent": 100}}
        b = {"five_hour": {"reset_at_epoch": 1100, "remaining_percent": 99}}
        self.assertEqual(p._window_assessment(a, b)["result"], "reset_unchanged")
        b["five_hour"]["reset_at_epoch"] = 2000
        self.assertEqual(p._window_assessment(a, b)["result"], "reset_changed_unconfirmed")
        self.assertEqual(p._window_assessment(a, None)["result"], "unknown")

    async def test_failed_preheat_enters_circuit_breaker(self):
        collector = Collector("unused", 60)
        collector.payload = {"ok": True, "five_hour": {"reset_at_epoch": 900}}
        with tempfile.TemporaryDirectory() as directory:
            collector.preheater.state_file = Path(directory) / "state.json"
            collector.preheater.state["failure_cooldown_until"] = 2000
            with patch("quota_server.time.time", return_value=920):
                result = await collector.preheater.run(collector)
            self.assertEqual(result["status"], "failure_cooldown")

    async def test_auto_triggers_at_prediction_without_current_consumption(self):
        collector = Collector("unused", 60)
        collector.payload = {"ok": True, "five_hour": {"reset_at_epoch": 900}}
        collector.updated = 920
        collector.failed = False
        collector._active_rate = 0
        with tempfile.TemporaryDirectory() as directory:
            collector.preheater.state_file = Path(directory) / "state.json"
            collector.preheater.auto_mode = "armed"
            collector.preheater._prediction_cache = {"predicted_at_epoch": 920 + 12600}
            collector.preheater._prediction_checked = 10**15
            with patch("quota_server.time.time", return_value=920), \
                    patch.object(collector.preheater, "run", return_value={"ok": True}) as run:
                result = await collector.preheater.maybe_auto(collector)
            self.assertEqual(result, {"ok": True})
            run.assert_awaited_once_with(collector, source="auto")
            with patch("quota_server.time.time", return_value=920), \
                    patch.object(collector.preheater, "run") as duplicate:
                await collector.preheater.maybe_auto(collector)
                duplicate.assert_not_called()

    async def test_auto_does_not_guess_when_history_is_insufficient(self):
        collector = Collector("unused", 60)
        collector.payload = {"ok": True, "five_hour": {"reset_at_epoch": 900}}
        collector.updated = 920
        collector._active_rate = 0.01
        with tempfile.TemporaryDirectory() as directory:
            collector.preheater.state_file = Path(directory) / "state.json"
            collector.preheater.auto_mode = "armed"
            with patch("quota_server.time.time", return_value=920), \
                    patch.object(collector.preheater, "run", return_value={"ok": True}) as run:
                result = await collector.preheater.maybe_auto(collector)
            self.assertIsNone(result)
            run.assert_not_called()
            self.assertEqual(collector.preheater.state["auto_reason"], "insufficient_history")

    async def test_auto_waits_or_skips_when_outside_trigger_window(self):
        collector = Collector("unused", 60)
        collector.payload = {"ok": True, "five_hour": {"reset_at_epoch": 900}}
        collector.updated = 920
        with tempfile.TemporaryDirectory() as directory:
            collector.preheater.state_file = Path(directory) / "state.json"
            collector.preheater.auto_mode = "armed"
            collector.preheater._prediction_checked = 10**15
            for predicted, reason in [(920 + 12601, "waiting_for_prediction"),
                                      (920 + 12600 - 601, "prediction_window_missed")]:
                collector.preheater._prediction_cache = {"predicted_at_epoch": predicted}
                with patch("quota_server.time.time", return_value=920), \
                        patch.object(collector.preheater, "run") as run:
                    await collector.preheater.maybe_auto(collector)
                    run.assert_not_called()
                self.assertEqual(collector.preheater.state["auto_reason"], reason)

    async def test_auto_skips_an_active_window(self):
        collector = Collector("unused", 60)
        collector.payload = {"ok": True, "five_hour": {"used_percent": 5, "reset_at_epoch": 2000}}
        collector.updated = 920
        with tempfile.TemporaryDirectory() as directory:
            collector.preheater.state_file = Path(directory) / "state.json"
            collector.preheater.auto_mode = "armed"
            with patch("quota_server.time.time", return_value=920), \
                    patch.object(collector.preheater, "run") as run:
                result = await collector.preheater.maybe_auto(collector)
            self.assertIsNone(result)
            run.assert_not_called()

    async def test_auto_defers_active_window_until_reset(self):
        collector = Collector("unused", 60)
        collector.payload = {"ok": True, "five_hour": {"used_percent": 5, "reset_at_epoch": 2000}}
        collector.updated = 920
        with tempfile.TemporaryDirectory() as directory:
            p = collector.preheater
            p.state_file = Path(directory) / "state.json"
            p.auto_mode = "armed"
            p._prediction_cache = {"predicted_at_epoch": 14000}
            p._prediction_checked = 10**15
            with patch("quota_server.time.time", return_value=920), \
                    patch.object(p, "run", return_value={"ok": True}) as run:
                result = await p.maybe_auto(collector)
            self.assertIsNone(result)
            run.assert_not_called()
            self.assertEqual(p.state["auto_reason"], "deferred_until_reset")
            self.assertEqual(p.state["auto_deferred_until_reset"], 2060)

            collector.payload = {"ok": True, "five_hour": {"used_percent": 0, "reset_at_epoch": 2000}}
            collector.updated = 2060
            with patch("quota_server.time.time", return_value=2060), \
                    patch.object(p, "run", return_value={"ok": True}) as run:
                result = await p.maybe_auto(collector)
            self.assertEqual(result, {"ok": True})
            run.assert_awaited_once_with(collector, source="auto")

    async def test_auto_skips_when_reset_follows_predicted_use(self):
        collector = Collector("unused", 60)
        collector.payload = {"ok": True, "five_hour": {"used_percent": 5, "reset_at_epoch": 15000}}
        collector.updated = 920
        with tempfile.TemporaryDirectory() as directory:
            p = collector.preheater
            p.state_file = Path(directory) / "state.json"
            p.auto_mode = "armed"
            p._prediction_cache = {"predicted_at_epoch": 14000}
            p._prediction_checked = 10**15
            with patch("quota_server.time.time", return_value=920), \
                    patch.object(p, "run") as run:
                result = await p.maybe_auto(collector)
            self.assertIsNone(result)
            run.assert_not_called()
            self.assertEqual(p.state["auto_reason"], "skipped_reset_after_predicted_use")

    async def test_auto_does_not_treat_empty_future_reset_as_active(self):
        collector = Collector("unused", 60)
        collector.payload = {"ok": True, "five_hour": {
            "used_percent": 0, "reset_at_epoch": 2000}}
        collector.updated = 920
        with tempfile.TemporaryDirectory() as directory:
            collector.preheater.state_file = Path(directory) / "state.json"
            collector.preheater.auto_mode = "armed"
            collector.preheater._prediction_cache = {"predicted_at_epoch": 920 + 12600}
            collector.preheater._prediction_checked = 10**15
            with patch("quota_server.time.time", return_value=920), \
                    patch.object(collector.preheater, "run", return_value={"ok": True}) as run:
                result = await collector.preheater.maybe_auto(collector)
            self.assertEqual(result, {"ok": True})
            run.assert_awaited_once_with(collector, source="auto")
