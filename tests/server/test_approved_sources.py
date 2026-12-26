"""A playlist downloads only from the sources that were listed when the user confirmed it (ssbridge/sources.py)."""

import pytest

from fakes import search_response
from pynicotine.transfers import TransferStatus
from ssbridge import downloads as dl
from test_resilience import GB, MB, NEW_SONGS, answer, big, create, searching_tracks, states  # noqa: F401  pylint: disable=unused-import
from test_service import confirm, run_engine


@pytest.fixture
def env(big):  # noqa: F811
    return big


def review(env, songs=1, users=3):
    """A finished review with *users* sources for each song."""
    job = create(env, NEW_SONGS[:songs])
    env.service.tick()
    for _ in range(songs + 2):
        for track in searching_tracks(env):
            answer(env, track, users=users)
        run_engine(env, 1)
    assert states(env, job) == {"ready": songs}
    return job


def only_track(env, job):
    return env.service.db.job_tracks(job)[0]


def fail_download(env, job):
    """The current download fails and the engine reacts."""
    record = env.service.downloads.active[only_track(env, job)["download_id"]]
    env.service.downloads._set(record, status=dl.FAILED, error="Connection closed")
    run_engine(env, 2)


def users_tried(env):
    return [record["user"] for record in sorted(env.service.db.downloads(), key=lambda record: record["id"])]


def test_the_listed_fallbacks_are_downloaded_without_asking_again(env):
    job = review(env)
    listed = [cand["user"] for cand in only_track(env, job)["candidates"]]
    confirm(env, job)
    run_engine(env, 1)
    fail_download(env, job)
    fail_download(env, job)
    assert users_tried(env) == listed and len(listed) == 3


def test_after_the_last_approved_source_nothing_else_is_searched_or_downloaded(env):
    song = {"title": "Quibble Frandor", "artists": ["Nobody"], "duration_ms": 200_000}     # has a second query
    job = create(env, [song])
    env.service.tick()
    answer(env, searching_tracks(env)[0], users=2)
    run_engine(env, 1)
    confirm(env, job)
    searches = len(env.core.sent)
    run_engine(env, 1)
    fail_download(env, job)
    fail_download(env, job)
    run_engine(env, 5)
    assert states(env, job) == {"failed": 1} and len(users_tried(env)) == 2
    assert len(env.core.sent) == searches
    assert env.service.db.get_job(job)["status"] == "completed"


def test_a_source_that_was_not_listed_is_refused(env):
    """Whatever puts it there: the check is made just before a download starts."""
    job = review(env, users=1)
    confirm(env, job)
    track = only_track(env, job)
    stranger = dict(track["candidates"][0], user="stranger")
    env.service.db.update("job_tracks", track["id"], {"candidates": [stranger] + track["candidates"]})
    run_engine(env, 1)
    assert users_tried(env) == ["user0"]
    fail_download(env, job)
    env.service.db.update("job_tracks", track["id"], {"candidates": [stranger], "state": "ready", "cand_index": 0})
    env.service.db.update("jobs", job, {"status": "running"})
    run_engine(env, 3)
    assert users_tried(env) == ["user0"] and only_track(env, job)["state"] == "failed"


def test_the_review_shows_which_sources_the_confirmation_approves(env):
    """More sources are listed than are used; the ones above the quality limit are never used."""
    env.service.settings.update({"max_candidates": 2})
    job = create(env, NEW_SONGS[:1])
    env.service.tick()
    track = searching_tracks(env)[0]
    for user, extension, attrs in (("hires", "flac", {1: 200, 4: 96000, 5: 24}), ("cd1", "flac", {1: 200, 4: 44100, 5: 16}),
                                   ("cd2", "flac", {1: 200, 4: 44100, 5: 16}), ("mp3", "mp3", {0: 320, 1: 200})):
        env.events.emit("file-search-response", search_response(track["search_token"], user, [
            (f"M\\{track['artists'][0]}\\A\\{track['title']}.{extension}", 30 * MB, attrs)]))
    run_engine(env, 1)
    env.api.call("POST", f"/api/jobs/{job}/quality", {"ceiling": "lossless"})
    pool = env.api.call("GET", f"/api/jobs/{job}/tracks/{track['id']}/candidates")[1]["pool"]
    order = {cand["user"]: (cand["order"], cand["allowed"]) for cand in pool}
    assert order["hires"] == (None, False)
    assert sorted(value[0] for user, value in order.items() if user.startswith("cd")) == [0, 1]
    assert order.get("mp3", (None, True)) == (None, True)
    confirm(env, job)
    approved = only_track(env, job)["meta"]["approved"]
    assert [user for user, _path in approved] == sorted(("cd1", "cd2"), key=lambda user: order[user][0])


