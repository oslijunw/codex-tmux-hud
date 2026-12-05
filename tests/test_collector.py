"""Synthetic OTLP fixtures match verified Codex source, not live user data."""
import json
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/"collector"))
from collector import Collector, source_of


class MemoryStore:
    def __init__(self):
        self.values = {}
        self.samples = {}
        self.counters = {}

    def get(self, key, default=None):
        return self.values.get(key, default)

    def set(self, key, value):
        self.values[key] = json.loads(json.dumps(value))

    def count(self, key, n=1):
        self.counters[key] = self.counters.get(key, 0) + n

    def add(self, sample):
        if sample["id"] in self.samples:
            return False
        self.samples[sample["id"]] = sample.copy()
        return True

    def enrich_source(self, session_id, source, trace_id):
        for sample in self.samples.values():
            if (sample["session_id"] == session_id and sample.get("trace_id") == trace_id
                    and sample["source"] == "unknown"):
                sample["source"] = source


def attributes(**values):
    return [{"key": k, "value": {"intValue" if isinstance(v, int) else "stringValue": str(v)}}
            for k, v in values.items()]


def span(sid, parent, name, start, end, trace="f" * 32, **values):
    return {"traceId": trace, "spanId": sid, "parentSpanId": parent,
            "name": name, "startTimeUnixNano": str(int(start * 1e9)),
            "endTimeUnixNano": str(int(end * 1e9)), "attributes": attributes(**values)}


def request_fixture(model="model-a", trace="f" * 32, session="session-a", tokens=1000,
                    start=None, source="codex_cli_rs"):
    start = start or time.time() - 100
    # The user-turn/parent lasts 50s (including tools), response lasts 10s,
    # completion span lasts 1ms. Only 10s is an appropriate denominator.
    spans = [
        span("1111111111111111", "", "try_run_sampling_request", start - .1, start + 50,
             trace, model=model, **{"turn_id": "turn-1"}),
        span("2222222222222222", "1111111111111111", "stream_request", start, start + 2, trace),
        span("3333333333333333", "1111111111111111", "receiving_stream", start + 2, start + 50, trace),
        span("4444444444444444", "3333333333333333", "completed", start + 9.999,
             start + 10, trace, **{"gen_ai.usage.output_tokens": tokens,
                                  "codex.usage.reasoning_output_tokens": 300}),
        span("5555555555555555", "1111111111111111", "codex.sampling", start - .1,
             start + 10.1, trace, **{"conversation.id": session, "turn.id": "turn-1"}),
    ]
    return {"resourceSpans": [{"resource": {"attributes": attributes(**{"service.name": source})},
                                "scopeSpans": [{"spans": spans}]}]}


