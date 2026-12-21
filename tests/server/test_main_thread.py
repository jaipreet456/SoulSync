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
