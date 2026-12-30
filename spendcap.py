#!/usr/bin/env python3
"""spendcap: a local proxy that stops an AI agent's model calls once a spend limit is reached.

Point your agent at http://127.0.0.1:8787 instead of the provider. The proxy forwards
OpenAI-compatible requests, reads the token usage from each response, adds up the cost, and
answers HTTP 429 with {"error": {"type": "spend_cap"}} once the daily or monthly limit is hit.
The limit lives in a process the agent cannot edit. Standard library only.

  python spendcap.py --upstream https://api.openai.com --daily 5 --monthly 50
"""
import argparse
import json
import os
import sys
import tempfile
import threading
import urllib.error
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# USD per million tokens, used when a model has no entry and no "default" entry exists.
WORST_CASE = {"in": 30.0, "out": 120.0}
HOP_BY_HOP = {"connection", "keep-alive", "transfer-encoding", "te", "trailer", "upgrade", "host", "content-length"}


class StateError(Exception):
    """The state file exists but cannot be read. The proxy refuses to start rather than forget spend."""


def _utc(now=None):
    if now is None:
        return datetime.now(timezone.utc)
    return datetime.strptime(now, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


def cost_usd(model, prompt_tokens, completion_tokens, prices):
    price = prices.get(model) or prices.get("default") or WORST_CASE
    return (prompt_tokens * price["in"] + completion_tokens * price["out"]) / 1_000_000


class Ledger:
    """Spend per UTC day and per UTC month, saved to a JSON file after every request."""

    def __init__(self, path):
        self.path = path
        self.lock = threading.Lock()
        self.data = {"days": {}, "months": {}}
        if os.path.exists(path):
            try:
                with open(path, encoding="utf-8") as handle:
                    loaded = json.load(handle)
                self.data = {"days": dict(loaded["days"]), "months": dict(loaded["months"])}
            except (ValueError, KeyError, TypeError, OSError) as exc:
                raise StateError("cannot read state file %s: %s" % (path, exc))

    def add(self, usd, now=None):
        when = _utc(now)
        with self.lock:
            day, month = when.strftime("%Y-%m-%d"), when.strftime("%Y-%m")
            self.data["days"][day] = self.data["days"].get(day, 0.0) + usd
            self.data["months"][month] = self.data["months"].get(month, 0.0) + usd
            self._save()

    def totals(self, now=None):
        when = _utc(now)
        with self.lock:
            return {"day": self.data["days"].get(when.strftime("%Y-%m-%d"), 0.0),
                    "month": self.data["months"].get(when.strftime("%Y-%m"), 0.0)}

    def _save(self):
        folder = os.path.dirname(os.path.abspath(self.path))
        fd, tmp = tempfile.mkstemp(dir=folder, prefix=".spend-", suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(self.data, handle)
        os.replace(tmp, self.path)


def check(ledger, daily, monthly, now=None):
    totals = ledger.totals(now)
    if daily is not None and totals["day"] >= daily:
        return False, "daily spend cap reached: $%.4f of $%.2f" % (totals["day"], daily)
    if monthly is not None and totals["month"] >= monthly:
        return False, "monthly spend cap reached: $%.4f of $%.2f" % (totals["month"], monthly)
    return True, ""


def _estimate(request_bytes, response_bytes):
    return max(1, len(request_bytes) // 4), max(1, len(response_bytes) // 4)


def usage_from_body(body, request_bytes=b""):
    try:
        data = json.loads(body)
        usage = data.get("usage") or {}
        prompt = usage.get("prompt_tokens", usage.get("input_tokens"))
        completion = usage.get("completion_tokens", usage.get("output_tokens"))
        if prompt is not None and completion is not None:
            return data.get("model", ""), int(prompt), int(completion)
        model = data.get("model", "")
    except (ValueError, AttributeError, TypeError):
        model = ""
    prompt, completion = _estimate(request_bytes, body)
    return model, prompt, completion


def _stream_count(value, previous):
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        return previous
    try:
        count = int(value)
    except ValueError:
        return previous
    return count if count >= 0 else previous


def usage_from_stream(stream, request_bytes=b""):
    model, prompt, completion = "", None, None
    for line in stream.decode("utf-8", "replace").splitlines():
        if not line.startswith("data:") or line.strip() == "data: [DONE]":
            continue
        try:
            event = json.loads(line[5:].strip())
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        # A stream may report input in message_start and output in later events.
        for part in (event.get("message"), event):
            if not isinstance(part, dict):
                continue
            if isinstance(part.get("model"), str) and part["model"]:
                model = part["model"]
            usage = part.get("usage")
            if not isinstance(usage, dict):
                continue
            inputs = usage.get("prompt_tokens", usage.get("input_tokens"))
            outputs = usage.get("completion_tokens", usage.get("output_tokens"))
            prompt = _stream_count(inputs, prompt)
            completion = _stream_count(outputs, completion)
    if prompt is None or completion is None:
        estimated_prompt, estimated_completion = _estimate(request_bytes, stream)
        prompt = max(prompt or 0, estimated_prompt)
        completion = max(completion or 0, estimated_completion)
    return model, prompt, completion


def make_server(host, port, upstream, state_path, prices, daily=None, monthly=None):
    ledger = Ledger(state_path)
    upstream = upstream.rstrip("/")

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def _json(self, status, payload):
            body = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path == "/_spend":
                totals = ledger.totals()
                totals.update({"daily_cap": daily, "monthly_cap": monthly})
                return self._json(200, totals)
            self._forward(b"")

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            self._forward(self.rfile.read(length) if length else b"")

        do_PUT = do_PATCH = do_DELETE = do_POST

        def _forward(self, request_body):
            allowed, why = check(ledger, daily, monthly)
            if not allowed:
                return self._json(429, {"error": {"type": "spend_cap", "message": why}})
            headers = {k: v for k, v in self.headers.items() if k.lower() not in HOP_BY_HOP}
            request = urllib.request.Request(upstream + self.path, data=request_body or None,
                                             headers=headers, method=self.command)
            try:
                response = urllib.request.urlopen(request, timeout=600)
            except urllib.error.HTTPError as err:
                response = err
            except urllib.error.URLError as exc:
                return self._json(502, {"error": {"type": "upstream", "message": str(exc.reason)}})
            streaming = "text/event-stream" in (response.headers.get("Content-Type") or "")
            self.send_response(response.status if hasattr(response, "status") else response.code)
            for key, value in response.headers.items():
                if key.lower() not in HOP_BY_HOP:
                    self.send_header(key, value)
            succeeded = 200 <= (getattr(response, "status", None) or response.code) < 300

            def charge(usage):
                if succeeded:
                    ledger.add(cost_usd(*usage, prices))

            if streaming:
                captured = bytearray()
                try:
                    self.send_header("Connection", "close")
                    self.end_headers()
                    while True:
                        chunk = response.read(1024)
                        if not chunk:
                            break
                        captured.extend(chunk)
                        self.wfile.write(chunk)
                        self.wfile.flush()
                except ConnectionError:
                    pass  # The agent hung up. What it already used is still charged below.
                finally:
                    self.close_connection = True
                    response.close()
                    charge(usage_from_stream(bytes(captured), request_body))
            else:
                captured = response.read()
                # Charge before answering, so an agent that hangs up cannot skip the bill.
                charge(usage_from_body(captured, request_body))
                self.send_header("Content-Length", str(len(captured)))
                self.end_headers()
                self.wfile.write(captured)

        def log_message(self, *args):
            pass

    return ThreadingHTTPServer((host, port), Handler)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--upstream", required=True, help="provider base URL, for example https://api.openai.com")
    parser.add_argument("--daily", type=float, help="daily cap in USD (UTC day)")
    parser.add_argument("--monthly", type=float, help="monthly cap in USD (UTC month)")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8787)
    parser.add_argument("--state", default="spend.json")
    parser.add_argument("--prices", help="JSON file: {\"model\": {\"in\": 2.5, \"out\": 10}, \"default\": {...}} USD per million tokens")
    args = parser.parse_args(argv)
    if args.daily is None and args.monthly is None:
        parser.error("set --daily, --monthly or both; a proxy with no cap does nothing")
    prices = {}
    if args.prices:
        with open(args.prices, encoding="utf-8") as handle:
            prices = json.load(handle)
    try:
        server = make_server(args.host, args.port, args.upstream, args.state, prices, args.daily, args.monthly)
    except StateError as exc:
        print(exc, file=sys.stderr)
        return 2
    print("spendcap on http://%s:%d -> %s  daily=%s monthly=%s" % (args.host, server.server_address[1], args.upstream, args.daily, args.monthly))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
