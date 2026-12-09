#!/usr/bin/env python3
"""Hook & Needle: the small server that runs the full app on your own computer.

It does three things:
  * serves the page (index.html) and its helper (claude-local.js);
  * keeps your board in a SQLite file on this computer (data/hook-and-needle.sqlite3);
  * sends Claude requests with your Anthropic API key, which never leaves this computer
    except to go to Anthropic.

Start it by double-clicking start.command, or run:  python3 server.py --open

Only this computer can reach it: it listens on 127.0.0.1 and checks every request's Host,
Origin and a custom header, so other websites you visit can't use your key or read your board.
"""
import argparse
import base64
import json
import os
import re
import select
import socket
import sqlite3
import sys
import threading
import time
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parent
ENV_FILE = Path(os.environ.get("HN_ENV_FILE", ROOT / ".env"))
DEFAULT_PORT = 8765
DEFAULT_MODEL = "claude-opus-5-5"
# The page asks for a "tier"; every tier uses the same model and only the effort changes.
EFFORT = {"quick": "low", "default": "medium", "complex": "high"}
# If Claude declines a request, the API retries it on a suitable fallback model in the same call.
FALLBACK_BETA = "server-side-fallback-2026-07-01"
MAX_TOKENS = 64000
MAX_BODY = 30 * 1024 * 1024
IMAGE_TYPES = {"image/jpeg", "image/png", "image/gif", "image/webp"}
SEGMENT = r"[A-Za-z0-9_-]{1,128}"
COLLECTION_RE = re.compile(rf"^{SEGMENT}(/{SEGMENT}/{SEGMENT}){{0,4}}$")  # odd number of segments
DOC_ID_RE = re.compile(rf"^{SEGMENT}$")
KEY_RE = re.compile(r"^sk-ant-[A-Za-z0-9_\-]{10,300}$")
JSON_SYSTEM = (
    "Reply with only the JSON value that was asked for: no words before or after it, "
    "and no Markdown code fences."
)
STATIC = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/claude-local.js": ("claude-local.js", "text/javascript; charset=utf-8"),
}


class ApiError(Exception):
    def __init__(self, status, code, message):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


# ---------- settings (.env) ----------

