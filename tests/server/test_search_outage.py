"""Soulseek delivers nothing: pause, probe, and in the end stop and say so (ssbridge/searchhealth.py)."""

import pytest

from fakes import search_response
from ssbridge import searchhealth
from ssbridge.searchhealth import PAUSE, PAUSES_S, STOP, SearchHealth
from ssbridge.service import Service
from test_resilience import MB, NEW_SONGS, answer, big, create, searching_tracks, states  # noqa: F401  pylint: disable=unused-import
from test_service import run_engine


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


# The policy by itself #

def test_the_pauses_get_longer_and_then_searching_stops():
    clock = Clock()
    health = SearchHealth(clock)
    assert [health.nothing(1), health.nothing(2)] == [None, None] and health.message() is None
    for pause in (60, 120, 300, 600):
        assert health.nothing(3) == PAUSE
        assert health.paused and health.pause_until - clock.now == pause
        assert f"about {pause // 60} min" in health.message()
        clock.now += pause
        assert not health.paused and "Checking whether" in health.message()
    assert health.nothing(4) == STOP
    assert health.songs == [1, 2, 3, 4]


def test_any_response_ends_the_run():
    health = SearchHealth(Clock())
    health.nothing(1)
    assert health.answered("known song") == ([1], False)
    assert health.answered() == ([], False) and health.known_good == "known song"
    for song in (1, 2, 3):
        health.nothing(song)
    assert health.answered() == ([1, 2, 3], True)
    assert (health.empty, health.outage, health.paused, health.message()) == (0, False, False, None)


# In the engine #

@pytest.fixture
def env(big):  # noqa: F811
    use_clock(big)
    return big


def use_clock(env):
    env.clock = env.service.engine.health._clock = Clock()


def end_pause(env):
    env.clock.now += 601


def finish(env, *jobs, respond=None, limit=80):
    """Run until every job is ready for review; pauses pass at once.  *respond(track)* answers a search."""
    for _ in range(limit):
        for track in searching_tracks(env):
            if respond:
                respond(track)
        if env.service.engine.health.paused:
            end_pause(env)
        env.service.engine._probe_started = 0
        run_engine(env, 1)
        if all(env.service.db.get_job(job)["status"] == "review" for job in jobs):
            return
    raise AssertionError([states(env, job) for job in jobs])


def outage(env):
    """Three searches without any response."""
    env.service.tick()
    for _ in range(4):
        if not env.service.engine.health.outage:
            run_engine(env, 1)
    assert env.service.engine.health.outage


def test_a_full_outage_stops_the_analysis_and_says_so(env):
    job = create(env, NEW_SONGS)
    outage(env)
    assert states(env, job).keys() == {"not_checked", "missing"}
    for number, _pause in enumerate(PAUSES_S):
        assert env.service.engine.health.pauses == number + 1
        sent = len(env.core.sent)
        run_engine(env, 3)
        assert len(env.core.sent) == sent, "no search during a pause"
        end_pause(env)
        run_engine(env, 1)
        assert len(env.core.sent) == sent + 1, "one search probes the connection"
        run_engine(env, 1)
    run_engine(env, 1)
    assert env.service.db.get_job(job)["status"] == "review", "an analysis always finishes by itself"
    assert states(env, job) == {"not_checked": len(NEW_SONGS)}
    counts = env.api.call("GET", f"/api/jobs/{job}/review")[1]["counts"]
    assert counts["not_checked"] == len(NEW_SONGS) and counts["not_found"] == 0
    assert not env.service.engine.health.outage


@pytest.mark.parametrize("pauses", [1, 2, 3, 4])
def test_recovery_after_each_pause(env, pauses):
    job = create(env, NEW_SONGS)
    outage(env)
    for _ in range(pauses - 1):
        end_pause(env)
        run_engine(env, 2)
    assert env.service.engine.health.pauses == pauses
    end_pause(env)
    run_engine(env, 1)
    finish(env, job, respond=lambda track: answer(env, track))
    assert states(env, job) == {"ready": len(NEW_SONGS)}, "songs searched for during the outage are searched again"
    assert env.service.engine.message is None


def test_found_songs_survive_an_outage(env):
    job = create(env, NEW_SONGS)
    env.service.tick()
    for _ in range(2):
        answer(env, searching_tracks(env)[0])
        run_engine(env, 1)
    ready = {t["id"]: t["candidates"] for t in env.service.db.job_tracks(job) if t["state"] == "ready"}
    finish(env, job)
    assert states(env, job) == {"ready": 2, "not_checked": len(NEW_SONGS) - 2}
    assert all(env.service.db.get_track(song)["candidates"] == candidates for song, candidates in ready.items())


