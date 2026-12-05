import gzip
import os
import runpy
import http.client
import json
import socket
import errno
import urllib.error
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/"collector"))
from app import LocalServer, main, open_url
from store import Store


class RecordingCollector:
    def __init__(self):
        self.received = []

    def ingest_logs(self, data):
        self.received.append(("logs", data))

    def ingest_traces(self, data):
        self.received.append(("traces", data))

    def ingest_metrics(self, data):
        self.received.append(("metrics", data))


class HTTPTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        cls.store = Store(cls.temp.name)
        cls.collector = RecordingCollector()
        cls.server = LocalServer(("127.0.0.1", 0), cls.store, cls.collector)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)
        cls.store.close()
        cls.temp.cleanup()

    def request(self, method="GET", path="/api/summary", body=None, headers=None, drain=True):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            connection.request(method, path, body=body, headers=headers or {})
            response = connection.getresponse()
            result = response.status, response.read(), dict(response.getheaders())
            if drain:
                self.server.pending.join()
            return result
        finally:
            connection.close()

    def test_summary_and_browser_page_work_on_loopback(self):
        status, body, headers = self.request()
        self.assertEqual(status, 200)
        self.assertIn("models", json.loads(body))
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertNotIn("Access-Control-Allow-Origin", headers)
        status, body, headers = self.request(path="/")
        self.assertEqual(status, 200)
        self.assertIn(b"Codex TPS", body)

    def test_dns_rebinding_host_is_rejected(self):
        status, _, _ = self.request(headers={"Host": "attacker.example:%s" % self.port})
        self.assertEqual(status, 403)

    def test_localhost_host_and_same_origin_are_allowed(self):
        host = "localhost:%s" % self.port
        status, _, _ = self.request(headers={"Host": host, "Origin": "http://" + host})
        self.assertEqual(status, 200)

    def test_foreign_or_null_origin_rejected(self):
        for origin in ("https://attacker.example", "null"):
            with self.subTest(origin=origin):
                status, _, _ = self.request(headers={"Origin": origin})
                self.assertEqual(status, 403)

    def test_json_otlp_and_gzip_are_accepted(self):
        data = {"resourceLogs": []}
        body = json.dumps(data).encode()
        status, _, _ = self.request("POST", "/v1/logs", body,
                                    {"Content-Type": "application/json"})
        self.assertEqual(status, 200)
        status, _, _ = self.request("POST", "/v1/logs", gzip.compress(body),
                                    {"Content-Type": "application/json", "Content-Encoding": "gzip"})
        self.assertEqual(status, 200)
        self.assertEqual(self.collector.received[-1], ("logs", data))

    def test_slow_ingestion_does_not_delay_export_ack_or_health(self):
        entered, release = threading.Event(), threading.Event()
        received = []
        def slow(data):
            entered.set()
            release.wait(5)
            received.append(data)
        with patch.object(self.collector, "ingest_logs", side_effect=slow):
            try:
                code, _, _ = self.request("POST", "/v1/logs", b'{}',
                    {"Content-Type": "application/json"}, drain=False)
                self.assertEqual(code, 200)
                self.assertTrue(entered.wait(1))
                self.assertFalse(release.is_set())
                code, _, _ = self.request(path="/api/health", drain=False)
                self.assertEqual(code, 200)
            finally:
                release.set()
                self.server.pending.join()
        self.assertEqual(received, [{}])

    def test_queue_is_bounded_and_rejects_overflow_for_retry(self):
        entered, release = threading.Event(), threading.Event()
        def slow(data):
            entered.set()
            release.wait(5)
        with patch.object(self.collector, "ingest_logs", side_effect=slow), \
                patch.object(self.server, "max_pending_bytes", 4):
            try:
                post = lambda: self.request("POST", "/v1/logs", b'{}',
                    {"Content-Type": "application/json"}, drain=False)
                self.assertEqual(post()[0], 200)
                self.assertTrue(entered.wait(1))
                self.assertEqual(post()[0], 200)
                status, _, headers = post()
                self.assertEqual(status, 503)
                self.assertEqual(headers["Retry-After"], "1")
            finally:
                release.set()
                self.server.pending.join()
        self.assertEqual(self.server.pending_bytes, 0)

    def test_empty_protobuf_export_is_accepted_and_returns_protobuf(self):
        status, body, headers = self.request("POST", "/v1/traces", b"",
                                             {"Content-Type": "application/x-protobuf"})
        self.assertEqual(status, 200)
        self.assertEqual(body, b"")
        self.assertEqual(headers["Content-Type"], "application/x-protobuf")

    def test_bad_json_gzip_and_unknown_content_type_have_client_errors(self):
        cases = [(b"bad", {"Content-Type": "application/json"}, 400),
                 (b"[]", {"Content-Type": "application/json"}, 400),
                 (b"bad", {"Content-Type": "application/json", "Content-Encoding": "gzip"}, 400),
                 (b"{}", {"Content-Type": "text/plain"}, 415)]
        for body, headers, expected in cases:
            with self.subTest(headers=headers, body=body):
                status, _, _ = self.request("POST", "/v1/logs", body, headers)
                self.assertEqual(status, expected)

    def test_large_content_length_rejected_before_body_read(self):
        status, _, _ = self.request("POST", "/v1/logs", b"", {
            "Content-Type": "application/json", "Content-Length": str(32*1024*1024)})
        self.assertEqual(status, 413)

    def test_gzip_decompressed_size_is_bounded(self):
        compressed = gzip.compress(b" "*300)
        with patch("app.MAX_BODY", 100):
            status, _, _ = self.request("POST", "/v1/logs", compressed,
                                        {"Content-Type": "application/json", "Content-Encoding": "gzip"})
        self.assertEqual(status, 413)

    def test_invalid_query_rejected(self):
        status, _, _ = self.request(path="/api/summary?basis=wrong")
        self.assertEqual(status, 400)
        status, _, _ = self.request(path="/api/series?window=wrong")
        self.assertEqual(status, 400)

    def test_cross_origin_mutation_and_preflight_rejected(self):
        status, _, _ = self.request("POST", "/api/pin", b'{"model":"x"}', {
            "Content-Type": "application/json", "Origin": "https://attacker.example"})
        self.assertEqual(status, 403)
        status, _, _ = self.request("OPTIONS", "/api/pin")
        self.assertEqual(status, 403)

    def test_status_does_not_wait_for_ingestion_lock_or_compute_health(self):
        self.store.set("view:status-test", {"model": "status-model"})
        now = __import__("time").time() - 1
        self.store.add(dict(id="status-request", model="status-model", basis="response",
                            started_at=now-1, ended_at=now, output_tokens=50))
        with self.store.lock, patch.object(self.store, "summary", side_effect=AssertionError("full summary")), \
                patch.object(self.store, "health", side_effect=AssertionError("full health")), \
                patch.object(self.store, "get", side_effect=AssertionError("locked state lookup")):
            status, body, _ = self.request(path="/api/status?view=status-test")
        self.assertEqual(status, 200)
        self.assertIn("status-model · 最近 50.0 t/s", body.decode())
        status, body, _ = self.request(path="/api/status?view=nonexistent-status-view")
        self.assertEqual(status, 200)
        self.assertIn("等待当前窗格数据", body.decode())
        status, _, _ = self.request(path="/api/status?basis=invalid")
        self.assertEqual(status, 400)

    def test_local_status_cli_reads_sqlite_when_receiver_is_unavailable(self):
        now = __import__("time").time() - 1
        self.store.add(dict(id="local-status", model="local-model", basis="response",
                            started_at=now-1, ended_at=now, output_tokens=75))
        argv = ["app.py", "status", "--local", "--data-dir", self.temp.name,
                "--model", "local-model", "--url", "http://127.0.0.1:1"]
        with self.store.lock, patch("sys.argv", argv), \
                patch("app.open_url", side_effect=AssertionError("HTTP must not be used")), \
                patch("builtins.print") as output:
            self.assertEqual(main(), 0)
        self.assertIn("local-model · 最近 75.0", output.call_args.args[0])
        self.assertNotIn("全部", output.call_args.args[0])

    def test_session_query_does_not_display_another_sessions_tps(self):
        now = __import__("time").time() - 1
        for session, speed in (("api-session-a", 25), ("api-session-b", 80)):
            self.store.add(dict(id=session, model="api-session-model", session_id=session,
                                basis="response", started_at=now-1, ended_at=now, output_tokens=speed))
        status, body, _ = self.request(path="/api/status?model=api-session-model&session_id=api-session-a")
        self.assertEqual(status, 200)
        self.assertIn("最近 25.0 t/s", body.decode())
        status, body, _ = self.request(path="/api/status?model=api-session-model&session_id=missing-session")
        self.assertEqual(status, 200)
        self.assertIn("等待当前会话数据", body.decode())
        with patch("sys.argv", ["app.py", "status", "--local", "--data-dir", self.temp.name,
                                "--session", "missing-session", "--model", "api-session-model"]), \
                patch("builtins.print") as output:
            self.assertEqual(main(), 0)
        self.assertIn("等待当前会话数据", output.call_args.args[0])

    def test_local_status_bypasses_shell_proxy(self):
        proxy = "socks5h://127.0.0.1:1"
        with patch.dict("os.environ", {"http_proxy": proxy, "HTTP_PROXY": proxy,
                                      "all_proxy": proxy, "ALL_PROXY": proxy,
                                      "no_proxy": "", "NO_PROXY": ""}):
            with open_url("http://127.0.0.1:%d/api/status" % self.port) as response:
                self.assertEqual(response.status, 200)
            with patch("app.urllib.request.urlopen") as remote:
                open_url("https://example.com/status")
                remote.assert_called_once()

    def test_status_cli_distinguishes_timeout_refused_and_http_errors(self):
        cases = [(TimeoutError(), 2, "查询超时"),
                 (urllib.error.URLError(socket.timeout()), 2, "查询超时"),
                 (urllib.error.URLError(ConnectionRefusedError(errno.ECONNREFUSED, "refused")), 1, "服务未启动"),
                 (urllib.error.HTTPError("http://127.0.0.1", 500, "error", {}, None), 3, "查询失败")]
        for exc, expected, text in cases:
            with self.subTest(error=type(exc).__name__), \
                    patch("sys.argv", ["app.py", "status"]), \
                    patch("app.open_url", side_effect=exc), \
                    patch("builtins.print") as output:
                self.assertEqual(main(), expected)
                self.assertIn(text, output.call_args_list[0].args[0])

    def test_tmux_view_model_follows_latest_timestamp(self):
        def payload(model, nano):
            return {"resourceLogs": [{"scopeLogs": [{"logRecords": [{"timeUnixNano": str(nano),
                "attributes": [{"key": "model", "value": {"stringValue": model}}]}]}]}]}
        for model, stamp in (("new-model", 200), ("old-model", 100)):
            status, _, _ = self.request("POST", "/v1/logs?view=tmux-%251", json.dumps(payload(model, stamp)),
                                        {"Content-Type": "application/json"})
            self.assertEqual(status, 200)
        self.assertEqual(self.store.get("view:tmux-%1")["model"], "new-model")
        attrs = self.collector.received[-1][1]["resourceLogs"][0]["resource"]["attributes"]
        self.assertIn({"key": "monitor.source", "value": {"stringValue": "cli"}}, attrs)


