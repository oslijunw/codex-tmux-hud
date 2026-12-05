import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/"collector"))
from app import installed_url
from collector import Collector
from store import Store
from test_collector import request_fixture, attributes


class IntegrationRegressionTests(unittest.TestCase):
    def test_late_source_is_trace_specific_even_when_session_is_resumed(self):
        with tempfile.TemporaryDirectory() as directory:
            store = Store(directory)
            collector = Collector(store)
            for trace in ("a"*32, "b"*32):
                collector.ingest_traces(request_fixture(trace=trace, source="codex-app-server"))
            collector.ingest_logs({"resourceLogs": [{"scopeLogs": [{"logRecords": [{
                "traceId": "a"*32,
                "attributes": attributes(**{"conversation.id": "session-a", "originator": "codex_desktop"})
            }]}]}]})
            rows = store.series("model-a", "all")["points"]
            by_trace = {row["trace_id"]: row["source"] for row in rows}
            self.assertEqual(by_trace, {"a"*32: "desktop", "b"*32: "unknown"})
            self.assertEqual(store.summary()["models"][0]["all"]["count"], 2)
            store.close()

    def test_custom_port_is_read_from_install_state(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            target = home / "Library/Application Support/CodexTPS/install-state.json"
            target.parent.mkdir(parents=True)
            with patch("app.Path.home", return_value=home):
                self.assertEqual(installed_url(), "http://127.0.0.1:4319")
                target.write_text(json.dumps({"port": 4329}))
                self.assertEqual(installed_url(), "http://127.0.0.1:4329")
                target.write_text(json.dumps({"port": 99999}))
                self.assertEqual(installed_url(), "http://127.0.0.1:4319")

    def test_csv_time_window_keeps_only_matching_requests(self):
        with tempfile.TemporaryDirectory() as directory:
            store = Store(directory)
            collector = Collector(store)
            collector.ingest_traces(request_fixture(trace="a"*32, start=time.time()-100))
            collector.ingest_traces(request_fixture(trace="b"*32, start=time.time()-7200))
            csv_hour = store.export_csv("model-a", window="1h").splitlines()
            csv_all = store.export_csv("model-a", window="all").splitlines()
            self.assertEqual(len(csv_hour), 2)
            self.assertEqual(len(csv_all), 3)
            store.close()
