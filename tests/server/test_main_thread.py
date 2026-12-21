"""Work for Nicotine+'s main thread: "timed out, nothing was done" must stay true afterwards."""

import threading

import pytest

from ssbridge.util import MainThreadCaller


def call_from_api_thread(caller, func, timeout):
    outcome = {}

    def run():
        try:
            outcome["result"] = caller.call(func, timeout=timeout)
        except TimeoutError as error:
            outcome["error"] = str(error)
    thread = threading.Thread(target=run)
    thread.start()
    return thread, outcome


def test_work_that_timed_out_before_it_started_never_runs():
    queued, done = [], []
    thread, outcome = call_from_api_thread(MainThreadCaller(queued.append), lambda: done.append(1), 0.1)
    thread.join(5)
    assert "nothing was done" in outcome["error"]
    queued[0]()                         # the main thread gets to it at last
    assert done == []


def test_work_already_running_is_reported_as_such_and_finishes():
    release, done = threading.Event(), []

    def work():
        release.wait(5)
        done.append(1)
    main = []
    caller = MainThreadCaller(lambda runner: main.append(threading.Thread(target=runner)) or main[0].start())
    thread, outcome = call_from_api_thread(caller, work, 0.1)
    thread.join(5)
    assert "still working" in outcome["error"] and not done
    release.set()
    main[0].join(5)
    assert done == [1]


@pytest.mark.parametrize("value", [3, None])
def test_results_are_returned(value):
    thread, outcome = call_from_api_thread(MainThreadCaller(lambda runner: runner()), lambda: value, 5)
    thread.join(5)
    assert outcome == {"result": value}


# Replies nobody waits for, and real errors #

def request_through_api(handler):
    """One GET through the real API server; returns (status, bridge log lines)."""
    import socket

    from ssbridge import api
    lines = []
    router = api.Router()
    router.add("GET", "/api/x", handler, auth=False)
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    server = api.ApiServer(router, "t" * 40, port=port)
    original = api.log, api.log_exception
    api.log = lambda text, *args, **_kw: lines.append(text % args)
    api.log_exception = lambda text: lines.append(f"ERROR {text}")
    server.start()
    try:
        with socket.create_connection(("127.0.0.1", port)) as conn:
            conn.sendall(b"GET /api/x HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n")
            status = int(conn.recv(4096).split()[1])
    finally:
        server.stop()
        api.log, api.log_exception = original
    return status, lines


def test_a_broken_pipe_inside_a_handler_is_an_error_of_the_bridge():
    """E.g. a helper program that died: not to be mistaken for the app having gone away."""
    def handler(**_):
        raise BrokenPipeError("ffprobe")
    status, lines = request_through_api(handler)
    assert status == 500
    assert "ERROR API GET /api/x" in lines and not any("no longer waiting" in line for line in lines)