class OaiStatusTests(unittest.TestCase):
    def launcher(self):
        local = Path(__file__).resolve().parents[1]/"oai"
        path = os.environ.get("OAI_LAUNCHER_PATH", str(local if local.exists() else Path.home()/".local/bin/oai"))
        return runpy.run_path(path)

    def test_native_codex_arguments_and_proxy_environment_are_preserved(self):
        fn = self.launcher()["main"]
        variants = [[], ["resume", "session-a"], ["resume", "--all"],
                    ["-c", 'model="custom"', "resume", "session-a"],
                    ["--remote", "unix:///custom.sock", "resume", "session-a"],
                    ["--no-daemon", "resume", "session-a"], ["resume", "--cloud"]]
        for args in variants:
            with self.subTest(args=args), \
                    patch.dict(os.environ, {"TMUX_PANE": "%0", "NO_PROXY": "original.test", "no_proxy": "lower.test"}), \
                    patch.dict(fn.__globals__, bind_threads=lambda:None), \
                    patch("subprocess.run") as run, \
                    patch("os.execvp", side_effect=StopIteration()) as execute:
                with self.assertRaises(StopIteration):
                    fn(["--hud-pane", *args])
                self.assertEqual(execute.call_args.args, ("codex", ["codex", *args]))
                self.assertTrue(all(call.args[0][0] == "tmux" for call in run.call_args_list))
                self.assertEqual(os.environ["NO_PROXY"], "original.test")
                self.assertEqual(os.environ["no_proxy"], "lower.test")

    def test_native_title_selects_only_unique_session_in_the_pane_directory(self):
        import sqlite3
        ns = self.launcher();fn = ns["shared_thread"]
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            with sqlite3.connect(home/'state_5.sqlite') as db:
                db.execute('CREATE TABLE threads(id TEXT, model TEXT, rollout_path TEXT, cwd TEXT, archived INT, name TEXT, title TEXT)')
                db.execute('INSERT INTO threads VALUES(?,?,?,?,?,?,?)',
                           ('thread-a','model-a','/rollout-a','/work/project',0,'会话名称','title-a'))
                db.execute('INSERT INTO threads VALUES(?,?,?,?,?,?,?)',
                           ('thread-b','model-b','/rollout-b','/other/project',0,'会话名称','title-b'))
            with patch.dict(fn.__globals__, CODEX_DIR=home), \
                    patch('subprocess.check_output', return_value='⠹ 会话名称 | project\t/work/project\n'):
                self.assertEqual(fn('%0'), ('model-a', [Path('/rollout-a')]))
                with sqlite3.connect(home/'state_5.sqlite') as db:
                    db.execute('INSERT INTO threads VALUES(?,?,?,?,?,?,?)',
                               ('thread-c','model-c','/rollout-c','/work/project',0,'会话名称','title-c'))
                self.assertIsNone(fn('%0'))

    def test_linux_procfs_finds_rollouts_for_the_pane_and_its_children(self):
        ns = self.launcher();fn = ns['pane_paths']
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for pid, target in (('123', '/sessions/rollout-main.jsonl'),
                                ('234', '/sessions/rollout-child.jsonl')):
                descriptors = root/pid/'fd'
                descriptors.mkdir(parents=True)
                (descriptors/'1').symlink_to(target)
                (descriptors/'2').symlink_to('/tmp/other.txt')
            def mapped_path(*args):
                return root.joinpath(*args[1:]) if args[0] == '/proc' else Path(*args)
            with patch.dict(fn.__globals__, Path=mapped_path), \
                    patch('sys.platform', 'linux'), \
                    patch('subprocess.check_output', return_value='123 1\n234 123\n'):
                self.assertEqual(fn('123'), {Path('/sessions/rollout-main.jsonl'),
                                             Path('/sessions/rollout-child.jsonl')})

    def test_status_queries_current_session_id(self):
        ns = self.launcher();fn = ns["main"]
        result = __import__("subprocess").CompletedProcess([], 0, "Codex TPS · 等待当前会话数据", "")
        with patch.dict(fn.__globals__, shared_thread=lambda pane:None,
                        pane_session=lambda pid,shared:("session-a", Path("/unused")), read_usage=lambda path:{}), \
                patch("subprocess.run", return_value=result) as query, patch("builtins.print") as output:
            fn(["--hud-meter", "tmux-%0", "123"])
            self.assertIn("--session", query.call_args.args[0])
            self.assertIn("session-a", query.call_args.args[0])
            self.assertIn("Waiting for TPS data", output.call_args.args[0])

    def test_unresolved_session_does_not_query_model_wide_tps(self):
        fn = self.launcher()["main"]
        with patch.dict(fn.__globals__, shared_thread=lambda pane:None,pane_session=lambda pid,shared:None), \
                patch("subprocess.run") as query, patch("builtins.print") as output:
            fn(["--hud-meter", "tmux-%0", "123"])
            query.assert_not_called()
            self.assertIn("Waiting for TPS data", output.call_args.args[0])

    def test_session_resolver_prefers_main_rollout_over_subagent(self):
        ns = self.launcher();fn = ns["pane_session"]
        main_id = "12345678-1234-1234-1234-123456789abc"
        child_id = "87654321-4321-4321-4321-cba987654321"
        paths = {Path("/main"), Path("/child")}
        def meta(path):
            return {"id": main_id if path.name=="main" else child_id,
                    "source": "cli" if path.name=="main" else {"subagent":{}}}
        with patch.dict(fn.__globals__, pane_paths=lambda pid:paths,metadata=meta):
            self.assertEqual(fn("123"), (main_id, Path("/main")))


