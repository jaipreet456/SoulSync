"""Cancellation, Nicotine+ responsiveness and empty-search protection, at realistic size.

The library is tests/server/realistic.py's (about 1,500 tracks on an SSD and an
HDD); playlists have 300 or 1,455 tracks.  Requests from the app go through
the same kind of relay the app uses (tests/tunnel.py), so timeouts, dropped
connections and reconnects are real.
"""

import os
import socket
import statistics
import threading
import time

import pytest

import realistic
import tunnel
from drives import FakeProbe, add_track
from fakes import FakeCore, FakeEvents, search_response
from soulsync import connection as client_connection
from soulsync import jobcontrol
from soulsync.api import ApiError, BridgeApi
from ssbridge import downloads as dl
from ssbridge import jobs as jobs_module
from ssbridge.api import ApiServer
from ssbridge.service import Service
from test_service import Client, free_port, run_engine

MB = 1024 * 1024
GB = 1024 ** 3


@pytest.fixture
def big(tmp_path, monkeypatch):
    monkeypatch.setattr(dl, "free_bytes", lambda path: 500 * GB)
    ssd = tmp_path / "srv" / "soulseek"
    hdd = tmp_path / "mnt" / "hdd"
    music = hdd / "Music"
    for folder in (ssd, music, tmp_path / "incomplete"):
        folder.mkdir(parents=True)
    port = free_port()
    core, events = FakeCore(str(tmp_path / "incomplete")), FakeEvents()
    service = Service(core, events, data_dir=str(tmp_path / "data"), probe=FakeProbe({str(hdd): ("uuid:hdd", "hdd")}))
    service.settings.update({"library_roots": [str(ssd), str(music)], "dest_root": str(music / "SoulSync-Test"),
                             "search_wait_s": 5.0, "search_interval_s": 3.0}, from_api=False)
    service.settings._values["api_port"] = port
    service.start()
    service.library._thread.join(30)
    generator = realistic.Generator(1455)
    rows = generator.library()
    roots = {"ssd": str(ssd), "hdd": str(music)}
    with service.db.transaction():
        for row in rows:
            add_track(service.db, roots[row["root"]], row["relpath"],
                      **{key: row.get(key) for key in realistic.ROW_FIELDS})
    service.library._reload()

    class Env:
        pass

    env = Env()
    env.service, env.core, env.events, env.port, env.tmp = service, core, events, port, tmp_path
    env.api = Client(port, service.token)
    env.rows, env.generator = rows, generator
    env.playlist = lambda size: [realistic.wanted(track) for track in generator.playlist(rows, size)]
    yield env
    service.stop()


def states(env, job_id):
    tracks = env.service.db.job_tracks(job_id)
    return {state: sum(1 for track in tracks if track["state"] == state) for state in {t["state"] for t in tracks}}


def create(env, tracks, review=True):
    status, job = env.api.call("POST", "/api/jobs", {"name": "Big", "tracks": tracks, "review": review})
    assert status == 200
    return job["id"]


def searching_tracks(env):
    return env.service.db.query("SELECT * FROM job_tracks WHERE state = 'searching'")


def answer(env, track, users=3):
    """Search results for *track* from a few users."""
    artist = (track["artists"] or ["Someone"])[0]
    seconds = (track.get("duration_ms") or 200_000) // 1000
    for number in range(users):
        env.events.emit("file-search-response", search_response(track["search_token"], f"user{number}", [
            (f"Music\\{artist}\\Album\\{number + 1:02d} {track['title']}.flac", 30 * MB,
             {1: seconds, 4: 44100, 5: 16})]))


def nothing_left_running(env, job_id):
    tracks = env.service.db.job_tracks(job_id)
    assert not [track for track in tracks if track["state"] not in jobs_module.TERMINAL or track["search_token"]]
    assert not env.core.search.allowed, "no search of the job may still accept results"
    assert not [record for record in env.service.downloads.active.values() if record.get("job_id") == job_id]