class CollectorTests(unittest.TestCase):
    def setUp(self):
        self.store = MemoryStore()
        self.collector = Collector(self.store)

    def test_response_denominator_not_completed_span_or_tool_time(self):
        self.assertEqual(self.collector.ingest_traces(request_fixture()), 1)
        sample = next(iter(self.store.samples.values()))
        self.assertAlmostEqual(sample["duration_s"], 10, places=3)
        self.assertEqual(sample["output_tokens"], 1000)
        self.assertEqual(sample["reasoning_tokens"], 300)
        self.assertEqual(sample["source"], "cli")
        self.assertEqual(sample["session_id"], "session-a")
        self.assertEqual(sample["basis"], "response")

    def test_stream_events_and_tool_traces_are_not_cached_or_sampled(self):
        fixture = request_fixture()
        spans = fixture['resourceSpans'][0]['scopeSpans'][0]['spans']
        spans[3]['name'] = 'handle_responses'
        for i in range(2000):
            spans.append(span(format(i + 100, '016x'), '3333333333333333',
                              ('append_items', 'fs.get_metadata', 'receiving', 'handle_responses')[i % 4],
                              time.time()-2, time.time()-1, model='model-a',
                              **{'conversation.id': 'session-a'}))
        self.assertEqual(self.collector.ingest_traces(fixture), 1)
        self.assertLess(len(self.collector.spans), 10)
        self.assertLess(len(json.dumps(self.store.get('collector.state.v1'))), 4096)
        self.assertEqual(len(self.store.samples), 1)

    def test_checkpoints_are_periodic_and_graceful_flush_preserves_pending_data(self):
        from unittest.mock import patch
        from collector import STATE_KEY
        with patch('collector.time.monotonic', return_value=100), \
                patch.object(self.store, 'set', wraps=self.store.set) as save:
            self.collector.ingest_traces(request_fixture(trace='a'*32))
            self.collector.ingest_traces(request_fixture(trace='b'*32))
            self.assertEqual(sum(call.args[0] == STATE_KEY for call in save.call_args_list), 1)
            self.collector.flush()
            self.assertEqual(sum(call.args[0] == STATE_KEY for call in save.call_args_list), 2)

    def test_legacy_tool_and_stream_cache_is_discarded_when_loading(self):
        from collector import STATE_KEY
        now = time.time()
        self.store.set(STATE_KEY, {'spans': {str(i): {
            'name': name, 'seen': now, 'attrs': {'model': 'model-a', 'session_id': 'a'}
        } for i, name in enumerate(('append_items', 'fs.get_metadata', 'receiving', 'handle_responses'))},
            'sessions': {}, 'done': {}})
        self.assertEqual(Collector(self.store).spans, {})

    def test_replay_is_idempotent_including_restart(self):
        payload = request_fixture()
        self.collector.ingest_traces(payload)
        self.collector.ingest_traces(payload)
        Collector(self.store).ingest_traces(payload)
        self.assertEqual(len(self.store.samples), 1)

    def test_out_of_order_batches_survive_restart(self):
        payload = request_fixture()
        all_spans = payload["resourceSpans"][0]["scopeSpans"][0]["spans"]
        payload["resourceSpans"][0]["scopeSpans"][0]["spans"] = [all_spans[3]]
        self.assertEqual(self.collector.ingest_traces(payload), 0)
        collector2 = Collector(self.store)
        payload["resourceSpans"][0]["scopeSpans"][0]["spans"] = all_spans[:3] + all_spans[4:]
        self.assertEqual(collector2.ingest_traces(payload), 1)

    def test_simultaneous_requests_are_never_mixed(self):
        now = time.time() - 100
        self.collector.ingest_traces(request_fixture(model="fast", tokens=900, start=now))
        self.collector.ingest_traces(request_fixture(model="slow", tokens=400, start=now,
                                                    trace="e" * 32, session="session-b",
                                                    source="codex_desktop"))
        samples = sorted(self.store.samples.values(), key=lambda s: s["model"])
        self.assertEqual([(s["model"], s["output_tokens"], s["source"]) for s in samples],
                         [("fast", 900, "cli"), ("slow", 400, "desktop")])

    def test_completion_log_duration_cannot_create_tps(self):
        payload = {"resourceLogs": [{"scopeLogs": [{"logRecords": [{
            "timeUnixNano": str(int(time.time() * 1e9)),
            "body": {"stringValue": "PRIVATE PROMPT CONTENT"},
            "attributes": attributes(**{"event.name": "codex.sse_event",
                "event.kind": "response.completed", "output_token_count": 1000,
                "duration_ms": 1, "conversation.id": "session-a", "model": "model-a",
                "user.email": "private@example.com", "prompt": "PRIVATE PROMPT CONTENT"})
        }]}]}]}
        self.assertEqual(self.collector.ingest_logs(payload), 0)
        self.assertTrue(self.store.get("collector.has_completion_logs"))
        saved = json.dumps(self.store.values)
        self.assertNotIn("PRIVATE", saved)
        self.assertNotIn("private@example", saved)
        self.assertEqual(len(self.store.samples), 0)

    def test_log_source_enriches_exact_trace_session(self):
        payload = {"resourceLogs": [{"scopeLogs": [{"logRecords": [{
            "traceId": "f" * 32,
            "attributes": attributes(**{"conversation.id": "session-a", "originator": "codex_desktop"})
        }]}]}]}
        self.collector.ingest_logs(payload)
        self.collector.ingest_traces(request_fixture(source="codex-app-server"))
        self.assertEqual(next(iter(self.store.samples.values()))["source"], "desktop")

    def test_unscoped_session_log_does_not_attribute_trace(self):
        payload = {"resourceLogs": [{"scopeLogs": [{"logRecords": [{
            "attributes": attributes(**{"conversation.id": "session-a", "originator": "codex_desktop"})
        }]}]}]}
        self.collector.ingest_logs(payload)
        self.collector.ingest_traces(request_fixture(source="codex-app-server"))
        self.collector.ingest_logs(payload)
        self.assertEqual(next(iter(self.store.samples.values()))["source"], "unknown")

    def test_delayed_logs_enrich_only_exact_trace_same_session(self):
        self.collector.ingest_traces(request_fixture(source="codex-app-server", trace="f" * 32))
        self.collector.ingest_traces(request_fixture(source="codex-app-server", trace="e" * 32))
        payload = {"resourceLogs": [{"scopeLogs": [{"logRecords": [{
            "traceId": "f" * 32,
            "attributes": attributes(**{"conversation.id": "session-a", "originator": "codex_desktop"})
        }]}]}]}
        self.collector.ingest_logs(payload)
        by_trace = {sample["trace_id"]: sample for sample in self.store.samples.values()}
        self.assertEqual(by_trace["f" * 32]["source"], "desktop")
        self.assertEqual(by_trace["e" * 32]["source"], "unknown")

    def test_resumed_session_other_trace_does_not_inherit_source(self):
        payload = {"resourceLogs": [{"scopeLogs": [{"logRecords": [{
            "traceId": "f" * 32,
            "attributes": attributes(**{"conversation.id": "session-a", "originator": "codex_desktop"})
        }]}]}]}
        self.collector.ingest_logs(payload)
        self.collector.ingest_traces(request_fixture(source="codex-app-server", trace="e" * 32))
        self.assertEqual(next(iter(self.store.samples.values()))["source"], "unknown")

    def test_legacy_session_only_cache_is_not_reused(self):
        from collector import STATE_KEY
        self.store.set(STATE_KEY, {"spans": {}, "done": {}, "sessions": {
            "session-a": {"source": "desktop", "seen": time.time()}}})
        Collector(self.store).ingest_traces(request_fixture(source="codex-app-server"))
        self.assertEqual(next(iter(self.store.samples.values()))["source"], "unknown")

    def test_ambiguous_two_start_spans_are_not_guessed(self):
        fixture = request_fixture()
        spans = fixture["resourceSpans"][0]["scopeSpans"][0]["spans"]
        extra = dict(spans[1], spanId="6666666666666666")
        spans.append(extra)
        self.assertEqual(self.collector.ingest_traces(fixture), 0)

    def test_missing_parent_cannot_match_by_time_or_model(self):
        fixture = request_fixture()
        spans = fixture["resourceSpans"][0]["scopeSpans"][0]["spans"]
        spans[1]["parentSpanId"] = "7777777777777777"
        self.assertEqual(self.collector.ingest_traces(fixture), 0)

    def test_failed_completion_is_excluded(self):
        fixture = request_fixture()
        spans = fixture["resourceSpans"][0]["scopeSpans"][0]["spans"]
        spans[3]["status"] = {"code": 2, "message": "PRIVATE ERROR"}
        self.assertEqual(self.collector.ingest_traces(fixture), 0)
        self.assertNotIn("PRIVATE ERROR", json.dumps(self.store.values))

    def test_successful_zero_output_is_a_real_zero_sample(self):
        self.assertEqual(self.collector.ingest_traces(request_fixture(tokens=0)), 1)
        self.assertEqual(next(iter(self.store.samples.values()))["output_tokens"], 0)

    def test_diagnostics_have_names_only_and_missing_trace_note(self):
        self.test_completion_log_duration_cannot_create_tps()
        self.assertIn("output_token_count", self.store.get("field_names"))
        self.assertIn("log:codex.sse_event:response.completed", self.store.get("event_kinds"))
        self.assertTrue(self.store.get("collector_notes"))

    def test_resolved_slug_preferred_over_user_alias(self):
        from collector import model_of
        self.assertEqual(model_of({"model": "alias", "slug": "resolved-model"}), "resolved-model")

    def test_metrics_histograms_do_not_become_per_request_samples(self):
        self.collector.ingest_metrics({"resourceMetrics": [{"scopeMetrics": [{"metrics": [
            {"name": "codex.responses_api_engine_service_tbt.duration_ms",
             "histogram": {"dataPoints": [{"count": "10", "sum": 120}]}}
        ]}]}]})
        self.assertEqual(len(self.store.samples), 0)
        self.assertTrue(self.store.get("collector.metrics_not_request_samples"))

    def test_monitor_source_override_and_app_server_unknown(self):
        self.assertEqual(source_of({"monitor.source": "cli", "service.name": "codex_desktop"}), "cli")
        self.assertEqual(source_of({"service.name": "codex-app-server"}), "unknown")

    def test_privacy_allowlist_on_span(self):
        fixture = request_fixture()
        fixture["resourceSpans"][0]["scopeSpans"][0]["spans"][0]["attributes"] += attributes(
            cwd="/Users/private/project", prompt="SECRET", **{"user.email": "secret@example.com"})
        self.collector.ingest_traces(fixture)
        saved = json.dumps(self.store.values)
        self.assertNotIn("/Users/private", saved)
        self.assertNotIn("SECRET", saved)
        self.assertNotIn("secret@example", saved)


if __name__ == "__main__":
    unittest.main()