class EndToEndTests(unittest.TestCase):
    def test_real_collector_to_sqlite_to_summary_and_chart(self):
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        from collector import Collector
        from test_collector import request_fixture
        with tempfile.TemporaryDirectory() as directory:
            store = Store(directory)
            server = LocalServer(("127.0.0.1", 0), store, Collector(store))
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            port = server.server_address[1]
            def request(method, path, body=None, headers=None):
                connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                try:
                    connection.request(method, path, body, headers or {})
                    response = connection.getresponse()
                    result = response.status, response.read()
                    server.pending.join()
                    return result
                finally:
                    connection.close()
            try:
                fixtures = [request_fixture(tokens=400, trace="a"*32),
                            request_fixture(tokens=600, trace="b"*32)]
                for fixture in fixtures + fixtures[:1]:
                    code, _ = request("POST", "/v1/traces", json.dumps(fixture), {"Content-Type": "application/json"})
                    self.assertEqual(code, 200)
                code, body = request("GET", "/api/summary")
                self.assertEqual(code, 200)
                summary = json.loads(body)
                self.assertEqual(summary["models"][0]["all"], {"avg": 50.0, "count": 2})
                self.assertEqual(summary["health"]["total_samples"], 2)
                code, body = request("GET", "/api/series?model=model-a&window=all")
                self.assertEqual(code, 200)
                series = json.loads(body)
                self.assertEqual(series["total_count"], 2)
                self.assertEqual([p["tps"] for p in series["points"]], [40.0, 60.0])
                code, body = request("GET", "/api/status?model=model-a")
                self.assertEqual(code, 200)
                self.assertIn("1h 50.0", body.decode())
                self.assertNotIn("全部", body.decode())
                self.assertNotIn("24h", body.decode())
                code, body = request("GET", "/api/export?model=model-a")
                self.assertEqual(code, 200)
                self.assertEqual(len(body.decode().splitlines()), 3)
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=5)
                store.close()


if __name__ == "__main__":
    unittest.main()