def test_after_a_pause_a_search_that_worked_before_is_the_probe(env):
    job = create(env, NEW_SONGS)
    env.service.tick()
    good = searching_tracks(env)[0]
    query = env.service.searches.get(good["search_token"]).query
    answer(env, good)
    run_engine(env, 1)
    outage(env)
    end_pause(env)
    run_engine(env, 1)
    probe = env.service.searches.get(env.service.engine._probe)
    assert probe.query == query and not searching_tracks(env)
    env.events.emit("file-search-response", search_response(probe.token, "someone", [
        ("Music\\a.flac", MB, {1: 200, 4: 44100, 5: 16})]))
    assert not env.service.engine.health.outage
    run_engine(env, 1)
    assert env.service.engine._probe is None and searching_tracks(env)
    assert states(env, job)["ready"] == 1


def test_songs_nobody_shares_are_not_found_although_they_look_like_an_outage(env):
    """Three rare songs in a row, on a working connection: the known-good probe answers every time."""
    job = create(env, NEW_SONGS[:5])
    env.service.tick()
    answer(env, searching_tracks(env)[0])
    run_engine(env, 1)
    real = env.service.searches.start

    def start(query, purpose="manual"):
        session = real(query, purpose)
        if query == env.service.engine.health.known_good:
            env.service.searches.on_result(search_response(session.token, "someone", [("a.flac", MB, {1: 200})]))
        return session
    env.service.searches.start = start
    finish(env, job)
    assert states(env, job) == {"ready": 1, "not_found": 4}
    assert all("also on a second search" in t["detail"] for t in env.service.db.job_tracks(job)
               if t["state"] == "not_found" and t["meta"].get("searched_again"))


@pytest.mark.parametrize("files", [
    [("Music\\x\\clip.mp4", 90 * MB, {1: 200})], [("Music\\x\\cover.jpg", 1000, {})], []])
def test_filtered_responses_show_that_soulseek_works(env, files):
    job = create(env, NEW_SONGS[:6])
    env.service.tick()

    def respond(track):
        env.events.emit("file-search-response", search_response(track["search_token"], "someone", files))
    finish(env, job, respond=respond)
    assert states(env, job) == {"not_found": 6}


def test_a_response_to_a_manual_search_ends_the_outage(env):
    job = create(env, NEW_SONGS)
    outage(env)
    session = env.service.searches.start("something else")
    env.events.emit("file-search-response", search_response(session.token, "someone", [("a.txt", 5, {})]))
    assert not env.service.engine.health.outage
    run_engine(env, 1)
    assert searching_tracks(env), "searching goes on without waiting for the end of the pause"
    assert "not_checked" not in states(env, job)


@pytest.mark.parametrize("empties", [1, 2])
def test_fewer_than_three_empty_searches_at_the_end_mean_not_found(env, empties):
    job = create(env, NEW_SONGS[:4])
    found = 4 - empties

    def respond(track):
        if track["idx"] < found:
            answer(env, track)
    finish(env, job, respond=respond)
    assert states(env, job) == {"ready": found, "not_found": empties}


def test_the_run_is_shared_by_all_playlists(env):
    """Two empty searches at the end of one playlist and one in the next: that is one run of three."""
    first = create(env, NEW_SONGS[:2])
    finish(env, first)
    assert states(env, first) == {"not_found": 2}
    second = create(env, NEW_SONGS[2:])
    outage(env)
    assert states(env, first) == {"not_checked": 2}, "their results came from the outage as well"
    assert env.service.db.get_job(first)["status"] == "review"
    finish(env, second)
    assert states(env, second) == {"not_checked": len(NEW_SONGS) - 2}


def test_two_playlists_at_once_stop_together(env):
    jobs = [create(env, NEW_SONGS[:3]), create(env, NEW_SONGS[3:])]
    finish(env, *jobs)
    assert [states(env, job) for job in jobs] == [{"not_checked": 3}, {"not_checked": len(NEW_SONGS) - 3}]
    assert len(env.core.sent) == searchhealth.LIMIT + len(PAUSES_S)


def test_a_cancelled_playlist_keeps_its_results_and_ends_the_probe(env):
    job = create(env, NEW_SONGS)
    env.service.tick()
    answer(env, searching_tracks(env)[0])
    run_engine(env, 1)
    outage(env)
    end_pause(env)
    run_engine(env, 1)
    assert env.service.engine._probe in env.core.search.allowed
    body = env.api.call("POST", f"/api/jobs/{job}/action", {"action": "cancel"})[1]
    assert body["cancel"]["complete"] and not env.core.search.allowed
    before = states(env, job)
    sent = len(env.core.sent)
    end_pause(env)
    run_engine(env, 5)
    assert states(env, job) == before and len(env.core.sent) == sent