NEW_SONGS = [{"title": f"Zorblax{index}", "artists": [f"Nobody{index}"], "duration_ms": 200_000}
             for index in range(8)]


# Cancellation #

def test_cancel_during_library_matching(big):
    job_id = create(big, big.playlist(1455))
    big.service.tick()
    assert states(big, job_id).get("new", 0) > 1000, "matching is spread over many ticks"
    status, body = big.api.call("POST", f"/api/jobs/{job_id}/action", {"action": "cancel"})
    assert status == 200 and body["status"] == "cancelled" and body["cancel"]["complete"]
    sent = len(big.core.sent)
    for _ in range(20):
        run_engine(big, 1)
    assert set(states(big, job_id)) <= {"existing", "possible", "cancelled"}
    assert len(big.core.sent) == sent, "no search after the cancel"
    nothing_left_running(big, job_id)
    assert not big.core.downloads.transfers


def test_cancel_during_searching_stops_the_search_and_ignores_late_results(big):
    job_id = create(big, NEW_SONGS)
    for _ in range(5):
        big.service.tick()
        if searching_tracks(big):
            break
    track = searching_tracks(big)[0]
    assert track["search_token"] in big.core.search.allowed
    status, body = big.api.call("POST", f"/api/jobs/{job_id}/action", {"action": "cancel"})
    assert status == 200 and body["cancel"]["complete"]
    assert track["search_token"] not in big.core.search.allowed
    answer(big, track)                 # results that arrive after the cancel
    for _ in range(10):
        run_engine(big, 1)
    assert states(big, job_id) == {"cancelled": len(NEW_SONGS)}
    assert big.api.call("GET", "/api/searches")[1]["searches"] == []
    nothing_left_running(big, job_id)
    assert not big.core.downloads.transfers and big.api.call("GET", "/api/downloads")[1]["downloads"] == []


def test_cancel_with_a_download_in_progress_stops_the_transfer(big):
    job_id = create(big, NEW_SONGS[:1], review=False)
    big.service.tick()
    answer(big, searching_tracks(big)[0])
    run_engine(big, 1)
    assert big.core.downloads.transfers, "a transfer was queued in Nicotine+"
    status, body = big.api.call("POST", f"/api/jobs/{job_id}/action", {"action": "cancel"})
    assert status == 200 and body["cancel"]["complete"]
    assert not big.core.downloads.transfers, "the transfer was aborted and removed from Nicotine+"
    assert [record["status"] for record in big.service.db.downloads()] == [dl.CANCELLED]
    for _ in range(5):
        run_engine(big, 1)
    assert not big.core.downloads.transfers
    nothing_left_running(big, job_id)


def test_cancel_after_a_lost_search(big):
    """The bridge restarted during a search: its token means nothing any more and must not linger."""
    job_id = create(big, NEW_SONGS[:2])
    big.service.tick()
    track = searching_tracks(big)[0]
    big.service.searches.sessions.clear()
    big.core.search.allowed.clear()
    big.service.engine._last_auto_search = time.time()
    big.service.tick()
    track = big.service.db.get_track(track["id"])
    assert track["state"] == "missing" and track["search_token"] is None
    body = big.api.call("POST", f"/api/jobs/{job_id}/action", {"action": "cancel"})[1]
    assert body["cancel"] == {"downloading": 0, "complete": True}
    nothing_left_running(big, job_id)


def test_cancel_leaves_other_playlists_alone_and_waits_for_a_file_being_finished(big):
    jobs = [create(big, [song], review=False) for song in NEW_SONGS[:2]]
    for _ in range(4):
        big.service.tick()
        for track in searching_tracks(big):
            answer(big, track)
        run_engine(big, 1)
    records = {job: big.service.db.job_downloads(job, dl.ACTIVE) for job in jobs}
    assert [len(found) for found in records.values()] == [1, 1]
    mine = big.service.downloads.active[records[jobs[0]][0]["id"]]
    big.service.downloads._set(mine, status=dl.PROCESSING)
    body = big.api.call("POST", f"/api/jobs/{jobs[0]}/action", {"action": "cancel"})[1]
    assert body["status"] == "cancelled" and body["cancel"] == {"downloading": 1, "complete": False}
    big.service.downloads._set(mine, status=dl.COMPLETED)
    body = big.api.call("POST", f"/api/jobs/{jobs[0]}/action", {"action": "cancel"})[1]
    assert body["cancel"]["complete"]
    assert len(big.service.db.job_downloads(jobs[1], dl.ACTIVE)) == 1, "the other playlist keeps downloading"


