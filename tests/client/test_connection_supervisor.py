"""The supervisor is the only owner of the tunnel: everything else just leaves it a request.

The real supervisor loop runs here; only ssh is replaced, by the netcat-like
session command of tests/tunnel.py and a stand-in for the ssh master process.
"""

import threading
import time

import pytest

import tunnel
from soulsync import connection
from soulsync.api import ApiError, BridgeApi
from soulsync.config import ClientConfig
from test_connection_resilience import _quietly, backend, wait_until  # noqa: F401  pylint: disable=unused-import

TIMEOUT = ApiError(0, "timed out", "timeout")
UNAUTHORIZED = ApiError(401, "Unauthorized", "http")


class Master:
    """The ssh master process."""

    def __init__(self):
        self.ended = threading.Event()
        self.closed_by = None

    def poll(self):
        return 0 if self.ended.is_set() else None

    def terminate(self):
        self.closed_by = threading.current_thread().name
        self.ended.set()

    def wait(self, _timeout=None):
        return 0


class Connection(connection.Connection):
    """Opens simulated tunnels and records what happens to them."""

    def __init__(self, tmp_path, port):
        self.states = []
        config = ClientConfig(host="first.example", ssh_user="nicotine", ssh_key=str(tmp_path / "key"), ssh_port=22)
        super().__init__(config, on_change=lambda state, _message: self.states.append(state))
        self.command = tunnel.session_command(tmp_path, port)
        self.masters, self.hosts, self.killed_while_opening = [], [], 0
        self.opening_s = 0.0

    def _open_tunnel(self):
        self.hosts.append(self.config.host)
        self._proc = Master()
        self.masters.append(self._proc)
        self._relay = connection.StdioRelay(self.command, max_sessions=4)
        deadline = time.monotonic() + self.opening_s
        while time.monotonic() < deadline:
            self._pause(0.02)
            if self._proc.poll() is not None:
                self.killed_while_opening += 1
                raise RuntimeError("SSH connection closed")
        base = f"http://127.0.0.1:{self._relay.port}"
        self._ask(BridgeApi(base, None).ping)
        return base

    def _authenticate(self, base):
        return BridgeApi(base, "token")


@pytest.fixture
def conn(tmp_path, backend, monkeypatch):  # noqa: F811
    monkeypatch.setattr(connection, "HEALTH_TIMEOUT", 1)
    conn = Connection(tmp_path, backend.server_address[1])
    conn.start()
    assert wait_until(lambda: conn.connected)
    yield conn
    conn.stop()


def slow(conn, seconds, timeout=20):
    """A request in flight, in its own thread; its error is kept."""
    api, errors = conn.api, []

    def run():
        try:
            api.request("GET", f"/slow?seconds={seconds}", timeout=timeout)
        except ApiError as error:
            errors.append(error)
            conn.request_failed(api, error)
    thread = threading.Thread(target=run)
    thread.start()
    return thread, errors


def checked(conn):
    """Wait until the supervisor has dealt with every requested check."""
    return wait_until(lambda: not conn._check.is_set())  # pylint: disable=protected-access


# Checks #

def test_a_slow_request_never_closes_the_tunnel(conn):
    other, other_errors = slow(conn, 2.5)
    thread, errors = slow(conn, 2, timeout=0.3)
    thread.join(5)
    assert errors[0].kind == "timeout"
    assert checked(conn)
    other.join(10)
    assert not other_errors, "the other request in flight is not disturbed"
    assert len(conn.masters) == 1 and conn.connected


def test_a_busy_tunnel_is_not_treated_as_broken(conn, monkeypatch):
    threads = [slow(conn, 5)[0] for _ in range(4)]
    assert wait_until(lambda: conn._relay.active_sessions == 4)  # pylint: disable=protected-access
    conn.request_failed(conn.api, TIMEOUT)
    assert checked(conn)
    assert len(conn.masters) == 1 and conn.connected
    for thread in threads:
        thread.join(15)
    monkeypatch.setattr(connection, "HEALTH_TIMEOUT", 8)      # the ping can be answered now: allow a slow machine time
    conn.request_failed(conn.api, TIMEOUT)
    assert wait_until(lambda: not conn._check.is_set(), 20)  # pylint: disable=protected-access
    assert len(conn.masters) == 1