def read_env_file():
    values = {}
    try:
        text = ENV_FILE.read_text(encoding="utf-8")
    except FileNotFoundError:
        return values
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def save_api_key(key):
    lines = []
    try:
        lines = ENV_FILE.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        pass
    lines = [ln for ln in lines if not ln.strip().startswith("ANTHROPIC_API_KEY=")]
    lines.append("ANTHROPIC_API_KEY=" + key)
    fd = os.open(str(ENV_FILE), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    os.chmod(str(ENV_FILE), 0o600)


class Config:
    """Reads .env (then the environment) and builds the Anthropic client on first use."""

    def __init__(self):
        self.lock = threading.Lock()
        self.reload()

    def reload(self):
        env = read_env_file()
        with self.lock:
            # .env wins, because that's where the app's "Save key" button writes
            self.api_key = env.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_API_KEY", "")
            self.model = env.get("HN_MODEL") or os.environ.get("HN_MODEL") or DEFAULT_MODEL
            self.base_url = os.environ.get("ANTHROPIC_BASE_URL") or env.get("ANTHROPIC_BASE_URL") or None
            self.max_retries = int(os.environ.get("HN_MAX_RETRIES", "2"))
            self._client = None

    def sdk_ok(self):
        try:
            import anthropic  # noqa: F401
            return True
        except ImportError:
            return False

    def client(self):
        with self.lock:
            if not self.api_key:
                return None
            if self._client is None:
                import anthropic
                self._client = anthropic.Anthropic(
                    api_key=self.api_key, base_url=self.base_url, max_retries=self.max_retries
                )
            return self._client


# ---------- the board (SQLite) ----------

class Store:
    def __init__(self, path):
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.lock = threading.Lock()
        self.db = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        # the default rollback journal (not WAL): the .sqlite3 file is complete whenever the app is idle,
        # so copying the data folder is a real backup
        self.db.execute("PRAGMA journal_mode=DELETE")
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS docs ("
            " col TEXT NOT NULL, id TEXT NOT NULL, data TEXT NOT NULL, updated_at REAL NOT NULL,"
            " PRIMARY KEY (col, id))"
        )

    def list(self, col):
        with self.lock:
            rows = self.db.execute("SELECT id, data FROM docs WHERE col = ? ORDER BY id", (col,)).fetchall()
        return [{"id": doc_id, "data": json.loads(data)} for doc_id, data in rows]

    def set(self, col, doc_id, data):
        with self.lock:
            self.db.execute(
                "INSERT OR REPLACE INTO docs (col, id, data, updated_at) VALUES (?, ?, ?, ?)",
                (col, doc_id, json.dumps(data, separators=(",", ":")), time.time()),
            )

    def update(self, col, doc_id, patch):
        with self.lock:
            row = self.db.execute("SELECT data FROM docs WHERE col = ? AND id = ?", (col, doc_id)).fetchone()
            if row is None:
                return False
            data = json.loads(row[0])
            data.update(patch)
            self.db.execute(
                "UPDATE docs SET data = ?, updated_at = ? WHERE col = ? AND id = ?",
                (json.dumps(data, separators=(",", ":")), time.time(), col, doc_id),
            )
            return True

    def delete(self, col, doc_id):
        with self.lock:
            self.db.execute("DELETE FROM docs WHERE col = ? AND id = ?", (col, doc_id))


# ---------- Claude ----------

def build_messages(body):
    raw = body.get("messages")
    if isinstance(raw, str):
        raw = [{"role": "user", "content": raw}]
    if not isinstance(raw, list) or not raw or len(raw) > 100:
        raise ApiError(400, "bad_request", "No question was sent.")
    messages = []
    for m in raw:
        if not isinstance(m, dict) or m.get("role") not in ("user", "assistant") or not isinstance(m.get("content"), str):
            raise ApiError(400, "bad_request", "Each message needs a role and some text.")
        messages.append({"role": m["role"], "content": m["content"]})
    if messages[-1]["role"] != "user":
        raise ApiError(400, "bad_request", "The last message has to be from the user.")
    images = body.get("images") or []
    if not isinstance(images, list) or len(images) > 5:
        raise ApiError(400, "image_rejected", "Send at most five photos at a time.")
    if images:
        blocks = []
        for im in images:
            media_type = im.get("media_type") if isinstance(im, dict) else None
            data = im.get("data") if isinstance(im, dict) else None
            if media_type not in IMAGE_TYPES or not isinstance(data, str) or not data:
                raise ApiError(400, "image_rejected", "Photos need to be JPEG, PNG, GIF or WebP.")
            try:
                base64.b64decode(data, validate=True)
            except ValueError:
                raise ApiError(400, "image_rejected", "That photo couldn't be read.")
            blocks.append({"type": "image", "source": {"type": "base64", "media_type": media_type, "data": data}})
        last = messages[-1]
        messages[-1] = {"role": "user", "content": blocks + [{"type": "text", "text": last["content"]}]}
    return messages


def map_error(e, model=DEFAULT_MODEL):
    """Turn an exception into (code, http status, plain-English message) for the page."""
    if isinstance(e, ApiError):
        return e.code, e.status, e.message
    try:
        import anthropic
    except ImportError:
        return "error", 500, "Something went wrong on the server."
    if isinstance(e, anthropic.AuthenticationError):
        return "bad_key", 401, "Anthropic didn't accept that API key. Check it and save it again."
    if isinstance(e, anthropic.PermissionDeniedError):
        return "bad_key", 403, "That API key isn't allowed to do this. Check its permissions in the Anthropic Console."
    if isinstance(e, anthropic.NotFoundError):
        return "bad_model", 404, f"The model {model} isn't available to this API key."
    if isinstance(e, anthropic.RateLimitError):
        return "rate_limited", 429, "You've reached your Anthropic rate limit for now. Try again in a minute."
    if isinstance(e, anthropic.BadRequestError):
        msg = (e.message or "").lower()
        if "credit balance" in msg or "billing" in msg:
            return "billing", 402, "Your Anthropic account is out of credit. Add some in the Anthropic Console."
        if "too long" in msg or "too many tokens" in msg:
            return "prompt_too_large", 400, "That's too much text at once."
        if "image" in msg:
            return "image_rejected", 400, "That photo couldn't be used."
        return "bad_request", 400, "Anthropic couldn't use that request."
    if isinstance(e, anthropic.RequestTooLargeError):
        return "prompt_too_large", 413, "That's too much to send at once. Try a smaller photo or less text."
    if isinstance(e, anthropic.APIStatusError):
        if e.status_code == 402 or getattr(e, "type", None) == "billing_error":
            return "billing", 402, "Your Anthropic account is out of credit. Add some in the Anthropic Console."
        if e.status_code >= 500 or e.status_code in (408, 409, 429):
            return "overloaded", 503, "Claude is busy right now. Try again in a minute."
        return "bad_request", 400, "Anthropic couldn't use that request."
    if isinstance(e, anthropic.APIConnectionError):
        return "offline", 502, "Couldn't reach Anthropic. Check your internet connection."
    return "error", 500, "Something went wrong on the server."


# ---------- HTTP ----------

class Handler(BaseHTTPRequestHandler):
    server_version = "HookAndNeedle/1.0"

    # quieter, one-line logs with no request bodies
    def log_message(self, fmt, *args):
        sys.stderr.write("%s  %s\n" % (time.strftime("%H:%M:%S"), fmt % args))

    # --- helpers ---
    def send_json(self, status, obj):
        body = json.dumps(obj).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def send_error_json(self, e):
        code, status, message = map_error(e, self.server.config.model)
        self.send_json(status, {"code": code, "message": message})

    def host_ok(self):
        return (self.headers.get("Host") or "").lower() in self.server.allowed_hosts

    def api_allowed(self):
        """Only the page itself may call the API: same Host, same Origin, and the X-HN header.
        A page on another site can't add a custom header without the browser asking first,
        and this server never says yes to that."""
        if self.headers.get("X-HN") != "1":
            return False
        origin = self.headers.get("Origin")
        return origin is None or origin.lower() in self.server.allowed_origins

    def read_json(self):
        ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if ctype != "application/json":
            raise ApiError(415, "bad_request", "Expected JSON.")
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0:
            raise ApiError(400, "bad_request", "Nothing was sent.")
        if length > MAX_BODY:
            raise ApiError(413, "too_large", "That's too big to send.")
        try:
            body = json.loads(self.rfile.read(length))
        except ValueError:
            raise ApiError(400, "bad_request", "That wasn't valid JSON.")
        if not isinstance(body, dict):
            raise ApiError(400, "bad_request", "Expected a JSON object.")
        return body

    @staticmethod
    def check_col(col):
        if not isinstance(col, str) or not COLLECTION_RE.match(col):
            raise ApiError(400, "invalid_argument", "That isn't a collection path.")
        return col

    @staticmethod
    def check_id(doc_id):
        if not isinstance(doc_id, str) or not DOC_ID_RE.match(doc_id):
            raise ApiError(400, "invalid_argument", "That isn't a valid id.")
        return doc_id

    # --- routing ---
    def dispatch(self, method):
        if not self.host_ok():
            self.send_json(403, {"code": "forbidden", "message": "Open Hook & Needle at http://localhost."})
            return
        url = urlparse(self.path)
        if not url.path.startswith("/api/"):
            if method == "GET":
                self.serve_static(url.path)
            else:
                self.send_json(405, {"code": "bad_request", "message": "Not allowed."})
            return
        if not self.api_allowed():
            self.send_json(403, {"code": "forbidden", "message": "Not allowed."})
            return
        try:
            route = (method, url.path)
            query = parse_qs(url.query)
            if route == ("GET", "/api/health"):
                self.health()
            elif route == ("GET", "/api/db"):
                col = self.check_col((query.get("col") or [""])[0])
                self.send_json(200, {"docs": self.server.store.list(col)})
            elif route == ("PUT", "/api/db/doc"):
                b = self.read_json()
                if not isinstance(b.get("data"), dict):
                    raise ApiError(400, "invalid_argument", "A document must be an object.")
                self.server.store.set(self.check_col(b.get("col")), self.check_id(b.get("id")), b["data"])
                self.send_json(200, {"ok": True})
            elif route == ("PATCH", "/api/db/doc"):
                b = self.read_json()
                if not isinstance(b.get("patch"), dict):
                    raise ApiError(400, "invalid_argument", "A change must be an object.")
                if not self.server.store.update(self.check_col(b.get("col")), self.check_id(b.get("id")), b["patch"]):
                    # same code as claude.ai's storage: the page falls back to set() on it
                    raise ApiError(400, "invalid_argument", "That item doesn't exist yet.")
                self.send_json(200, {"ok": True})
            elif route == ("DELETE", "/api/db/doc"):
                col = self.check_col((query.get("col") or [""])[0])
                doc_id = self.check_id((query.get("id") or [""])[0])
                self.server.store.delete(col, doc_id)
                self.send_json(200, {"ok": True})
            elif route == ("POST", "/api/key"):
                self.save_key(self.read_json())
            elif route == ("POST", "/api/claude"):
                self.claude(self.read_json())
            else:
                self.send_json(404, {"code": "not_found", "message": "Not found."})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:  # every failure goes back to the page as {code, message}
            if not isinstance(e, ApiError):
                self.log_message("error: %s", type(e).__name__)
            try:
                self.send_error_json(e)
            except OSError:
                pass

    def do_GET(self):
        self.dispatch("GET")

    def do_PUT(self):
        self.dispatch("PUT")

    def do_PATCH(self):
        self.dispatch("PATCH")

    def do_DELETE(self):
        self.dispatch("DELETE")

    def do_POST(self):
        self.dispatch("POST")

    def serve_static(self, path):
        entry = STATIC.get(path)
        if not entry:
            self.send_json(404, {"code": "not_found", "message": "Not found."})
            return
        name, ctype = entry
        body = (ROOT / name).read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Security-Policy", "frame-ancestors 'none'")
        self.end_headers()
        self.wfile.write(body)

    # --- API ---
    def health(self):
        cfg = self.server.config
        self.send_json(200, {
            "app": "hook-and-needle",
            "ai": bool(cfg.api_key) and cfg.sdk_ok(),
            "key": bool(cfg.api_key),
            "sdk": cfg.sdk_ok(),
            "model": cfg.model,
        })

    def save_key(self, body):
        key = body.get("key")
        key = key.strip() if isinstance(key, str) else ""
        if not KEY_RE.match(key):
            raise ApiError(400, "bad_key", "That doesn't look like an Anthropic API key. It starts with sk-ant-.")
        save_api_key(key)
        self.server.config.reload()
        self.send_json(200, {"ok": True})

    def write_line(self, obj):
        self.wfile.write((json.dumps(obj) + "\n").encode("utf-8"))
        self.wfile.flush()

    def claude(self, body):
        cfg = self.server.config
        if not cfg.sdk_ok():
            raise ApiError(503, "no_sdk", "The Anthropic library isn't installed. Start the app with start.command.")
        client = cfg.client()
        if client is None:
            raise ApiError(503, "no_key", "Add your Anthropic API key to use Claude.")
        messages = build_messages(body)
        tier = body.get("tier") if body.get("tier") in EFFORT else "default"
        params = {
            "model": cfg.model,
            "max_tokens": MAX_TOKENS,
            "messages": messages,
            "output_config": {"effort": EFFORT[tier]},
            "betas": [FALLBACK_BETA],
            "fallbacks": "default",
        }
        if body.get("json"):
            params["system"] = JSON_SYSTEM

        # Errors before the first byte go back as an HTTP error; after that, as an "error" line.
        started = False
        done = threading.Event()
        try:
            with client.beta.messages.stream(**params) as stream:
                # Claude thinks before it writes, so nothing may be sent to the page for a while. Watch the
                # page's connection meanwhile: if it closes (Stop, or a closed tab), end the request to Anthropic.
                threading.Thread(target=watch_disconnect, args=(self.connection, stream, done), daemon=True).start()
                self.send_response(200)
                self.send_header("Content-Type", "application/x-ndjson; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.end_headers()
                started = True
                for event in stream:
                    if event.type == "content_block_delta" and getattr(event.delta, "type", "") == "text_delta":
                        self.write_line({"t": "text", "text": event.delta.text})
                final = stream.get_final_message()
                self.write_line({"t": "done", "stop_reason": final.stop_reason})
        except (BrokenPipeError, ConnectionResetError):
            return  # the page stopped listening (Stop or a closed tab); leaving the block ends the request
        except Exception as e:
            if not started:
                raise
            code, _status, message = map_error(e, cfg.model)
            try:
                self.write_line({"t": "error", "code": code, "message": message})
            except OSError:
                pass
        finally:
            done.set()


def watch_disconnect(conn, stream, done):
    """Close the Anthropic stream as soon as the browser's connection closes."""
    while not done.is_set():
        try:
            readable, _, _ = select.select([conn], [], [], 0.5)
            if readable and conn.recv(1, socket.MSG_PEEK) == b"":
                break  # the page hung up
            if readable:
                done.wait(0.5)  # unexpected bytes from the page: keep waiting, don't spin
        except (OSError, ValueError):
            break
    if not done.is_set():
        try:
            stream.close()
        except Exception:
            pass


def bind(port):
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.daemon_threads = True
    real_port = server.server_address[1]
    server.allowed_hosts = {f"127.0.0.1:{real_port}", f"localhost:{real_port}"}
    server.allowed_origins = {f"http://127.0.0.1:{real_port}", f"http://localhost:{real_port}"}
    return server


def create_server(port, data_dir, config=None):
    server = bind(port)
    server.config = config or Config()
    server.store = Store(Path(data_dir) / "hook-and-needle.sqlite3")
    return server


def already_running(port):
    try:
        req = urllib.request.Request(f"http://127.0.0.1:{port}/api/health", headers={"X-HN": "1", "Host": f"localhost:{port}"})
        with urllib.request.urlopen(req, timeout=1.5) as r:
            return json.loads(r.read()).get("app") == "hook-and-needle"
    except Exception:
        return False


def main():
    ap = argparse.ArgumentParser(description="Run Hook & Needle on this computer.")
    ap.add_argument("--port", type=int, default=int(os.environ.get("HN_PORT", DEFAULT_PORT)))
    ap.add_argument("--open", action="store_true", help="open the app in your browser")
    ap.add_argument("--data", default=os.environ.get("HN_DATA_DIR", str(ROOT / "data")), help="folder for the board's database")
    args = ap.parse_args()

    ports = range(args.port, args.port + 10)
    for port in ports:
        if already_running(port):  # one copy of the app per board
            url = f"http://localhost:{port}/"
            print(f"Hook & Needle is already running at {url}")
            if args.open:
                webbrowser.open(url)
            return

    server = None
    for port in ports:
        try:
            server = bind(port)
            break
        except OSError:
            continue
    if server is None:
        sys.exit(f"Couldn't find a free port between {args.port} and {args.port + 9}.")
    db_path = Path(args.data) / "hook-and-needle.sqlite3"
    try:
        server.store = Store(db_path)
    except (OSError, sqlite3.Error) as e:
        server.server_close()
        sys.exit(f"Couldn't open the board's database at {db_path}: {e}")
    server.config = Config()

    url = f"http://localhost:{server.server_address[1]}/"
    cfg = server.config
    print("Hook & Needle is running at " + url)
    print("Your board is saved in " + str(db_path))
    if not cfg.sdk_ok():
        print("Claude features are off: the Anthropic library isn't installed (start.command installs it).")
    elif not cfg.api_key:
        print("Claude features are off until you add an API key (the page will ask for it).")
    else:
        print("Claude features are on (model: %s)." % cfg.model)
    print("Leave this window open while you use the app. Press Ctrl+C to stop.")
    if args.open:
        threading.Timer(0.5, webbrowser.open, (url,)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")


if __name__ == "__main__":
    main()
