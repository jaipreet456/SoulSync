"""One slow or broken request must never take the whole connection down.

The relay runs a netcat-like script per request (tests/tunnel.py), just like
one ``ssh … connect`` session per request in the real app.
"""

import http.server
import json
import threading
import time
import urllib.parse

import pytest

import tunnel
from soulsync import connection, jobcontrol
from soulsync.api import ApiError, BridgeApi
from soulsync.config import ClientConfig


class Backend(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self):
        super().__init__(("127.0.0.1", 0), Handler)
        self.active = 0
        self.most_active = 0
        self.finished = []
        self.lock = threading.Lock()


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self):  # noqa: N802
        url = urllib.parse.urlparse(self.path)
        seconds = float(urllib.parse.parse_qs(url.query).get("seconds", ["0"])[0])
        server = self.server
        with server.lock:
            server.active += 1
            server.most_active = max(server.most_active, server.active)
        try:
            time.sleep(seconds)
            body = json.dumps({"app": "soulsync-bridge", "path": url.path}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            with server.lock:
                server.active -= 1
                server.finished.append((url.path, time.monotonic()))

    def log_message(self, *args):
        pass


@pytest.fixture
def backend():
    server = Backend()
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server
    server.shutdown()


@pytest.fixture
def relay(tmp_path, backend):
    relay = connection.StdioRelay(tunnel.session_command(tmp_path, backend.server_address[1]), max_sessions=4)
    yield relay
    relay.close()


def wait_until(condition, seconds=10.0):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.05)
    return condition()


def api_for(relay, timeout=20):
    return BridgeApi(f"http://127.0.0.1:{relay.port}", None, timeout=timeout)


# Errors say what happened #

def test_a_slow_request_is_a_timeout_not_a_broken_connection(relay):
    with pytest.raises(ApiError) as caught:
        api_for(relay, timeout=0.5).request("GET", "/slow?seconds=3", auth=False)
    assert caught.value.kind == "timeout" and caught.value.is_timeout and caught.value.status == 0
    assert "didn't answer within 0.5 s" in str(caught.value)


def test_a_closed_tunnel_is_a_connection_problem(relay):
    port = relay.port
    relay.close()
    with pytest.raises(ApiError) as caught:
        BridgeApi(f"http://127.0.0.1:{port}", None, timeout=5).ping()
    assert caught.value.kind == "connection" and caught.value.is_connection


def test_a_tunnel_dropping_mid_request_is_a_connection_problem(relay):
    errors = []

    def slow():
        try:
            api_for(relay).request("GET", "/slow?seconds=5", auth=False)
        except ApiError as error:
            errors.append(error)

    worker = threading.Thread(target=slow)
    worker.start()
    assert wait_until(lambda: relay.active_sessions == 1)
    relay.close()                       # what a reconnect does to the old tunnel
    worker.join(10)
    assert errors and errors[0].kind == "connection"


# Concurrency and slow requests #

def test_a_timed_out_request_does_not_disturb_other_requests(relay, backend):
    outcomes = {}

    def slow():
        try:
            api_for(relay, timeout=1).request("GET", "/slow?seconds=6", auth=False)
        except ApiError as error:
            outcomes["slow"] = error

    worker = threading.Thread(target=slow)
    worker.start()
    fast = api_for(relay, timeout=5)
    answers = [fast.request("GET", "/fast", auth=False)["path"] for _ in range(10)]
    worker.join(10)
    assert answers == ["/fast"] * 10
    assert outcomes["slow"].kind == "timeout"
    # More requests keep working after the timeout, on the same tunnel
    assert fast.request("GET", "/after", auth=False)["path"] == "/after"


def test_session_of_an_abandoned_request_ends_without_waiting_for_the_server(relay, backend):
    with pytest.raises(ApiError):
        api_for(relay, timeout=0.5).request("GET", "/slow?seconds=8", auth=False)
    started = time.monotonic()
    # The SSH session ends shortly after the app gave up (grace period), long before the server answers
    assert wait_until(lambda: relay.active_sessions == 0, connection.ORPHAN_GRACE_S + 5)
    assert time.monotonic() - started < connection.ORPHAN_GRACE_S + 5
    assert not any(path == "/slow" for path, _ in backend.finished)