def test_cancel_is_idempotent(big):
    job_id = create(big, NEW_SONGS)
    big.service.tick()
    for _ in range(3):
        status, body = big.api.call("POST", f"/api/jobs/{job_id}/action", {"action": "cancel"})
        assert status == 200 and body["status"] == "cancelled" and body["cancel"]["complete"]


def test_cancelled_review_job_never_downloads(big):
    job_id = create(big, NEW_SONGS[:3])
    for _ in range(10):
        big.service.tick()
        for track in searching_tracks(big):
            answer(big, track)
        run_engine(big, 1)
    big.api.call("POST", f"/api/jobs/{job_id}/action", {"action": "cancel"})
    status, body = big.api.call("POST", f"/api/jobs/{job_id}/confirm", {})
    assert status == 409
    for _ in range(10):
        run_engine(big, 1)
    assert not big.core.downloads.transfers and big.service.db.downloads() == []


# Cancellation through the app's connection #

@pytest.fixture
def relay(big):
    relay = client_connection.StdioRelay(tunnel.session_command(big.tmp, big.port))
    yield relay
    relay.close()


def test_cancel_through_the_tunnel_while_another_request_is_slow(big, relay, monkeypatch):
    job_id = create(big, NEW_SONGS)
    big.service.tick()
    real_match = big.service.library.match

    def slow_match(track, *args, **kwargs):
        time.sleep(0.05)
        return real_match(track, *args, **kwargs)
    monkeypatch.setattr(big.service.library, "match", slow_match)
    api = BridgeApi(f"http://127.0.0.1:{relay.port}", big.service.token, timeout=2)
    slow_error = []

    def slow_check():
        try:
            api.library_match(big.playlist(300), timeout=2)    # 15 s at this speed: times out after 2 s
        except ApiError as error:
            slow_error.append(error)

    worker = threading.Thread(target=slow_check)
    worker.start()
    time.sleep(0.5)
    started = time.monotonic()
    confirmed = jobcontrol.confirm_cancel(lambda: api, job_id, timeout=30)
    assert time.monotonic() - started < 5, "the cancel did not wait for the slow request"
    assert confirmed["cancel"]["complete"]
    worker.join(30)
    assert slow_error and slow_error[0].kind == "timeout"
    nothing_left_running(big, job_id)
    # The tunnel still works after the timeout
    assert BridgeApi(f"http://127.0.0.1:{relay.port}", None, timeout=5).ping()["app"] == "soulsync-bridge"


def test_cancel_across_an_interrupted_connection_and_a_reconnect(big, relay):
    job_id = create(big, NEW_SONGS)
    big.service.tick()
    relay.close()                                 # the tunnel drops
    replacement = {}
    calls = {"n": 0}

    def get_api():
        calls["n"] += 1
        if calls["n"] == 1:
            return BridgeApi(f"http://127.0.0.1:{relay.port}", big.service.token, timeout=2)   # the dead tunnel
        if calls["n"] < 4:
            return None                           # reconnecting
        if "relay" not in replacement:
            replacement["relay"] = client_connection.StdioRelay(tunnel.session_command(big.tmp, big.port))
        return BridgeApi(f"http://127.0.0.1:{replacement['relay'].port}", big.service.token)

    progress = []
    try:
        confirmed = jobcontrol.confirm_cancel(get_api, job_id, timeout=60, on_progress=progress.append,
                                           sleep=lambda _s: None)
    finally:
        if "relay" in replacement:
            replacement["relay"].close()
    assert confirmed["cancel"]["complete"] and calls["n"] == 4
    assert "Waiting for the connection to the server…" in progress
    nothing_left_running(big, job_id)