@pytest.mark.parametrize("leaves", ["it gave up", "a session became free"])
def test_a_busy_check_does_not_depend_on_when_its_ping_leaves_the_queue(conn, monkeypatch, leaves):
    """The race behind a rare failure of the test above: the ping left the queue just before the queue was read."""
    monkeypatch.setattr(connection, "HEALTH_TIMEOUT", 0.2)
    relay, real, failed = conn._relay, BridgeApi.ping, []  # pylint: disable=protected-access

    def ping(self, timeout=5):
        try:
            return real(self, timeout=timeout)
        except ApiError:
            failed.append(1)
            if leaves == "a session became free" and len(failed) == connection.HEALTH_ATTEMPTS:
                next(iter(relay._procs)).kill()  # pylint: disable=protected-access
            assert wait_until(lambda: relay.waiting == 0, 5)
            raise
    for _ in range(4):
        slow(conn, 20)
    assert wait_until(lambda: relay.active_sessions == 4)
    monkeypatch.setattr(BridgeApi, "ping", ping)
    conn.request_failed(conn.api, TIMEOUT)
    assert checked(conn) and len(failed) == connection.HEALTH_ATTEMPTS
    assert len(conn.masters) == 1 and conn.connected


def test_a_dead_tunnel_is_rebuilt_once_for_many_failures(conn):
    api = conn.api
    conn._relay.close()  # pylint: disable=protected-access
    for _ in range(20):
        threading.Thread(target=conn.request_failed, args=(api, TIMEOUT)).start()
    assert wait_until(lambda: len(conn.masters) == 2 and conn.connected)
    time.sleep(1.5)
    assert len(conn.masters) == 2, "one new tunnel, however many requests failed"
    assert conn.api.ping()["app"] == "soulsync-bridge"


def test_an_ended_ssh_process_is_noticed_without_any_request(conn, monkeypatch):
    conn.masters[0].ended.set()
    assert wait_until(lambda: connection.ERROR in conn.states, 2)
    assert wait_until(lambda: conn.connected and len(conn.masters) == 2, 5)


def test_only_one_check_runs_at_a_time(conn, monkeypatch):
    running, most, calls = [], [], []
    real = BridgeApi.ping

    def ping(self, timeout=5):
        running.append(1)
        calls.append(1)
        most.append(len(running))
        time.sleep(0.4)
        running.pop()
        return real(self, timeout=timeout)
    monkeypatch.setattr(BridgeApi, "ping", ping)
    for _ in range(10):
        conn.request_failed(conn.api, TIMEOUT)
        time.sleep(0.05)
    assert checked(conn)
    assert max(most) == 1 and len(calls) <= 2 and len(conn.masters) == 1


# Competing requests #

def stall_pings(monkeypatch, conn):
    """Pings through the first tunnel hang until it closes and then fail; later tunnels answer."""
    first, real = conn._relay, BridgeApi.ping  # pylint: disable=protected-access
    started = threading.Event()

    def ping(self, timeout=5):
        if self.base_url.endswith(f":{first.port}"):
            started.set()
            first._closed.wait(timeout)  # pylint: disable=protected-access
            time.sleep(0.3)              # the failure arrives late, while the next tunnel is being opened
            raise ApiError(0, "interrupted", "connection")
        return real(self, timeout=timeout)
    monkeypatch.setattr(BridgeApi, "ping", ping)
    return started


