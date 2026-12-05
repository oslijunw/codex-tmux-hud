import struct
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/"collector"))
from otlp import anyvalue, decode_export, fields, varint


def integer(value):
    out = bytearray()
    while value > 127:
        out.append((value & 127) | 128)
        value >>= 7
    out.append(value)
    return bytes(out)


def wire(number, value, kind=2):
    tag = integer(number*8+kind)
    if kind == 0:
        return tag + integer(value)
    if kind in (1, 5):
        return tag + value
    if isinstance(value, str):
        value = value.encode()
    return tag + integer(len(value)) + value


def attribute(name, value):
    av = wire(1, value) if isinstance(value, str) else wire(3, value, 0)
    return wire(1, name) + wire(2, av)


class ProtobufTests(unittest.TestCase):
    def test_completed_log_uses_actual_otlp_field_numbers(self):
        trace, span = bytes(range(16)), bytes(range(8))
        record = (wire(1, struct.pack("<Q", 1700000000000000000), 1)
                  + wire(5, wire(1, "completed"))
                  + wire(6, attribute("event.name", "codex.sse_event"))
                  + wire(6, attribute("event.kind", "response.completed"))
                  + wire(6, attribute("output_token_count", 500))
                  + wire(9, trace) + wire(10, span) + wire(12, "codex.sse_event"))
        resource = wire(1, attribute("service.name", "codex_cli_rs"))
        export = wire(1, wire(1, resource) + wire(2, wire(2, record)))
        result = decode_export(export, "logs")["resourceLogs"][0]
        self.assertEqual(result["resource"]["attributes"][0]["value"]["stringValue"], "codex_cli_rs")
        event = result["scopeLogs"][0]["logRecords"][0]
        self.assertEqual(event["timeUnixNano"], "1700000000000000000")
        self.assertEqual(event["traceId"], trace.hex())
        self.assertEqual(event["spanId"], span.hex())
        self.assertEqual(event["attributes"][-1]["value"]["intValue"], "500")

    def test_trace_graph_retains_parent_timestamps_tokens_and_status(self):
        trace = bytes(range(16))
        record = (wire(1, trace) + wire(2, b"12345678") + wire(4, b"abcdefgh")
                  + wire(5, "completed")
                  + wire(7, struct.pack("<Q", 1700000000000000000), 1)
                  + wire(8, struct.pack("<Q", 1700000010000000000), 1)
                  + wire(9, attribute("gen_ai.usage.output_tokens", 1000))
                  + wire(15, wire(3, 1, 0)))
        export = wire(1, wire(2, wire(2, record)))
        item = decode_export(export, "traces")["resourceSpans"][0]["scopeSpans"][0]["spans"][0]
        self.assertEqual(item["name"], "completed")
        self.assertEqual(item["parentSpanId"], b"abcdefgh".hex())
        self.assertEqual(item["status"], {"code": 1})
        self.assertEqual(item["endTimeUnixNano"], "1700000010000000000")

    def test_anyvalue_scalars_and_nested_array(self):
        self.assertEqual(anyvalue(wire(2, 1, 0)), {"boolValue": True})
        self.assertEqual(anyvalue(wire(3, (1 << 64)-1, 0)), {"intValue": "-1"})
        self.assertEqual(anyvalue(wire(4, struct.pack("<d", 12.5), 1)), {"doubleValue": 12.5})
        self.assertEqual(anyvalue(wire(5, wire(1, wire(1, "nested")))), {"arrayValue": {"values": [{"stringValue": "nested"}]}})

    def test_unknown_fields_are_skipped(self):
        export = wire(99, "future extension")
        self.assertEqual(decode_export(export, "traces"), {"resourceSpans": []})

    def test_malformed_protobuf_is_rejected(self):
        for value in (b"\x80", b"\x00", b"\x0a\x05x", b"\x09\x00", b"\x0b", b"\x80"*11):
            with self.subTest(value=value), self.assertRaises(ValueError):
                fields(value)

    def test_attribute_nesting_is_bounded(self):
        data = wire(1, "leaf")
        for _ in range(15):
            data = wire(5, wire(1, data))
        with self.assertRaises(ValueError):
            anyvalue(data)

    def test_malformed_double_wire_length_is_client_error(self):
        # Field 4 must be a fixed64 double, not a length-delimited string.
        with self.assertRaises(ValueError):
            anyvalue(wire(4, b"x"))

    def test_metrics_keep_names_without_invented_samples(self):
        metric = wire(1, "codex.api_request.duration_ms")
        export = wire(1, wire(2, wire(2, metric)))
        decoded = decode_export(export, "metrics")
        self.assertEqual(decoded["resourceMetrics"][0]["scopeMetrics"][0]["metrics"], [{"name": "codex.api_request.duration_ms"}])


if __name__ == "__main__":
    unittest.main()
