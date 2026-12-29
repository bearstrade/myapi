"""HTTP helpers — Request, parse_json_body, envelopes."""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from api.http import (ApiError, RawResponse, Request, StreamingResponse,
                      envelope_error, envelope_ok, json_bytes,
                      parse_json_body)


class RequestTest(unittest.TestCase):
    def test_header_lookup_is_case_insensitive(self):
        # contract: the server normalizes header keys to lowercase before
        # building Request; header() looks up by lowercase name
        request = Request(method="POST", path="/v1/keys",
                          headers={"authorization": "Bearer abc",
                                   "content-type": "application/json"})
        self.assertEqual(request.header("authorization"), "Bearer abc")
        self.assertEqual(request.header("CONTENT-TYPE"), "application/json")
        self.assertEqual(request.header("x-missing", "fallback"), "fallback")
        self.assertEqual(request.header("x-missing"), "")


class ParseJsonBodyTest(unittest.TestCase):
    def test_empty_body_is_empty_dict(self):
        self.assertEqual(parse_json_body(""), {})
        self.assertEqual(parse_json_body("   "), {})

    def test_valid_object(self):
        self.assertEqual(parse_json_body('{"a": 1}'), {"a": 1})

    def test_invalid_json_raises_400(self):
        with self.assertRaises(ApiError) as caught:
            parse_json_body("{nope")
        self.assertEqual(caught.exception.http_status, 400)
        self.assertEqual(caught.exception.code, "bad_json")

    def test_non_object_raises_400(self):
        with self.assertRaises(ApiError):
            parse_json_body("[1, 2]")


class EnvelopeTest(unittest.TestCase):
    def test_envelope_ok_shape(self):
        self.assertEqual(envelope_ok({"x": 1}), {"ok": True, "data": {"x": 1}})

    def test_envelope_error_shape(self):
        err = ApiError("boom", code="boom_code", http_status=418,
                       details={"a": 1})
        self.assertEqual(envelope_error(err), {
            "ok": False,
            "error": {"code": "boom_code", "message": "boom",
                      "details": {"a": 1}},
        })
        self.assertEqual(err.to_payload(), {
            "error": {"code": "boom_code", "message": "boom",
                      "details": {"a": 1}},
        })

    def test_error_without_details(self):
        err = ApiError("plain")
        self.assertEqual(err.to_dict(), {"code": "error", "message": "plain"})

    def test_json_bytes_are_utf8(self):
        data = json_bytes({"label": "café"})
        self.assertEqual(data.decode("utf-8"), '{"label": "café"}')

    def test_streaming_and_raw_response_defaults(self):
        raw = RawResponse(body=b"hello", content_type="text/csv")
        self.assertEqual(raw.body, b"hello")
        stream = StreamingResponse(body_iter=iter([b"a"]))
        self.assertIn("event-stream", stream.content_type)


if __name__ == "__main__":
    unittest.main()
