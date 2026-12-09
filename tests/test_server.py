"""Tests for server.py. They run the real server against a fake Anthropic API, so no key or money is needed.

Run from the project folder:  .venv/bin/python -m unittest discover -s tests -v
"""
import json
import os
import socket
import stat
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import server  # noqa: E402


# ---------- a fake Anthropic Messages API ----------

class Fake:
    mode = "ok"
    last_body = None
    last_headers = None
    hung_up = threading.Event()  # set when the server closes a slow stream


def sse(handler, events):
    handler.send_response(200)
    handler.send_header("Content-Type", "text/event-stream")
    handler.end_headers()
    for ev in events:
        handler.wfile.write(("event: %s\ndata: %s\n\n" % (ev["type"], json.dumps(ev))).encode())
        handler.wfile.flush()


def text_events(chunks, stop_reason="end_turn"):
    events = [
        {"type": "message_start", "message": {"id": "msg_1", "type": "message", "role": "assistant", "model": "claude-opus-5-5",
                                               "content": [], "stop_reason": None, "stop_sequence": None,
                                               "usage": {"input_tokens": 5, "output_tokens": 1}}},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
    ]
    for c in chunks:
        events.append({"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": c}})
    events += [
        {"type": "content_block_stop", "index": 0},
        {"type": "message_delta", "delta": {"stop_reason": stop_reason, "stop_sequence": None}, "usage": {"output_tokens": 7}},
        {"type": "message_stop"},
    ]
    return events