def test_a_song_that_arrived_in_the_library_before_the_confirmation_is_not_downloaded(env, monkeypatch):
    job = review(env, songs=2)
    arrived = env.service.db.job_tracks(job)[0]
    real, calls = env.service.library.match, []

    def match(wanted, *args, **kwargs):
        calls.append(wanted["title"])
        if wanted["title"] == arrived["title"]:
            return {"status": "existing", "confidence": 1.0, "reasons": [], "entry": {
                "location": "SSD", "path": "/x.flac", "title": "x", "artist": "x", "album": "x", "online": True}}
        return real(wanted, *args, **kwargs)
    monkeypatch.setattr(env.service.library, "match", match)
    body = confirm(env, job)
    assert body["counts"]["available"] == 1 and body["counts"]["download"] == 1
    assert len(calls) == 2, "one library check for each song"
    run_engine(env, 3)
    assert arrived["title"] not in [record["meta"]["title"] for record in env.service.db.downloads()]


def test_nothing_is_approved_when_the_space_check_refuses(env, monkeypatch):
    job = review(env)
    monkeypatch.setattr(dl, "free_bytes", lambda path: 5 * GB)
    assert env.api.call("POST", f"/api/jobs/{job}/confirm", {})[0] == 409
    assert "approved" not in only_track(env, job)["meta"]
    assert env.service.db.get_job(job)["status"] == "review"


def test_a_fallback_waits_when_it_would_break_the_reserve(env, monkeypatch):
    job = review(env)
    confirm(env, job)
    run_engine(env, 1)
    monkeypatch.setattr(dl, "free_bytes", lambda path: 5 * GB)
    fail_download(env, job)
    record = env.service.downloads.get(only_track(env, job)["download_id"])
    assert record["status"] == dl.WAITING_SPACE
    assert not [key for key in env.core.downloads.transfers if key.startswith(record["user"])]


@pytest.mark.parametrize("state", ["new", "missing", "searching", "ready"])
def test_playlists_confirmed_by_an_older_bridge_get_a_review_for_what_is_left(env, state):
    job = review(env)
    track = only_track(env, job)
    env.service.db.update("jobs", job, {"status": "running"})        # confirmed, but no approved sources recorded
    env.service.db.update("job_tracks", track["id"], {"state": state})
    searches = len(env.core.sent)
    env.service.tick()
    assert env.service.db.job_tracks(job) == []
    follow_up = next(j for j in env.service.db.jobs() if j["id"] != job)
    assert follow_up["name"] == "Big (remaining songs)" and follow_up["status"] == "analyzing"
    for _ in range(3):
        for found in searching_tracks(env):
            answer(env, found)
        run_engine(env, 1)
    assert states(env, follow_up["id"]) == {"ready": 1} and len(env.core.sent) == searches + 1
    assert env.service.db.downloads() == []


# Asking for new sources after the confirmation #

def act(env, job, action, track=None):
    path = f"/api/jobs/{job}" + (f"/tracks/{track['id']}" if track else "") + "/action"
    status, body = env.api.call("POST", path, {"action": action})
    assert status == 200, body
    return body


def review_again(env, job, user):
    """Answer the searches of the follow-up review *job* with a source nobody has seen yet."""
    for _ in range(4):
        for track in searching_tracks(env):
            env.events.emit("file-search-response", search_response(track["search_token"], user, [
                (f"New\\{track['artists'][0]}\\A\\{track['title']}.flac", 30 * MB, {1: 200, 4: 44100, 5: 16})]))
        run_engine(env, 1)
    assert env.service.db.get_job(job)["status"] == "review"


def test_retry_failed_reviews_new_sources_before_downloading_them(env):
    job = review(env, users=1)
    confirm(env, job)
    run_engine(env, 1)
    fail_download(env, job)
    assert states(env, job) == {"failed": 1}
    follow_up = act(env, job, "retry_failed")["follow_up"]
    review_again(env, follow_up, "newcomer")
    run_engine(env, 5)
    assert users_tried(env) == ["user0"], "the new source waits for the confirmation"
    confirm(env, follow_up)
    run_engine(env, 1)
    assert users_tried(env) == ["user0", "newcomer"]


def test_retry_failed_uses_an_approved_source_that_works_again(env):
    job = review(env, songs=2, users=1)
    confirm(env, job)
    run_engine(env, 1)
    for track in env.service.db.job_tracks(job):
        env.service.downloads._set(env.service.downloads.active[track["download_id"]], status=dl.FAILED, error="x")
    run_engine(env, 2)
    assert states(env, job) == {"failed": 2}
    first, second = env.service.db.job_tracks(job)
    env.service.db.execute("DELETE FROM blocklist WHERE vpath = ?", (first["candidates"][0]["path"],))
    searches = len(env.core.sent)
    follow_up = act(env, job, "retry_failed")["follow_up"]
    assert [t["id"] for t in env.service.db.job_tracks(follow_up)] == [second["id"]]
    assert states(env, job) == {"ready": 1} and len(env.core.sent) == searches
    env.service.engine._last_auto_search = float("inf")
    env.service.tick()
    assert states(env, job) == {"downloading": 1}