@pytest.mark.parametrize("trigger", ["401", "settings"])
def test_a_late_check_result_never_destroys_the_new_connection(conn, monkeypatch, trigger):
    """The race found in review: check running, reconnect starts, the old check fails, the NEW tunnel was killed."""
    monkeypatch.setattr(connection, "HEALTH_TIMEOUT", 8)
    started = stall_pings(monkeypatch, conn)
    conn.opening_s = 2.0
    conn.request_failed(conn.api, TIMEOUT)
    assert started.wait(5)
    if trigger == "401":
        conn.request_failed(conn.api, UNAUTHORIZED)
    else:
        conn.config.host = "second.example"
        conn.reconnect()
    assert wait_until(lambda: len(conn.masters) == 2 and conn.connected, 10)
    time.sleep(1.5)
    assert len(conn.masters) == 2 and conn.killed_while_opening == 0
    assert not conn.masters[1].ended.is_set()
    if trigger == "settings":
        assert conn.hosts == ["first.example", "second.example"]


def test_failures_of_an_earlier_connection_are_ignored(conn):
    old = conn.api
    conn.reconnect()
    assert wait_until(lambda: len(conn.masters) == 2 and conn.connected)
    conn.request_failed(old, UNAUTHORIZED)
    conn.request_failed(old, TIMEOUT)
    time.sleep(1)
    assert len(conn.masters) == 2


def test_failures_while_reconnecting_do_not_restart_the_attempt(conn):
    old = conn.api
    conn.opening_s = 1.0
    conn.reconnect()
    assert wait_until(lambda: len(conn.masters) == 2)
    for error in (TIMEOUT, UNAUTHORIZED):
        conn.request_failed(old, error)
        conn.request_failed(conn.api, error)
    assert wait_until(lambda: conn.connected)
    time.sleep(0.6)
    assert len(conn.masters) == 2


def test_settings_changed_while_connecting_are_used_at_once(conn):
    conn.opening_s = 30
    conn.reconnect()
    assert wait_until(lambda: len(conn.masters) == 2)
    conn.opening_s = 0
    conn.config.host = "second.example"
    started = time.monotonic()
    conn.reconnect()
    assert wait_until(lambda: conn.connected, 5) and time.monotonic() - started < 3
    assert conn.hosts[-1] == "second.example" and len(conn.masters) == 3


def test_requests_in_flight_end_when_the_user_reconnects(conn):
    thread, errors = slow(conn, 20)
    assert wait_until(lambda: conn._relay.active_sessions == 1)  # pylint: disable=protected-access
    conn.reconnect()
    thread.join(5)
    assert not thread.is_alive() and errors[0].kind == "connection"
    assert wait_until(lambda: conn.connected and len(conn.masters) == 2)
    time.sleep(0.6)
    assert len(conn.masters) == 2, "the interrupted request doesn't cause another reconnect"


# Shutdown #

@pytest.mark.parametrize("moment", ["connected", "connecting", "checking"])
def test_stop_cleans_up_quickly(conn, monkeypatch, moment):
    if moment == "connecting":
        conn.opening_s = 30
        conn.reconnect()
        assert wait_until(lambda: len(conn.masters) == 2)
    if moment == "checking":
        monkeypatch.setattr(connection, "HEALTH_TIMEOUT", 8)
        started = stall_pings(monkeypatch, conn)
        conn.request_failed(conn.api, TIMEOUT)
        assert started.wait(5)
    started = time.monotonic()
    conn.stop()
    assert time.monotonic() - started < 2
    assert all(master.ended.is_set() for master in conn.masters)
    assert not conn._thread.is_alive() and conn.state == connection.DISCONNECTED  # pylint: disable=protected-access


def test_stop_never_hangs_the_app(conn, monkeypatch):
    stuck = threading.Event()
    monkeypatch.setattr(conn, "_kill_tunnel", lambda: stuck.wait(20))
    started = time.monotonic()
    conn.stop(timeout=0.5)
    assert time.monotonic() - started < 2
    stuck.set()


def test_only_the_supervisor_closes_tunnels(conn):
    api = conn.api
    conn._relay.close()  # pylint: disable=protected-access
    conn.request_failed(api, TIMEOUT)
    assert wait_until(lambda: len(conn.masters) == 2 and conn.connected)
    conn.reconnect()
    assert wait_until(lambda: len(conn.masters) == 3 and conn.connected)
    conn.stop()
    assert {master.closed_by for master in conn.masters} == {"SoulSyncConnection"}