class FakeAnthropic(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def error(self, status, etype, message):
        body = json.dumps({"type": "error", "error": {"type": etype, "message": message}}).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        Fake.last_headers = dict(self.headers)
        Fake.last_body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        m = Fake.mode
        if m == "ok":
            sse(self, text_events(["Hello", " world"]))
        elif m == "json":
            sse(self, text_events(["```json\n", '{"a": 1}', "\n```"]))
        elif m == "refusal":
            sse(self, text_events(["I"], stop_reason="refusal"))
        elif m == "401":
            self.error(401, "authentication_error", "invalid x-api-key")
        elif m == "credit":
            self.error(400, "invalid_request_error", "Your credit balance is too low to access the Anthropic API.")
        elif m == "429":
            self.error(429, "rate_limit_error", "rate limited")
        elif m == "402":
            self.error(402, "billing_error", "billing")
        elif m == "slow":  # "thinking": only pings for a while, like a real stream before the first words
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            start = text_events([])[0]
            try:
                self.wfile.write(("event: message_start\ndata: %s\n\n" % json.dumps(start)).encode())
                for _ in range(100):
                    time.sleep(0.1)
                    self.wfile.write(b"event: ping\ndata: {\"type\": \"ping\"}\n\n")
                    self.wfile.flush()
            except OSError:
                Fake.hung_up.set()


# ---------- helpers ----------

def start(srv):
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv


class ServerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.fake = start(ThreadingHTTPServer(("127.0.0.1", 0), FakeAnthropic))
        server.ENV_FILE = Path(cls.tmp.name) / ".env"
        os.environ["ANTHROPIC_BASE_URL"] = "http://127.0.0.1:%d" % cls.fake.server_address[1]
        os.environ["HN_MAX_RETRIES"] = "0"
        os.environ.pop("ANTHROPIC_API_KEY", None)
        server.save_api_key("sk-ant-test-0000000000")
        cls.srv = start(server.create_server(0, cls.tmp.name))
        cls.port = cls.srv.server_address[1]

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.fake.shutdown()
        cls.tmp.cleanup()

    def setUp(self):
        Fake.mode = "ok"
        self.srv.config.reload()

    def req(self, method, path, body=None, headers=None, raw=False):
        h = {"X-HN": "1", "Host": "localhost:%d" % self.port}
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            h["Content-Type"] = "application/json"
        h.update(headers or {})
        r = urllib.request.Request("http://127.0.0.1:%d%s" % (self.port, path), data=data, method=method, headers=h)
        try:
            with urllib.request.urlopen(r, timeout=10) as resp:
                text = resp.read().decode()
                return resp.status, (text if raw else json.loads(text))
        except urllib.error.HTTPError as e:
            text = e.read().decode()
            return e.code, (text if raw else json.loads(text))

    def claude(self, body):
        status, text = self.req("POST", "/api/claude", body, raw=True)
        lines = [json.loads(ln) for ln in text.splitlines() if ln.strip()] if status == 200 else json.loads(text)
        return status, lines

    # --- pages and protection ---
    def test_serves_page_and_helper_only(self):
        self.assertEqual(self.req("GET", "/", raw=True)[0], 200)
        self.assertEqual(self.req("GET", "/claude-local.js", raw=True)[0], 200)
        for path in ["/.env", "/server.py", "/data/hook-and-needle.sqlite3", "/../.env", "/demo-board.json"]:
            self.assertEqual(self.req("GET", path, raw=True)[0], 404, path)

    def test_page_cannot_be_framed(self):
        with urllib.request.urlopen(urllib.request.Request(
                "http://127.0.0.1:%d/" % self.port, headers={"Host": "localhost:%d" % self.port}), timeout=10) as r:
            self.assertEqual(r.headers["X-Frame-Options"], "DENY")
            self.assertIn("frame-ancestors 'none'", r.headers["Content-Security-Policy"])

    def test_stop_ends_the_upstream_request(self):
        """Closing the page's connection while Claude is still thinking closes the request to Anthropic."""
        Fake.mode = "slow"
        Fake.hung_up.clear()
        body = json.dumps({"messages": "x"}).encode()
        s = socket.create_connection(("127.0.0.1", self.port), timeout=10)
        s.sendall(b"POST /api/claude HTTP/1.1\r\nHost: localhost:%d\r\nX-HN: 1\r\nContent-Type: application/json\r\n"
                  b"Content-Length: %d\r\n\r\n%s" % (self.port, len(body), body))
        self.assertIn(b"200", s.recv(64))  # the stream is open
        s.close()  # Stop
        self.assertTrue(Fake.hung_up.wait(5), "the server kept the Anthropic request open")

    def test_rejects_other_hosts_origins_and_missing_header(self):
        self.assertEqual(self.req("GET", "/", headers={"Host": "evil.example:80"}, raw=True)[0], 403)
        self.assertEqual(self.req("GET", "/api/health", headers={"X-HN": "0"})[0], 403)
        self.assertEqual(self.req("GET", "/api/health", headers={"Origin": "https://evil.example"})[0], 403)
        self.assertEqual(self.req("GET", "/api/health", headers={"Origin": "http://localhost:%d" % self.port})[0], 200)

    def test_health(self):
        status, j = self.req("GET", "/api/health")
        self.assertEqual(status, 200)
        self.assertEqual(j["app"], "hook-and-needle")
        self.assertTrue(j["ai"])
        self.assertEqual(j["model"], "claude-opus-5-5")

    # --- the board ---
    def test_db_round_trip(self):
        col = "data/users/local"
        self.assertEqual(self.req("PUT", "/api/db/doc", {"col": col, "id": "p1", "data": {"title": "Tote", "rows": 1}})[0], 200)
        self.assertEqual(self.req("PATCH", "/api/db/doc", {"col": col, "id": "p1", "patch": {"rows": 2}})[0], 200)
        _, j = self.req("GET", "/api/db?col=" + col)
        self.assertIn({"id": "p1", "data": {"title": "Tote", "rows": 2}}, j["docs"])
        # same code as claude.ai's storage, which the page falls back to set() on
        status, j = self.req("PATCH", "/api/db/doc", {"col": col, "id": "missing", "patch": {"a": 1}})
        self.assertEqual((status, j["code"]), (400, "invalid_argument"))
        self.assertEqual(self.req("DELETE", "/api/db/doc?col=%s&id=p1" % col)[0], 200)
        _, j = self.req("GET", "/api/db?col=" + col)
        self.assertNotIn("p1", [d["id"] for d in j["docs"]])

    def test_db_rejects_bad_paths(self):
        self.assertEqual(self.req("GET", "/api/db?col=data/users")[0], 400)  # a document path, not a collection
        self.assertEqual(self.req("GET", "/api/db?col=../x")[0], 400)
        self.assertEqual(self.req("PUT", "/api/db/doc", {"col": "data/users/local", "id": "a/b", "data": {}})[0], 400)
        self.assertEqual(self.req("PUT", "/api/db/doc", {"col": "data/users/local", "id": "a", "data": [1]})[0], 400)

    # --- Claude ---
    def test_streams_text(self):
        status, lines = self.claude({"messages": "Hi", "tier": "complex"})
        self.assertEqual(status, 200)
        self.assertEqual("".join(x["text"] for x in lines if x["t"] == "text"), "Hello world")
        self.assertEqual(lines[-1], {"t": "done", "stop_reason": "end_turn"})
        b = Fake.last_body
        self.assertEqual(b["model"], "claude-opus-5-5")
        self.assertEqual(b["output_config"], {"effort": "high"})
        self.assertEqual(b["fallbacks"], "default")
        self.assertTrue(b["stream"])
        self.assertNotIn("system", b)
        self.assertIn("server-side-fallback-2026-07-01", Fake.last_headers.get("anthropic-beta", ""))

    def test_json_mode_and_images(self):
        status, lines = self.claude({"messages": [{"role": "user", "content": "Describe"}], "json": True,
                                     "images": [{"media_type": "image/png", "data": "aGVsbG8="}]})
        self.assertEqual(status, 200)
        b = Fake.last_body
        self.assertIn("JSON", b["system"])
        self.assertEqual(b["output_config"], {"effort": "medium"})
        content = b["messages"][-1]["content"]
        self.assertEqual(content[0]["type"], "image")
        self.assertEqual(content[1], {"type": "text", "text": "Describe"})

    def test_rejects_bad_images_and_messages(self):
        status, j = self.claude({"messages": "x", "images": [{"media_type": "image/svg+xml", "data": "aGk="}]})
        self.assertEqual((status, j["code"]), (400, "image_rejected"))
        status, j = self.claude({"messages": [{"role": "assistant", "content": "x"}]})
        self.assertEqual((status, j["code"]), (400, "bad_request"))

    def test_refusal_is_reported(self):
        Fake.mode = "refusal"
        status, lines = self.claude({"messages": "x"})
        self.assertEqual(lines[-1], {"t": "done", "stop_reason": "refusal"})

    def test_upstream_errors_become_plain_codes(self):
        for mode, status, code in [("401", 401, "bad_key"), ("credit", 402, "billing"), ("402", 402, "billing"), ("429", 429, "rate_limited")]:
            Fake.mode = mode
            got_status, j = self.claude({"messages": "x"})
            self.assertEqual((got_status, j["code"]), (status, code), mode)
            self.assertNotIn("sk-ant", json.dumps(j))

    # --- the API key ---
    def test_key_saving(self):
        status, j = self.req("POST", "/api/key", {"key": "not-a-key"})
        self.assertEqual((status, j["code"]), (400, "bad_key"))
        self.assertEqual(self.req("POST", "/api/key", {"key": "sk-ant-test-1111111111"})[0], 200)
        self.assertIn("ANTHROPIC_API_KEY=sk-ant-test-1111111111", server.ENV_FILE.read_text())
        self.assertEqual(stat.S_IMODE(server.ENV_FILE.stat().st_mode), 0o600)
        self.assertEqual(server.ENV_FILE.read_text().count("ANTHROPIC_API_KEY="), 1)

    def test_no_key(self):
        saved = server.ENV_FILE.read_text()
        try:
            server.ENV_FILE.write_text("")
            self.srv.config.reload()
            self.assertFalse(self.req("GET", "/api/health")[1]["ai"])
            status, j = self.claude({"messages": "x"})
            self.assertEqual((status, j["code"]), (503, "no_key"))
        finally:
            server.ENV_FILE.write_text(saved)


if __name__ == "__main__":
    unittest.main()