def test_cancel_while_the_bridge_api_restarts(big):
    job_id = create(big, NEW_SONGS)
    big.service.tick()
    big.service.api.stop()                        # e.g. the plugin is being reloaded
    api = BridgeApi(f"http://127.0.0.1:{big.port}", big.service.token, timeout=2)
    restarted = {}

    def sleep(_seconds):
        if "server" not in restarted:
            server = ApiServer(big.service.build_router(), big.service.token, port=big.port)
            server.start()
            restarted["server"] = server
            big.service.api = server

    confirmed = jobcontrol.confirm_cancel(lambda: api, job_id, timeout=60, sleep=sleep)
    assert confirmed["cancel"]["complete"] and restarted
    nothing_left_running(big, job_id)


def test_a_client_that_stops_waiting_is_logged_in_one_line(big, monkeypatch):
    real_match = big.service.library.match
    monkeypatch.setattr(big.service.library, "match",
                        lambda track, *args, **kwargs: (time.sleep(0.02), real_match(track, *args, **kwargs))[1])
    tracks = big.playlist(50)
    import json
    body = json.dumps({"tracks": tracks}).encode()
    with socket.create_connection(("127.0.0.1", big.port)) as sock:
        sock.sendall(b"POST /api/library/match HTTP/1.1\r\nHost: x\r\nContent-Type: application/json\r\n"
                     + f"Authorization: Bearer {big.service.token}\r\nContent-Length: {len(body)}\r\n\r\n".encode()
                     + body)
        time.sleep(0.2)
    time.sleep(2.5)                               # the server finishes its work and finds nobody waiting
    log = open(os.path.join(big.service.data_dir, "bridge.log"), encoding="utf-8").read()
    assert "API POST /api/library/match: the app was no longer waiting for the reply" in log
    assert "Traceback" not in log and "BrokenPipeError" not in log


# Nicotine+ stays responsive #

def test_engine_ticks_stay_short_during_a_1455_track_analysis(big):
    job_id = create(big, big.playlist(1455))
    durations = []
    for _ in range(200):
        for track in searching_tracks(big):
            answer(big, track, users=5)
        for track in searching_tracks(big):
            big.service.db.update("job_tracks", track["id"], {"search_started": time.time() - 3600})
        big.service.engine._last_auto_search = 0
        started = time.perf_counter()
        big.service.tick()
        durations.append(time.perf_counter() - started)
        if states(big, job_id).get("new", 0) == 0 and len(durations) > 60:
            break
    assert states(big, job_id).get("new", 0) == 0, "every track was checked against the library"
    assert max(durations) < 0.6, f"longest tick {max(durations):.2f} s"
    assert statistics.median(durations) < 0.15, f"median tick {statistics.median(durations):.3f} s"


def test_a_long_library_check_does_not_stall_nicotine(big):
    """The app's library check runs on an API thread; Nicotine+'s main loop must keep running meanwhile."""
    tracks = big.playlist(1455)
    done = {}

    def check():
        started = time.perf_counter()
        status, body = big.api.call("POST", "/api/library/match", {"tracks": tracks})
        done.update(status=status, results=len(body["results"]), seconds=time.perf_counter() - started)

    worker = threading.Thread(target=check)
    worker.start()
    lateness = []
    while worker.is_alive():
        planned = time.perf_counter() + 0.02
        time.sleep(0.02)                         # a 20 ms main-loop timer
        lateness.append(time.perf_counter() - planned)
        big.service.tick()
    worker.join()
    assert done["status"] == 200 and done["results"] == 1455
    assert done["seconds"] < 10
    assert max(lateness) < 0.3, f"main loop delayed by {max(lateness):.2f} s"


