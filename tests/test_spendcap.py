import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import spendcap  # noqa: E402

PRICES = {"test-model": {"in": 1.0, "out": 2.0}, "default": {"in": 10.0, "out": 20.0}}


class Cost(unittest.TestCase):
    def test_known_model_uses_its_price_per_million_tokens(self):
        self.assertAlmostEqual(spendcap.cost_usd("test-model", 1000, 500, PRICES), 0.002)

    def test_unknown_model_uses_the_default_price(self):
        self.assertAlmostEqual(spendcap.cost_usd("who-knows", 1000, 500, PRICES), 0.02)

    def test_unknown_model_without_a_default_is_billed_at_the_built_in_worst_case(self):
        self.assertGreater(spendcap.cost_usd("who-knows", 1000, 500, {}), 0.02)


class Limits(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.ledger = spendcap.Ledger(os.path.join(self.tmp.name, "spend.json"))

    def tearDown(self):
        self.tmp.cleanup()

    def test_under_the_cap_is_allowed(self):
        self.ledger.add(0.5, now="2026-12-19T10:00:00Z")
        self.assertEqual(spendcap.check(self.ledger, daily=1.0, monthly=None, now="2026-12-19T11:00:00Z"), (True, ""))

    def test_at_or_over_the_daily_cap_is_blocked(self):
        self.ledger.add(1.0, now="2026-12-19T10:00:00Z")
        ok, why = spendcap.check(self.ledger, daily=1.0, monthly=None, now="2026-12-19T11:00:00Z")
        self.assertFalse(ok)
        self.assertIn("daily", why)

    def test_a_new_day_resets_the_daily_cap_but_not_the_monthly_one(self):
        self.ledger.add(5.0, now="2026-12-19T23:59:00Z")
        self.assertTrue(spendcap.check(self.ledger, daily=1.0, monthly=None, now="2026-12-20T00:01:00Z")[0])
        ok, why = spendcap.check(self.ledger, daily=1.0, monthly=5.0, now="2026-12-20T00:01:00Z")
        self.assertFalse(ok)
        self.assertIn("monthly", why)

    def test_spend_survives_a_restart(self):
        self.ledger.add(0.25, now="2026-12-19T10:00:00Z")
        again = spendcap.Ledger(os.path.join(self.tmp.name, "spend.json"))
        self.assertAlmostEqual(again.totals("2026-12-19T12:00:00Z")["day"], 0.25)

    def test_a_corrupt_state_file_fails_closed(self):
        path = os.path.join(self.tmp.name, "bad.json")
        with open(path, "w") as handle:
            handle.write("{not json")
        with self.assertRaises(spendcap.StateError):
            spendcap.Ledger(path)


class Usage(unittest.TestCase):
    def test_reads_usage_from_a_json_body(self):
        body = json.dumps({"model": "test-model", "usage": {"prompt_tokens": 12, "completion_tokens": 3}}).encode()
        self.assertEqual(spendcap.usage_from_body(body), ("test-model", 12, 3))

    def test_reads_usage_from_the_last_event_of_a_stream(self):
        stream = (b'data: {"model":"test-model","choices":[{"delta":{"content":"hi"}}]}\n\n'
                  b'data: {"model":"test-model","choices":[],"usage":{"prompt_tokens":7,"completion_tokens":2}}\n\n'
                  b"data: [DONE]\n\n")
        self.assertEqual(spendcap.usage_from_stream(stream), ("test-model", 7, 2))

    def test_estimates_when_usage_is_missing(self):
        model, p, c = spendcap.usage_from_body(b"plain text with no usage", request_bytes=b"x" * 400)
        self.assertEqual((p, c), (100, 6))


class Upstream(BaseHTTPRequestHandler):
    calls = 0

    def do_POST(self):
        type(self).calls += 1
        length = int(self.headers.get("Content-Length") or 0)
        self.rfile.read(length)
        if self.path.endswith("/stream"):
            events = (b'data: {"model":"test-model","choices":[{"delta":{"content":"hi"}}]}\n\n'
                      b'data: {"model":"test-model","choices":[],"usage":{"prompt_tokens":1000,"completion_tokens":500}}\n\n'
                      b"data: [DONE]\n\n")
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(events)
            self.close_connection = True
            return
        body = json.dumps({"model": "test-model", "choices": [], "usage": {"prompt_tokens": 1000, "completion_tokens": 500}}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class EndToEnd(unittest.TestCase):
    def setUp(self):
        Upstream.calls = 0
        self.up = ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
        threading.Thread(target=self.up.serve_forever, daemon=True).start()
        self.tmp = tempfile.TemporaryDirectory()
        self.proxy = spendcap.make_server(
            "127.0.0.1", 0, "http://127.0.0.1:%d" % self.up.server_address[1],
            os.path.join(self.tmp.name, "spend.json"), PRICES, daily=0.003, monthly=None)
        threading.Thread(target=self.proxy.serve_forever, daemon=True).start()
        self.base = "http://127.0.0.1:%d" % self.proxy.server_address[1]

    def tearDown(self):
        self.proxy.shutdown()
        self.proxy.server_close()
        self.up.shutdown()
        self.up.server_close()
        self.tmp.cleanup()

    def post(self):
        request = urllib.request.Request(self.base + "/v1/chat/completions", data=b'{"model":"test-model"}',
                                         headers={"Content-Type": "application/json", "Authorization": "Bearer x"})
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                return response.status, response.read()
        except urllib.error.HTTPError as err:
            return err.code, err.read()

    def test_requests_pass_until_the_cap_then_are_blocked_without_reaching_upstream(self):
        self.assertEqual(self.post()[0], 200)
        self.assertEqual(self.post()[0], 200)
        status, body = self.post()
        self.assertEqual(status, 429)
        self.assertEqual(json.loads(body)["error"]["type"], "spend_cap")
        self.assertEqual(Upstream.calls, 2)

    def test_a_streamed_response_is_passed_through_and_priced(self):
        request = urllib.request.Request(self.base + "/v1/chat/completions/stream", data=b'{"stream":true}',
                                         headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(request, timeout=10) as response:
            body = response.read()
        self.assertIn(b"[DONE]", body)
        with urllib.request.urlopen(self.base + "/_spend", timeout=10) as response:
            self.assertAlmostEqual(json.loads(response.read())["day"], 0.002)

    def test_spend_endpoint_reports_totals(self):
        self.post()
        with urllib.request.urlopen(self.base + "/_spend", timeout=10) as response:
            totals = json.loads(response.read())
        self.assertAlmostEqual(totals["day"], 0.002)
        self.assertEqual(totals["daily_cap"], 0.003)


if __name__ == "__main__":
    unittest.main()