def test_a_restart_during_an_outage_searches_undecided_songs_again(env):
    job = create(env, NEW_SONGS)
    outage(env)
    env.service.stop()
    service = Service(env.core, env.events, data_dir=env.service.data_dir, probe=env.service.probe)
    env.service = service
    service.start()
    try:
        service.library._thread.join(30)
        use_clock(env)
        assert "not_checked" not in states(env, job)
        finish(env, job, respond=lambda track: answer(env, track))
        assert states(env, job) == {"ready": len(NEW_SONGS)}
    finally:
        service.stop()


def test_songs_with_two_searches_start_over_after_an_outage(env):
    songs = [{"title": f"Quibble Frandor {n}", "artists": ["Nobody"], "duration_ms": 200_000} for n in range(4)]
    job = create(env, songs)
    outage(env)
    assert {t["query_index"] for t in env.service.db.job_tracks(job) if t["state"] == "not_checked"} == {0}
    finish(env, job, respond=lambda track: answer(env, track))
    assert states(env, job) == {"ready": 4}


# Checking the remaining songs before the confirmation #

def review_after_outage(env, found=2):
    """A review with *found* songs ready (one with a source the user chose) and the rest not checked."""
    job = create(env, NEW_SONGS)
    env.service.tick()
    for _ in range(found):
        answer(env, searching_tracks(env)[0])
        run_engine(env, 1)
    finish(env, job)
    first = env.service.db.job_tracks(job)[0]
    assert env.api.call("POST", f"/api/jobs/{job}/tracks/{first['id']}/action",
                        {"action": "choose", "candidate": 2})[0] == 200
    return job


def act(env, job, action):
    return env.api.call("POST", f"/api/jobs/{job}/action", {"action": action})


def test_checking_the_remaining_songs_keeps_everything_else(env):
    job = review_after_outage(env)
    left_out = env.service.db.job_tracks(job)[1]
    env.api.call("POST", f"/api/jobs/{job}/tracks/{left_out['id']}/action", {"action": "skip"})
    before = env.service.db.job_tracks(job)[:2]
    searches = len(env.core.sent)
    status, body = act(env, job, "check_remaining")
    assert status == 200 and body["status"] == "analyzing"
    finish(env, job, respond=lambda track: answer(env, track))
    assert env.service.db.job_tracks(job)[:2] == before, "same match, sources, choice and decision"
    assert before[0]["meta"]["pick"]["user"] == "user2" == before[0]["candidates"][0]["user"]
    assert states(env, job) == {"ready": len(NEW_SONGS) - 1, "skipped": 1}
    assert len(env.core.sent) - searches == len(NEW_SONGS) - 2, "one search for each remaining song"
    assert len(env.service.db.jobs()) == 1 and env.service.db.downloads() == []


def test_a_second_outage_while_checking_the_remaining_songs(env):
    job = review_after_outage(env)
    found = env.service.db.job_tracks(job)[:2]
    act(env, job, "check_remaining")
    searches = len(env.core.sent)
    finish(env, job)
    assert len(env.core.sent) - searches == searchhealth.LIMIT + len(PAUSES_S), "the full allowance again"
    assert states(env, job) == {"ready": 2, "not_checked": len(NEW_SONGS) - 2}
    assert env.service.db.job_tracks(job)[:2] == found
    act(env, job, "check_remaining")
    finish(env, job, respond=lambda track: answer(env, track))
    assert states(env, job) == {"ready": len(NEW_SONGS)}


def test_search_again_and_checking_the_remaining_songs_are_separate(env):
    job = review_after_outage(env)
    missing = env.service.db.job_tracks(job)[2]
    env.service.db.update("job_tracks", missing["id"], {"state": "not_found"})
    act(env, job, "retry_failed")
    assert states(env, job) == {"ready": 2, "missing": 1, "not_checked": len(NEW_SONGS) - 3}


def test_found_songs_can_be_downloaded_without_the_rest(env):
    job = review_after_outage(env)
    status, body = env.api.call("POST", f"/api/jobs/{job}/confirm", {})
    assert status == 200 and body["counts"]["download"] == 2 and body["counts"]["not_checked"] == len(NEW_SONGS) - 2
    run_engine(env, 5)
    tracks = env.service.db.job_tracks(job)
    assert {track["state"] for track in tracks[:2]} <= {"ready", "downloading"}
    assert {track["state"] for track in tracks[2:]} == {"not_checked"}