def test_many_concurrent_requests_queue_instead_of_failing(relay, backend):
    results, errors = [], []

    def worker():
        try:
            results.append(api_for(relay, timeout=30).request("GET", "/slow?seconds=0.3", auth=False)["path"])
        except ApiError as error:
            errors.append(error)

    threads = [threading.Thread(target=worker) for _ in range(16)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)
    assert not errors and results == ["/slow"] * 16
    assert backend.most_active <= 4, "never more concurrent sessions than the cap"
    assert wait_until(lambda: relay.active_sessions == 0)


def test_a_request_abandoned_in_the_queue_is_never_sent(relay, backend):
    """The app was told "timed out" before the request left the laptop, so it must not run later."""
    busy = [threading.Thread(target=_quietly, args=(api_for(relay).request, "GET", "/slow?seconds=2.5"),
                             kwargs={"auth": False}) for _ in range(4)]
    for thread in busy:
        thread.start()
    assert wait_until(lambda: relay.active_sessions == 4)
    with pytest.raises(ApiError) as caught:
        api_for(relay, timeout=0.5).request("GET", "/abandoned", auth=False)
    assert caught.value.kind == "timeout"
    assert wait_until(lambda: relay.waiting == 0, 1.5), "it leaves the queue although every session is busy"
    for thread in busy:
        thread.join(15)
    assert api_for(relay).request("GET", "/after", auth=False)["path"] == "/after"
    paths = [path for path, _ in backend.finished]
    assert "/abandoned" not in paths and paths.count("/slow") == 4


def test_closing_the_relay_leaves_no_processes(relay):
    threads = [threading.Thread(target=lambda: _quietly(api_for(relay).request, "GET", "/slow?seconds=5",
                                                       auth=False)) for _ in range(6)]
    for thread in threads:
        thread.start()
    assert wait_until(lambda: relay.active_sessions == 4)
    procs = list(relay._procs)  # pylint: disable=protected-access
    relay.close()
    for thread in threads:
        thread.join(15)
    for proc in procs:                 # wait(), not poll(): the relay's own thread may be reaping it right now
        assert proc.wait(timeout=5) is not None
    assert wait_until(lambda: relay.active_sessions == 0)


def _quietly(func, *args, **kwargs):
    try:
        func(*args, **kwargs)
    except ApiError:
        pass


# Health check: reconnect only when the connection really is unhealthy #

@pytest.fixture
def conn(tmp_path, relay):
    config = ClientConfig(host="server.example", ssh_user="nicotine", ssh_key=str(tmp_path / "key"), ssh_port=22)
    conn = connection.Connection(config)
    conn.api = BridgeApi(f"http://127.0.0.1:{relay.port}", "token")
    conn.state = connection.CONNECTED
    conn.reconnects = 0

    def reconnect():
        conn.reconnects += 1
    conn.reconnect = reconnect
    yield conn
    conn._stop.set()  # pylint: disable=protected-access


def check(conn):
    box = {}
    done = threading.Event()
    conn.check_health(lambda healthy: (box.update(healthy=healthy), done.set()))
    assert done.wait(30)
    return box["healthy"]


def test_healthy_connection_is_kept_after_a_timeout(conn, relay):
    with pytest.raises(ApiError):
        api_for(relay, timeout=0.3).request("GET", "/slow?seconds=2", auth=False)
    assert check(conn) is True
    assert conn.reconnects == 0 and conn.state == connection.CONNECTED


def test_dead_connection_is_rebuilt(conn, relay):
    relay.close()
    assert check(conn) is False
    assert conn.reconnects == 1
    assert conn.state == connection.ERROR and "reconnecting" in conn.message


def test_one_health_check_at_a_time(conn, relay, monkeypatch):
    calls = []
    real_ping = BridgeApi.ping

    def slow_ping(self, timeout=5):
        calls.append(1)
        time.sleep(0.5)
        return real_ping(self, timeout=timeout)
    monkeypatch.setattr(BridgeApi, "ping", slow_ping)
    results = []
    for _ in range(5):
        conn.check_health(results.append)
    assert wait_until(lambda: len(results) == 5)
    assert results.count(None) == 4 and results.count(True) == 1
    assert len(calls) == 1 and conn.reconnects == 0


