import csv
from concurrent.futures import ThreadPoolExecutor
import io
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/"collector"))
from store import Store


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(self.temp.name)
        self.now = time.time() - 10

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    def sample(self, identifier, speed=50, duration=10, age=0, model="model-a", **extra):
        end = self.now - age
        return dict(id=identifier, model=model, basis="response", started_at=end-duration,
                    ended_at=end, duration_s=duration, output_tokens=int(speed*duration),
                    **extra)

    def model(self, **kwargs):
        return self.store.summary(now=self.now, **kwargs)["models"][0]

    def test_concurrent_same_model_requests_use_arithmetic_average(self):
        # Same finish instant, different durations: mean speed is 50, not 100
        # (concurrent throughput) or 58 (duration-weighted mean).
        self.store.add(self.sample("a", speed=40, duration=1))
        self.store.add(self.sample("b", speed=60, duration=9))
        row = self.model()
        self.assertEqual(row["hour"], {"avg": 50.0, "count": 2})
        self.assertEqual(row["all"], {"avg": 50.0, "count": 2})

    def test_models_remain_separate(self):
        self.store.add(self.sample("a", speed=40, model="model-a"))
        self.store.add(self.sample("b", speed=90, model="model-b"))
        rows = self.store.summary(now=self.now)["models"]
        self.assertEqual([(r["model"], r["all"]["avg"]) for r in rows], [("model-a", 40), ("model-b", 90)])

    def test_rolling_windows_include_exact_boundary_and_exclude_older(self):
        for identifier, speed, age in [("now", 10, 0), ("hour", 20, 3600),
                                       ("past-hour", 30, 3600.001),
                                       ("day", 40, 86400), ("past-day", 50, 86400.001)]:
            self.store.add(self.sample(identifier, speed=speed, age=age))
        row = self.model()
        self.assertEqual(row["hour"], {"avg": 15, "count": 2})
        self.assertEqual(row["day"], {"avg": 25, "count": 4})
        self.assertEqual(row["all"], {"avg": 30, "count": 5})
        self.assertEqual(row["latest"]["id"], "now")

    def test_duplicate_delivery_is_idempotent_but_source_can_be_enriched(self):
        sample = self.sample("duplicate")
        self.assertTrue(self.store.add(sample))
        self.assertFalse(self.store.add(dict(sample, source="desktop")))
        self.assertEqual(self.model()["all"]["count"], 1)
        self.assertEqual(self.model()["latest"]["source"], "desktop")

    def test_sources_and_bases_can_be_filtered(self):
        self.store.add(self.sample("cli", speed=20, source="cli"))
        self.store.add(self.sample("desktop", speed=80, source="desktop"))
        decoded = self.sample("decode", speed=120, source="desktop")
        decoded["basis"] = "decode"
        self.store.add(decoded)
        self.assertEqual(self.model(source="cli")["all"]["avg"], 20)
        self.assertEqual(self.model(source="desktop")["all"]["avg"], 80)
        self.assertEqual(self.model(basis="decode")["all"]["avg"], 120)

    def test_zero_output_is_a_valid_zero_speed_sample(self):
        self.assertTrue(self.store.add(self.sample("zero", speed=0)))
        self.assertEqual(self.model()["all"], {"avg": 0.0, "count": 1})

    def test_invalid_or_nonfinite_duration_never_enters_averages(self):
        bad = [dict(duration_s=0), dict(duration_s=-1), dict(duration_s=float("nan")),
               dict(duration_s=float("inf")), dict(output_tokens=-10),
               dict(output_tokens=2.5), dict(output_tokens=True),
               dict(ended_at=float("inf")), dict(model="unknown"),
               dict(model=None), dict(model=42), dict(model=""),
               dict(id=None), dict(id=""), dict(output_tokens=2**63)]
        for index, override in enumerate(bad):
            with self.subTest(override=override):
                sample = self.sample(str(index))
                sample.update(override)
                self.assertFalse(self.store.add(sample))
        self.assertEqual(self.store.health()["total_samples"], 0)
        self.assertEqual(self.store.health()["rejected_samples"], len(bad))

    def test_parallel_ingestion_is_atomic_and_duplicate_safe(self):
        with ThreadPoolExecutor(max_workers=8) as executor:
            results = list(executor.map(lambda i: self.store.add(self.sample(str(i % 20), speed=40)), range(100)))
        self.assertEqual(sum(results), 20)
        self.assertEqual(self.model()["all"], {"avg": 40.0, "count": 20})

    def test_all_time_persists_across_process_restart(self):
        self.store.add(self.sample("persistent"))
        self.store.close()
        self.store = Store(self.temp.name)
        self.assertEqual(self.model()["all"]["count"], 1)
        self.assertFalse(self.store.add(self.sample("persistent")))

    def test_empty_filtered_bucket_is_null_not_zero(self):
        self.store.add(self.sample("old", age=90000))
        row = self.model()
        self.assertEqual(row["hour"], {"avg": None, "count": 0})
        self.assertIsNone(self.model(source="cli")["latest"])

    def test_csv_escapes_spreadsheet_formulas(self):
        self.store.add(self.sample("=request", model="=SUM(1,2)", session_id="@session"))
        rows = list(csv.DictReader(io.StringIO(self.store.export_csv())))
        self.assertEqual(rows[0]["id"], "'=request")
        self.assertEqual(rows[0]["model"], "'=SUM(1,2)")
        self.assertEqual(rows[0]["session_id"], "'@session")

    def test_chart_reduction_keeps_real_extremes_and_stats_use_all_samples(self):
        for index in range(20):
            self.store.add(self.sample(str(index), speed=index+1, age=20-index))
        with patch("store.time.time", return_value=self.now):
            series = self.store.series("model-a", "all", limit=8)
        self.assertTrue(series["downsampled"])
        self.assertEqual(series["total_count"], 20)
        self.assertEqual(series["points"][0]["tps"], 1)
        self.assertEqual(series["points"][-1]["tps"], 20)
        self.assertEqual(self.model()["all"]["avg"], 10.5)

    def test_status_matches_summary_windows_and_filters(self):
        for identifier, speed, age, model, source in [
            ("now", 10, 0, "model-a", "cli"),
            ("hour", 20, 3600, "model-a", "desktop"),
            ("past-hour", 30, 3600.001, "model-a", "cli"),
            ("day", 40, 86400, "model-a", "cli"),
            ("past-day", 50, 86400.001, "model-a", "cli"),
            ("other", 90, 0, "model-b", "cli")]:
            self.store.add(self.sample(identifier, speed=speed, age=age, model=model, source=source))
        for source in ("all", "cli", "desktop", "unknown"):
            with self.subTest(source=source):
                expected = self.store.summary(source=source, now=self.now)["models"][0]
                actual = self.store.status_summary("model-a", source=source, now=self.now)["models"][0]
                self.assertEqual(actual, {key: expected[key] for key in ("model", "latest", "hour")})
                self.assertNotIn("day", actual)
                self.assertNotIn("all", actual)
        self.assertEqual(self.store.status_summary("missing")["models"], [])
        with self.assertRaises(ValueError):
            self.store.status_summary(basis="invalid")

    def test_status_never_borrows_another_sessions_same_model_samples(self):
        self.store.add(self.sample("session-a-1", speed=20, age=10, session_id="a"))
        self.store.add(self.sample("session-a-2", speed=40, age=5, session_id="a"))
        self.store.add(self.sample("session-b-1", speed=90, session_id="b"))
        row = self.store.status_summary("model-a", session_id="a", now=self.now)["models"][0]
        self.assertEqual(row["latest"]["id"], "session-a-2")
        self.assertEqual(row["hour"], {"avg": 30, "count": 2})
        self.assertEqual(self.store.status_summary("model-a", session_id="missing")["models"], [])
        self.assertTrue(self.store.status_summary("model-a", session_id="missing")["waiting_for_session"])

    def test_session_selection_ignores_global_pin_and_stale_pane_model(self):
        self.store.add(self.sample("a", model="model-a", session_id="a"))
        self.store.add(self.sample("b", model="model-b", session_id="b"))
        self.store.set("pinned_model", "model-b")
        self.store.set("view:stale-pane", {"model": "model-b"})
        row = self.store.status_summary(session_id="a", view="stale-pane")["models"][0]
        self.assertEqual(row["model"], "model-a")
        self.assertTrue(self.store.status_summary(session_id="missing")["waiting_for_session"])

    def test_status_model_selection_and_view_isolation(self):
        self.store.add(self.sample("a", model="model-a", age=10))
        self.store.add(self.sample("b", model="model-b"))
        self.assertEqual(self.store.status_summary()["models"][0]["model"], "model-b")
        self.store.set("pinned_model", "model-a")
        self.assertEqual(self.store.status_summary()["models"][0]["model"], "model-a")
        self.assertTrue(self.store.status_summary(view="missing")["waiting_for_view"])
        self.store.set("view:tmux-%1", {"model": "model-b"})
        self.assertEqual(self.store.status_summary(view="tmux-%1")["models"][0]["model"], "model-b")
        self.assertEqual(self.store.status_summary("model-a", view="tmux-%1")["models"][0]["model"], "model-a")

    def test_status_reads_committed_snapshot_while_writer_holds_lock(self):
        self.store.add(self.sample("a", speed=40))
        with ThreadPoolExecutor(max_workers=1) as pool:
            try:
                with self.store.lock:
                    self.store.db.execute("BEGIN IMMEDIATE")
                    self.store.db.execute("UPDATE samples SET tps=99 WHERE id='a'")
                    future = pool.submit(self.store.status_summary, "model-a")
                    result = future.result(timeout=1)
                    self.assertEqual(result["models"][0]["hour"], {"avg": 40, "count": 1})
            finally:
                self.store.db.rollback()

    def test_state_serialization_does_not_hold_write_lock(self):
        encode = __import__("json").dumps
        def checked_encode(*args, **kwargs):
            self.assertFalse(self.store.lock._is_owned())
            return encode(*args, **kwargs)
        with patch("store.json.dumps", side_effect=checked_encode):
            self.store.set("large-state", {"value": [1, 2, 3]})
        self.assertEqual(self.store.get("large-state"), {"value": [1, 2, 3]})

    def test_invalid_filter_is_rejected(self):
        with self.assertRaises(ValueError):
            self.store.summary(source="sql-injection")
        with self.assertRaises(ValueError):
            self.store.series("model", window="week")


if __name__ == "__main__":
    unittest.main()
