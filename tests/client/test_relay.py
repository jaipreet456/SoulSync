"""The client's stdio relay (used with the forced-command SSH key) without a real SSH server."""

import http.server
import json
import os
import sys
import textwrap
import threading

import pytest

from soulsync import connection
from soulsync.api import BridgeApi
from soulsync.config import ClientConfig

# Behaves like OpenBSD "nc -N HOST PORT" as measured on the server: half-closes on stdin EOF and
# keeps stdout open after the network side closes until stdin is closed too.
FAKE_NC = textwrap.dedent('''
    import os, socket, sys, threading
    s = socket.create_connection((sys.argv[1], int(sys.argv[2])))
    done = threading.Event()
    def up():
        while (b := os.read(0, 65536)):
            s.sendall(b)
        s.shutdown(socket.SHUT_WR)
        done.set()
    threading.Thread(target=up, daemon=True).start()
    while (b := s.recv(65536)):
        os.write(1, b)
    done.wait()
''')


class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        body = json.dumps({"app": "soulsync-bridge", "path": self.path, "pad": "x" * 200_000}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@pytest.fixture
def backend():
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server.server_address[1]
    server.shutdown()


def test_relay_carries_http_and_cleans_up(tmp_path, backend):
    script = tmp_path / "fake_nc.py"
    script.write_text(FAKE_NC)
    relay = connection.StdioRelay([sys.executable, str(script), "127.0.0.1", str(backend)])
    try:
        api = BridgeApi(f"http://127.0.0.1:{relay.port}", None)
        results, errors = [], []

        def worker():
            try:
                for _ in range(4):
                    results.append(api.request("GET", "/api/ping", auth=False)["path"])
            except Exception as error:  # pylint: disable=broad-except
                errors.append(error)

        threads = [threading.Thread(target=worker) for _ in range(5)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)
        assert not errors and results == ["/api/ping"] * 20
        for _ in range(50):          # every relay process exits once its request is done
            with relay._lock:        # pylint: disable=protected-access
                if not relay._procs:  # pylint: disable=protected-access
                    break
            threading.Event().wait(0.1)
        assert not relay._procs  # pylint: disable=protected-access
    finally:
        relay.close()


def test_ssh_commands_never_request_forwarding(tmp_path, monkeypatch):
    key = tmp_path / "key"
    key.write_text("x")
    config = ClientConfig(host="server.example", ssh_user="nicotine", ssh_key=str(key), ssh_port=22)
    conn = connection.Connection(config)
    monkeypatch.setattr(connection.shutil, "which", lambda name: "/usr/bin/ssh")
    base = conn._ssh_base("-o", "ControlMaster=no")  # pylint: disable=protected-access
    assert base[-1] == "nicotine@server.example"
    joined = " ".join(base)
    assert "-L" not in base and "-R" not in base and "-D" not in base
    assert "ClearAllForwardings=yes" in joined and "StrictHostKeyChecking=yes" in joined
    assert "IdentitiesOnly=yes" in joined and "BatchMode=yes" in joined
    conn.stop()
    assert conn._control_dir is None  # pylint: disable=protected-access
