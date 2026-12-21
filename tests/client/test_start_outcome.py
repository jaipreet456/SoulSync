"""A lost reply is never taken as proof that a download did or didn't start: the server's state decides."""

import pytest

from soulsync import jobcontrol
from soulsync.api import ApiError
from test_connection_resilience import Clock

TIMEOUT = ApiError(0, "timed out", "timeout")
BROKEN = ApiError(0, "interrupted", "connection")


class Server:
    """What the app sees of the bridge: replies to a start (possibly lost) and the actual state."""

    def __init__(self, reply=None, states=(), before=(), after=()):
        self.reply, self.states = reply, list(states)
        self.listings = [list(before), *[list(records) for records in after]]
        self.starts = 0

    def _start(self):
        self.starts += 1
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply

    def job_confirm(self, _job_id, accept_incomplete=False):
        return self._start()

    def create_downloads(self, _items):
        return self._start()

    def job_review(self, job_id):
        state = self.states.pop(0) if len(self.states) > 1 else self.states[0]
        if isinstance(state, Exception):
            raise state
        return {"job": {"id": job_id, "status": state}}

    def downloads(self, limit=1000):
        records = self.listings.pop(0) if len(self.listings) > 1 else self.listings[0]
        return {"downloads": records[:limit]}


def confirm(server):
    clock = Clock()
    return jobcontrol.confirm_download(lambda: server, 3, sleep=clock.sleep, clock=clock)


def start(server, items):
    clock = Clock()
    return jobcontrol.start_downloads(lambda: server, items, sleep=clock.sleep, clock=clock)


@pytest.mark.parametrize("lost", [TIMEOUT, BROKEN, ApiError(503, "busy", "http"), ApiError(500, "error", "http")])
def test_a_playlist_that_started_although_the_reply_was_lost_is_reported_as_started(lost):
    server = Server(lost, states=["review", BROKEN, "running"])
    assert confirm(server)["job"]["status"] == "running"
    assert server.starts == 1, "a start is never repeated"


def test_a_playlist_still_in_review_is_reported_as_not_started():
    server = Server(TIMEOUT, states=["review"])
    with pytest.raises(jobcontrol.StartNotConfirmed) as caught:
        confirm(server)
    assert "nothing of it is downloading" in str(caught.value)


def test_without_an_answer_the_app_says_it_may_have_started():
    with pytest.raises(jobcontrol.StartNotConfirmed) as caught:
        confirm(Server(BROKEN, states=[BROKEN]))
    assert "may have started" in str(caught.value)


def test_a_refusal_is_final_and_the_state_is_not_needed():
    with pytest.raises(ApiError) as caught:
        confirm(Server(ApiError(409, "The reserve would be broken", "http")))
    assert caught.value.status == 409


def test_nothing_is_sent_while_not_connected():
    with pytest.raises(ApiError) as caught:
        jobcontrol.confirm_download(lambda: None, 3)
    assert "nothing was sent" in str(caught.value)


FILES = [{"user": "a", "path": "x.flac"}, {"user": "b", "path": "y.flac"}]


def record(number, item, origin="manual"):
    return {"id": number, "origin": origin, **item}


def test_manual_downloads_are_found_in_the_servers_list_after_a_lost_reply():
    old = record(7, FILES[0])                      # the same file, downloaded some time ago
    server = Server(TIMEOUT, before=[old], after=[[old], [record(9, FILES[1]), record(8, FILES[0]), old]])
    answer = start(server, FILES)
    assert {item["id"] for item in answer["created"]} == {8, 9} and not answer["errors"]
    assert server.starts == 1, "asking again would queue the files twice"


def test_manual_downloads_partly_queued_are_reported_file_by_file():
    server = Server(BROKEN, after=[[record(1, FILES[0])]])
    answer = start(server, FILES)
    assert len(answer["created"]) == 1 and [error["path"] for error in answer["errors"]] == ["y.flac"]


def test_an_old_or_playlist_download_of_the_same_file_does_not_count():
    old = record(7, FILES[0])
    server = Server(TIMEOUT, before=[old], after=[[record(8, FILES[0], "playlist"), old]])
    with pytest.raises(jobcontrol.StartNotConfirmed) as caught:
        start(server, FILES[:1])
    assert "shows none of these files" in str(caught.value)
