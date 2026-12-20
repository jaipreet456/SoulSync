"""Private JSON API, bound to 127.0.0.1 only and protected by a bearer token.

The desktop client reaches it through an SSH tunnel.  Never bind this to a
LAN / Tailscale interface.
"""

import hmac
import json
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from .util import log, log_exception

MAX_BODY = 8 * 1024 * 1024
SLOW_REQUEST_S = 5.0          # requests taking longer are logged (one line)
API_VERSION = 4


class ApiError(Exception):

    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


class Router:

    def __init__(self):
        self.routes = []

    def add(self, method, pattern, handler, auth=True):
        self.routes.append((method, re.compile(f"^{pattern}$"), handler, auth))

    def resolve(self, method, path):
        allowed = False
        for route_method, regex, handler, auth in self.routes:
            match = regex.match(path)
            if match:
                if route_method == method:
                    return handler, match.groupdict(), auth
                allowed = True
        if allowed:
            raise ApiError(405, "Method not allowed")
        raise ApiError(404, "Not found")


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class ApiServer:

    def __init__(self, router, token, host="127.0.0.1", port=47800):
        if host not in ("127.0.0.1", "::1", "localhost"):
            raise ValueError("The SoulSync API may only listen on localhost")
        self.router = router
        self.token = token
        self.host = host
        self.port = port
        self._server = None
        self._thread = None

    def start(self):
        handler = self._make_handler()
        self._server = _Server((self.host, self.port), handler)
        self._thread = threading.Thread(target=self._server.serve_forever, name="SoulSyncAPI", daemon=True)
        self._thread.start()
        log("API listening on %s:%s", self.host, self.port, to_nicotine=True)

    def stop(self):
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None

    def _make_handler(self):
        router = self.router
        token = self.token

        class Handler(BaseHTTPRequestHandler):
            server_version = "SoulSyncBridge/1"
            protocol_version = "HTTP/1.1"

            def log_message(self, format, *args):  # pylint: disable=redefined-builtin
                return  # quiet

            def _send(self, status, payload):
                body = json.dumps(payload, default=str).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)

            def _authorized(self):
                header = self.headers.get("Authorization", "")
                if not header.startswith("Bearer "):
                    return False
                return hmac.compare_digest(header[7:].strip().encode(), token.encode())

            def _body(self):
                length = int(self.headers.get("Content-Length") or 0)
                if length > MAX_BODY:
                    raise ApiError(413, "Request too large")
                if not length:
                    return {}
                raw = self.rfile.read(length)
                try:
                    return json.loads(raw.decode("utf-8"))
                except ValueError as error:
                    raise ApiError(400, "Invalid JSON") from error

            def _handle(self, method):
                started = time.monotonic()
                try:
                    self._dispatch(method)
                except (BrokenPipeError, ConnectionResetError):
                    # The app stopped waiting (its time limit, or the connection dropped).  Whatever the request
                    # changed has been done; only the reply is lost.  Not an error of the bridge.
                    self.close_connection = True
                    log("API %s %s: the app was no longer waiting for the reply (after %.1f s)",
                        method, urlparse(self.path).path, time.monotonic() - started)
                    return
                elapsed = time.monotonic() - started
                if elapsed >= SLOW_REQUEST_S:
                    log("API %s %s took %.1f s", method, urlparse(self.path).path, elapsed)

            def _dispatch(self, method):
                try:
                    parsed = urlparse(self.path)
                    handler, params, auth = router.resolve(method, parsed.path)
                    if auth and not self._authorized():
                        raise ApiError(401, "Unauthorized")
                    query = {key: values[-1] for key, values in parse_qs(parsed.query).items()}
                    body = self._body() if method in ("POST", "PUT") else {}
                    result = handler(params=params, query=query, body=body)
                    self._send(200, result if result is not None else {"ok": True})
                except ApiError as error:
                    self._send(error.status, {"error": error.message})
                except (ValueError, KeyError) as error:
                    self._send(400, {"error": str(error).strip("'\"")})
                except TimeoutError as error:
                    self._send(503, {"error": str(error)})
                except (BrokenPipeError, ConnectionResetError):
                    raise
                except Exception as error:  # pylint: disable=broad-except
                    log_exception(f"API {method} {urlparse(self.path).path}")
                    self._send(500, {"error": f"Internal error: {error}"})

            def do_GET(self):  # pylint: disable=invalid-name
                self._handle("GET")

            def do_POST(self):  # pylint: disable=invalid-name
                self._handle("POST")

            def do_PUT(self):  # pylint: disable=invalid-name
                self._handle("PUT")

            def do_DELETE(self):  # pylint: disable=invalid-name
                self._handle("DELETE")

        return Handler