def test_concurrent_library_checks_both_succeed(big):
    tracks = big.playlist(300)
    results = []
    threads = [threading.Thread(target=lambda: results.append(
        big.api.call("POST", "/api/library/match", {"tracks": tracks}))) for _ in range(3)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    assert [status for status, _ in results] == [200, 200, 200]
    assert results[0][1] == results[1][1] == results[2][1]


# Searches that receive nothing at all #

def empty_round(env):
    """Finish the current search with no results at all."""
    run_engine(env, 1)


def test_a_run_of_empty_searches_pauses_instead_of_marking_songs_not_found(big):
    job_id = create(big, NEW_SONGS)
    engine = big.service.engine
    big.service.tick()
    for _ in range(3):
        empty_round(big)                          # three searches, nothing at all received
    tracks = big.service.db.job_tracks(job_id)
    retried = [track for track in tracks if (track.get("meta") or {}).get("empty_retry")]
    assert len(retried) == 3
    assert all(track["state"] == "missing" for track in retried)
    assert not [track for track in tracks if track["state"] == "not_found"]
    assert "may not be delivering search results" in engine.message
    assert "Searching paused" in engine.message
    sent = len(big.core.sent)
    for _ in range(5):                            # paused: no new search
        big.service.engine._last_auto_search = 0
        big.service.tick()
    assert len(big.core.sent) == sent
    plan = big.api.call("GET", f"/api/jobs/{job_id}/review")[1]
    assert "may not be delivering" in (plan["progress"]["message"] or "")

    engine._empty_pause_until = 0                 # the pause is over
    big.service.tick()
    probe = searching_tracks(big)[0]
    assert probe["id"] not in {track["id"] for track in retried}, "another song is tried first"
    answer(big, probe)
    run_engine(big, 1)
    assert engine.message is None and engine._empty == []
    for _ in range(40):                           # the rest, including the retried songs, are searched again
        for track in searching_tracks(big):
            answer(big, track)
        run_engine(big, 1)
        if big.service.db.get_job(job_id)["status"] == "review":
            break
    assert big.service.db.get_job(job_id)["status"] == "review"
    assert states(big, job_id) == {"ready": len(NEW_SONGS)}


def test_songs_nobody_shares_are_still_found_missing_eventually(big):
    job_id = create(big, NEW_SONGS[:4])
    engine = big.service.engine
    big.service.tick()
    for _ in range(30):
        engine._empty_pause_until = 0
        empty_round(big)
        if big.service.db.get_job(job_id)["status"] == "review":
            break
    assert big.service.db.get_job(job_id)["status"] == "review", "the analysis always finishes"
    tracks = big.service.db.job_tracks(job_id)
    assert [track["state"] for track in tracks] == ["not_found"] * 4
    assert all("also on a second search" in track["detail"] for track in tracks if (track.get("meta") or {}).get(
        "empty_retry"))


def test_results_that_are_all_filtered_out_are_not_an_empty_search(big):
    job_id = create(big, NEW_SONGS[:4])
    big.service.tick()
    for _ in range(6):
        for track in searching_tracks(big):         # only a video: received, but dropped
            big.events.emit("file-search-response", search_response(track["search_token"], "v", [
                (f"Music\\x\\{track['title']}.mp4", 90 * MB, {1: 200})]))
        run_engine(big, 1)
    assert big.service.engine._empty == []
    assert states(big, job_id) == {"not_found": 4}


def test_an_empty_run_never_changes_a_cancelled_job(big):
    first = create(big, NEW_SONGS[:2])
    big.service.tick()
    for _ in range(2):
        empty_round(big)
    assert states(big, first) == {"not_found": 2}
    big.api.call("POST", f"/api/jobs/{first}/action", {"action": "cancel"})
    second = create(big, NEW_SONGS[2:5])
    for _ in range(3):
        empty_round(big)
    assert states(big, first) == {"not_found": 2}, "the cancelled job keeps its results"
    assert all((track.get("meta") or {}).get("empty_retry") for track in big.service.db.job_tracks(second)[:1])


def test_engine_constants_are_sane():
    """Guards against accidentally loosening the empty-search and main-thread limits."""
    assert jobs_module.EMPTY_STREAK >= 3
    assert jobs_module.MATCH_BUDGET_S <= 0.1