# ... and after it: a follow-up review #

def confirm(env, job):
    status, body = env.api.call("POST", f"/api/jobs/{job}/confirm", {})
    assert status == 200, body
    return body


def test_remaining_songs_of_a_confirmed_playlist_get_their_own_review(env):
    job = review_after_outage(env)
    env.service.engine.set_quality(job, "lossless")
    confirm(env, job)
    run_engine(env, 1)
    confirmed = env.service.db.job_tracks(job)[:2]
    status, body = act(env, job, "check_remaining")
    assert status == 200
    follow_up = body["follow_up"]
    review = env.service.db.get_job(follow_up)
    assert review["name"] == "Big (remaining songs)" and review["meta"]["follow_up_of"] == job
    assert review["meta"]["ceiling"] == "lossless", "the quality limit chosen for the playlist"
    moved = env.service.db.job_tracks(follow_up)
    assert [track["idx"] for track in moved] == list(range(2, len(NEW_SONGS))), "moved, with their position"
    kept = env.service.db.job_tracks(job)
    assert [(t["id"], t["candidates"], t["download_id"]) for t in kept] == \
        [(t["id"], t["candidates"], t["download_id"]) for t in confirmed]

    finish(env, follow_up, respond=lambda track: answer(env, track))
    run_engine(env, 5)
    assert states(env, follow_up) == {"ready": len(NEW_SONGS) - 2}
    assert {record["job_id"] for record in env.service.db.downloads()} == {job}, "nothing before its confirmation"
    confirm(env, follow_up)
    run_engine(env, 5)
    assert follow_up in {record["job_id"] for record in env.service.db.downloads()}


def test_a_playlist_has_only_one_open_follow_up_review(env):
    job = review_after_outage(env)
    confirm(env, job)
    follow_up = act(env, job, "check_remaining")[1]["follow_up"]
    assert act(env, job, "check_remaining")[0] == 400, "nothing left to check"
    late = env.service.db.job_tracks(job)[1]
    env.service.db.update("job_tracks", late["id"], {"state": "not_checked"})
    assert act(env, job, "check_remaining")[1]["follow_up"] == follow_up
    assert len(env.service.db.jobs()) == 2 and len(env.service.db.job_tracks(follow_up)) == len(NEW_SONGS) - 1

    # Another outage: checked again in the same review.  Once that is confirmed, its rest gets a new one.
    finish(env, follow_up)
    assert "follow_up" not in act(env, follow_up, "check_remaining")[1]
    env.service.tick()
    answer(env, searching_tracks(env)[0])
    finish(env, follow_up)
    confirm(env, follow_up)
    third = act(env, follow_up, "check_remaining")[1]["follow_up"]
    assert third not in (job, follow_up)
    third = env.service.db.get_job(third)
    assert third["name"] == "Big (remaining songs)" and third["meta"]["follow_up_of"] == job
    everything = [track["idx"] for j in env.service.db.jobs() for track in env.service.db.job_tracks(j["id"])]
    assert sorted(everything) == list(range(len(NEW_SONGS))), "every song is in exactly one place"


def test_a_follow_up_review_survives_a_restart(env):
    job = review_after_outage(env)
    confirm(env, job)
    follow_up = act(env, job, "check_remaining")[1]["follow_up"]
    env.service.stop()
    service = Service(env.core, env.events, data_dir=env.service.data_dir, probe=env.service.probe)
    env.service = service
    service.start()
    try:
        service.library._thread.join(30)
        use_clock(env)
        finish(env, follow_up, respond=lambda track: answer(env, track))
        assert states(env, follow_up) == {"ready": len(NEW_SONGS) - 2}
        assert follow_up not in {record["job_id"] for record in service.db.downloads()}
    finally:
        service.stop()


def test_the_space_check_counts_songs_other_playlists_still_have_to_download(env):
    env.service.settings.update({"max_parallel_downloads": 1})
    job = create(env, NEW_SONGS[:4])
    finish(env, job, respond=lambda track: answer(env, track))
    second = create(env, NEW_SONGS[4:])
    finish(env, second, respond=lambda track: answer(env, track))
    before = env.api.call("GET", f"/api/jobs/{second}/review")[1]["space"]
    confirm(env, job)
    space = env.api.call("GET", f"/api/jobs/{second}/review")[1]["space"]
    assert before["after"] - space["after"] == 4 * 30 * MB
    run_engine(env, 1)
    space = env.api.call("GET", f"/api/jobs/{second}/review")[1]["space"]
    assert before["after"] - space["after"] == 4 * 30 * MB, "the same once some of them are downloading"