def test_a_busy_tunnel_is_not_torn_down(conn, relay, monkeypatch):
    """Every session busy with slow requests: the ping has to wait, but that is no reason to reconnect."""
    monkeypatch.setattr(connection, "HEALTH_TIMEOUT", 1)
    conn._relay = relay  # pylint: disable=protected-access
    threads = [threading.Thread(target=lambda: _quietly(api_for(relay).request, "GET", "/slow?seconds=6",
                                                       auth=False)) for _ in range(4)]
    for thread in threads:
        thread.start()
    assert wait_until(lambda: relay.active_sessions == 4)
    assert check(conn) is None
    assert conn.reconnects == 0 and conn.state == connection.CONNECTED
    for thread in threads:
        thread.join(15)
    assert check(conn) is True               # and it answers again once the slow requests are done


def test_no_health_check_while_reconnecting(conn):
    conn.state = connection.CONNECTING
    results = []
    conn.check_health(results.append)
    assert results == [None] and conn.reconnects == 0


# Cancel: only reported once the server confirms it #

class FakeApi:
    def __init__(self, answers):
        self.answers = list(answers)
        self.calls = 0

    def job_action(self, job_id, action):
        assert action == "cancel"
        self.calls += 1
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


CONFIRMED = {"id": 3, "status": "cancelled", "cancel": {"status": "cancelled", "searching": 0, "downloading": 0,
                                                       "unfinished_tracks": 0, "complete": True}}


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


def run_cancel(get_api, timeout=120):
    clock, progress = Clock(), []
    answer = jobcontrol.confirm_cancel(get_api, 3, timeout=timeout, on_progress=progress.append,
                                       sleep=clock.sleep, clock=clock)
    return answer, progress, clock


def test_cancel_is_retried_after_a_lost_reply():
    api = FakeApi([ApiError(0, "timed out", "timeout"), ApiError(0, "Remote end closed connection", "connection"),
                   CONFIRMED])
    answer, progress, _clock = run_cancel(lambda: api)
    assert answer["cancel"]["complete"] and api.calls == 3
    assert any("asking again" in text for text in progress)


def test_cancel_waits_through_a_reconnect():
    api = FakeApi([CONFIRMED])
    states = iter([None, None, None, api])
    answer, progress, _clock = run_cancel(lambda: next(states))
    assert answer is CONFIRMED and api.calls == 1
    assert progress.count("Waiting for the connection to the server…") == 3


def test_cancel_waits_until_transfers_have_stopped():
    busy = {"id": 3, "status": "cancelled", "cancel": {"status": "cancelled", "searching": 0, "downloading": 1,
                                                       "unfinished_tracks": 0, "complete": False}}
    api = FakeApi([busy, busy, CONFIRMED])
    answer, progress, _clock = run_cancel(lambda: api)
    assert answer is CONFIRMED and api.calls == 3
    assert "Stopping: 1 transfer(s) still active…" in progress


def test_cancel_is_never_reported_without_confirmation():
    api = FakeApi([ApiError(0, "timed out", "timeout")] * 100)
    with pytest.raises(jobcontrol.CancelNotConfirmed) as caught:
        run_cancel(lambda: api, timeout=20)
    assert "may still be running" in str(caught.value) and "timed out" in str(caught.value)


def test_cancel_of_a_job_that_no_longer_exists_is_confirmed():
    api = FakeApi([ApiError(404, "Job not found", "http")])
    answer, _progress, _clock = run_cancel(lambda: api)
    assert answer["deleted"] and answer["cancel"]["complete"]
    assert "no longer exists" in jobcontrol.confirmed_text(answer)


def test_cancel_retries_when_nicotine_is_busy_but_not_on_real_errors():
    api = FakeApi([ApiError(503, "Nicotine+ main thread did not respond in time", "http"), CONFIRMED])
    assert run_cancel(lambda: api)[0] is CONFIRMED
    api = FakeApi([ApiError(400, "Unauthorized action", "http")])
    with pytest.raises(ApiError):
        run_cancel(lambda: api)


def test_cancel_with_an_older_bridge_uses_the_job_status():
    api = FakeApi([{"id": 3, "status": "cancelled"}])
    assert run_cancel(lambda: api)[0]["status"] == "cancelled"