@pytest.mark.parametrize("state", ["possible", "existing", "skipped", "not_found", "not_checked", "failed"])
def test_download_anyway_after_the_confirmation_leads_to_a_review(env, state):
    job = review(env, songs=2)
    song = env.service.db.job_tracks(job)[1]
    env.service.db.update("job_tracks", song["id"], {"state": state})
    confirm(env, job)
    run_engine(env, 1)
    follow_up = act(env, job, "download", song)["follow_up"]
    review_again(env, follow_up, "newcomer")
    run_engine(env, 3)
    assert {record["job_id"] for record in env.service.db.downloads()} == {job}
    assert song["id"] not in {record["track_id"] for record in env.service.db.downloads()}


def test_all_routes_share_one_follow_up_review(env):
    job = review(env, songs=3, users=1)
    unchecked, possible = env.service.db.job_tracks(job)[1:]
    env.service.db.update("job_tracks", unchecked["id"], {"state": "not_checked"})
    env.service.db.update("job_tracks", possible["id"], {"state": "possible"})
    confirm(env, job)
    run_engine(env, 1)
    env.service.engine._last_auto_search = float("inf")
    record = env.service.downloads.active[only_track(env, job)["download_id"]]
    env.service.downloads._set(record, status=dl.FAILED, error="x")
    env.service.tick()
    reviews = {act(env, job, "retry_failed")["follow_up"], act(env, job, "check_remaining")["follow_up"],
               act(env, job, "download", possible)["follow_up"]}
    assert len(reviews) == 1 and len(env.service.db.job_tracks(reviews.pop())) == 3


def test_a_cancelled_playlist_is_confirmed_again_before_it_downloads(env):
    job = review(env)
    confirm(env, job)
    run_engine(env, 1)
    act(env, job, "cancel")
    assert act(env, job, "retry_failed")["status"] == "analyzing"
    review_again(env, job, "newcomer")
    run_engine(env, 3)
    assert len(users_tried(env)) == 1, "only the download from before the cancel"


def no_other_source(env, job, state="cancelled"):
    run_engine(env, 5)
    assert users_tried(env) == ["user0"], "no other source may be tried"
    assert states(env, job) == {state: 1}
    assert not env.core.downloads.transfers and not env.service.db.job_downloads(job, dl.ACTIVE)
    assert env.service.db.get_job(job)["status"] == "completed"


@pytest.mark.parametrize("where", ["app", "app, transferring", "cancelled in Nicotine+", "removed in Nicotine+"])
def test_a_download_the_user_cancels_is_not_replaced_by_a_fallback(env, where):
    job = review(env)
    confirm(env, job)
    run_engine(env, 1)
    record = env.service.db.job_downloads(job, dl.ACTIVE)[0]
    transfer = env.core.downloads.transfers[record["user"] + record["vpath"]]
    if where == "cancelled in Nicotine+":
        env.core.downloads.fail(record["user"], record["vpath"], TransferStatus.CANCELLED)
        run_engine(env, 1)
        env.core.downloads.clear_downloads([transfer])
    elif where == "removed in Nicotine+":
        env.core.downloads.clear_downloads([transfer])
    else:
        if "transferring" in where:
            env.core.downloads.progress(record["user"], record["vpath"], MB)
            run_engine(env, 1)
        body = env.api.call("POST", "/api/downloads/action", {"action": "cancel", "ids": [record["id"]]})[1]
        assert body["results"][str(record["id"])] is True
    no_other_source(env, job)
    assert not env.service.db.is_blocked(record["user"], record["vpath"]), "the source did nothing wrong"


def test_a_cancelled_song_leaves_the_other_songs_alone_and_can_be_retried(env):
    job = review(env, songs=2)
    confirm(env, job)
    run_engine(env, 1)
    first, second = env.service.db.job_tracks(job)
    env.api.call("POST", "/api/downloads/action", {"action": "cancel", "ids": [first["download_id"]]})
    run_engine(env, 2)
    assert states(env, job) == {"cancelled": 1, "downloading": 1}
    assert "follow_up" not in act(env, job, "retry_failed"), "its approved source is still usable"
    run_engine(env, 1)
    assert states(env, job) == {"downloading": 2}
    retried = env.service.downloads.get(env.service.db.get_track(first["id"])["download_id"])
    assert [retried["user"], retried["vpath"]] == list(first["meta"]["approved"][0])


def test_a_fallback_the_user_cancels_ends_the_song_too(env):
    job = review(env)
    confirm(env, job)
    run_engine(env, 1)
    fail_download(env, job)
    assert users_tried(env) == ["user0", "user1"]
    env.api.call("POST", "/api/downloads/action", {"action": "cancel", "ids": [only_track(env, job)["download_id"]]})
    run_engine(env, 5)
    assert users_tried(env) == ["user0", "user1"] and states(env, job) == {"cancelled": 1}
