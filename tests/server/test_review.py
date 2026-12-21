"""Pre-download review: analyse a playlist, show sizes and space, download only after confirmation."""

import os

import pytest

from drives import FakeProbe
from fakes import FakeCore, FakeEvents, search_response
from ssbridge import downloads as dl
from ssbridge import jobs as jobs_module
from ssbridge.paths import MARKER_NAME
from ssbridge.service import Service
from test_service import run_engine
from test_unified_service import two  # noqa: F401  (fixture)

MB = 1024 * 1024
GB = 1024 ** 3

HIRES = ("Music\\New Artist\\New Album\\01 - New Song.flac", 90 * MB, {1: 240, 4: 96000, 5: 24})
CD = ("Music\\New Artist\\New Album (CD)\\01 New Song.flac", 30 * MB, {1: 240, 4: 44100, 5: 16})
MP3 = ("Music\\New Artist\\New Album\\01 New Song.mp3", 9 * MB, {0: 320, 1: 240})
VIDEO = ("Music\\New Artist\\clip\\New Song.mp4", 200 * MB, {1: 240})

PLAYLIST = [
    {"title": "Supermarket Flowers", "artists": ["Ed Sheeran"], "album": "÷", "duration_ms": 3000},
    {"title": "New Song", "artists": ["New Artist"], "album": "New Album", "duration_ms": 240_000},
    {"title": "Ghost Track Nobody Shares", "artists": ["Nobody"], "duration_ms": 200_000},
    {"title": "Something (Remastered 2009)", "artists": ["The Beatles"], "duration_ms": 3000},
]


def searching(env, title):
    return next((t for t in env.service.db.query("SELECT * FROM job_tracks WHERE state = 'searching'")
                 if t["title"] == title), None)


def analyse(env, playlist=PLAYLIST, answers=None):
    """Create a job under review and answer its searches. *answers*: title -> [(user, files)]."""
    answers = answers if answers is not None else {"New Song": [("hires", [HIRES]), ("cd", [CD, VIDEO]),
                                                                ("mp3", [MP3])]}
    status, job = env.api.call("POST", "/api/jobs", {"name": "Review", "tracks": playlist, "review": True})
    assert status == 200 and job["status"] == "analyzing"
    for _ in range(40):
        env.service.tick()
        for title, responses in answers.items():
            track = searching(env, title)
            if track is not None:
                for user, files in responses:
                    env.events.emit("file-search-response", search_response(track["search_token"], user, files))
        run_engine(env, 1)
        if env.service.db.get_job(job["id"])["status"] == "review":
            break
    return job["id"]


def plan(env, job_id):
    status, body = env.api.call("GET", f"/api/jobs/{job_id}/review")
    assert status == 200
    return body


def by_title(body):
    return {track["title"]: track for track in body["tracks"]}


def nothing_downloaded(env):
    assert not env.core.downloads.transfers, "no transfer may be queued in Nicotine+"
    assert env.api.call("GET", "/api/downloads")[1]["downloads"] == []
    assert sorted(os.listdir(env.dest)) == [MARKER_NAME]


def test_analysis_never_downloads_and_review_shows_breakdown_and_space(two):
    job_id = analyse(two)
    body = plan(two, job_id)
    assert body["job"]["status"] == "review"
    assert body["counts"] == {"total": 4, "available": 1, "download": 1, "not_found": 1, "not_checked": 0, "possible": 1,
                              "skipped": 0, "pending": 0, "downloading": 0, "downloaded": 0, "other": 0}
    tracks = by_title(body)
    assert tracks["Supermarket Flowers"]["category"] == "available"
    assert tracks["Supermarket Flowers"]["match"]["location"] == "SSD"
    new = tracks["New Song"]
    # Quality hierarchy preserved (hi-res first), video excluded
    assert new["chosen"]["user"] == "hires" and new["chosen"]["exact"] is True and new["chosen"]["size"] == 90 * MB
    assert "pool" not in new and new["pool_size"] == 3, "candidate lists are fetched per track"
    status, candidates = two.api.call("GET", f"/api/jobs/{job_id}/tracks/{new['id']}/candidates")
    assert status == 200 and candidates["chosen"] == 0
    assert [cand["user"] for cand in candidates["pool"]] == ["hires", "cd", "mp3"]
    assert candidates["pool"][0]["size"] == 90 * MB and candidates["pool"][0]["exact"] is True
    assert body["size"]["exact"] == 90 * MB and body["size"]["estimated"] == 0 and body["size"]["total"] == 90 * MB
    space = body["space"]
    assert space["ok"] and space["drive"] == "HDD" and space["min_free"] == 5 * GB
    assert space["free"] == 500 * GB and space["after"] == 500 * GB - 90 * MB
    assert body["progress"] == {"analysed": 4, "total": 4, "searching": None, "eta_s": 0, "message": None}
    assert body["import"] is None, "jobs created without an import report (older apps) are not blocked"
    nothing_downloaded(two)


def test_changing_candidate_or_quality_updates_the_total(two):
    job_id = analyse(two)
    track_id = by_title(plan(two, job_id))["New Song"]["id"]

    status, _ = two.api.call("POST", f"/api/jobs/{job_id}/tracks/{track_id}/action",
                             {"action": "choose", "candidate": 1})
    assert status == 200
    body = plan(two, job_id)
    assert by_title(body)["New Song"]["chosen"]["user"] == "cd" and body["size"]["total"] == 30 * MB
    # Fallbacks keep the ranking order after the user's choice
    track = two.service.db.get_track(track_id)
    assert [cand["user"] for cand in track["candidates"]] == ["cd", "hires", "mp3"]

    body = two.api.call("POST", f"/api/jobs/{job_id}/quality", {"ceiling": "lossy"})[1]
    assert by_title(body)["New Song"]["chosen"]["user"] == "mp3" and body["size"]["total"] == 9 * MB
    assert body["size"]["max_total"] == 9 * MB, "candidates above the ceiling are not fallbacks either"
    status, error = two.api.call("POST", f"/api/jobs/{job_id}/tracks/{track_id}/action",
                                 {"action": "choose", "candidate": 0})
    assert status == 400 and "quality limit" in error["error"]

    # The pick (CD) was above the "lossy" limit, so it was dropped: back to the best candidate
    body = two.api.call("POST", f"/api/jobs/{job_id}/quality", {"ceiling": "best"})[1]
    assert by_title(body)["New Song"]["chosen"]["user"] == "hires"
    # A pick that stays within the new limit is kept
    two.api.call("POST", f"/api/jobs/{job_id}/tracks/{track_id}/action", {"action": "choose", "candidate": 1})
    body = two.api.call("POST", f"/api/jobs/{job_id}/quality", {"ceiling": "lossless"})[1]
    assert by_title(body)["New Song"]["chosen"]["user"] == "cd" and body["size"]["max_total"] == 30 * MB
    body = two.api.call("POST", f"/api/jobs/{job_id}/quality", {"ceiling": "best"})[1]
    assert by_title(body)["New Song"]["chosen"]["user"] == "cd"
    assert body["size"]["total"] == 30 * MB and body["size"]["max_total"] == 90 * MB, \
        "the space check assumes the largest fallback"
    nothing_downloaded(two)


def test_unknown_size_is_estimated_and_marked(two):
    answers = {"New Song": [("nosize", [("Music\\New Artist\\New Album\\01 New Song.flac", 0,
                                         {1: 240, 4: 44100, 5: 16})])]}
    job_id = analyse(two, PLAYLIST[1:2], answers)
    body = plan(two, job_id)
    chosen = by_title(body)["New Song"]["chosen"]
    assert chosen["exact"] is False and 20 * MB < chosen["size"] < 30 * MB
    assert body["size"]["exact"] == 0 and body["size"]["estimated"] == chosen["size"]
    assert body["size"]["estimated_tracks"] == 1


def test_confirm_is_blocked_by_the_reserve_and_rechecked_on_confirm(two, monkeypatch):
    job_id = analyse(two)
    free = {"value": 5 * GB + 50 * MB}      # 90 MB needed: would leave less than 5 GB
    monkeypatch.setattr(dl, "free_bytes", lambda path: free["value"])
    body = plan(two, job_id)
    assert body["space"]["ok"] is False and "below the 5.0 GB reserve" in body["space"]["problems"][0]

    status, error = two.api.call("POST", f"/api/jobs/{job_id}/confirm")
    assert status == 409 and "reserve" in error["error"]
    assert two.service.db.get_job(job_id)["status"] == "review"
    two.service.tick()
    nothing_downloaded(two)

    # Space was available when the screen was shown, but is gone at the moment of confirming
    free["value"] = 500 * GB
    assert plan(two, job_id)["space"]["ok"] is True
    free["value"] = 5 * GB
    assert two.api.call("POST", f"/api/jobs/{job_id}/confirm")[0] == 409

    free["value"] = 500 * GB
    status, body = two.api.call("POST", f"/api/jobs/{job_id}/confirm")
    assert status == 200 and body["job"]["status"] == "running"
    two.service.tick()
    queued = two.api.call("GET", "/api/downloads")[1]["downloads"]
    assert [(d["user"], d["origin"]) for d in queued] == [("hires", "playlist")]
    assert len(two.core.downloads.transfers) == 1


def test_confirm_skips_tracks_that_arrived_in_the_library_meanwhile(two, audio_factory):
    job_id = analyse(two)
    audio_factory(str(two.music / "New Artist" / "New Album" / "01 New Song.flac"), seconds=240,
                  tags={"artist": "New Artist", "album": "New Album", "title": "New Song"})
    two.service.library._scan()
    status, body = two.api.call("POST", f"/api/jobs/{job_id}/confirm")
    assert status == 200
    assert by_title(body)["New Song"]["category"] == "available"
    two.service.tick()
    nothing_downloaded(two)
    assert two.service.db.get_job(job_id)["status"] == "completed"


@pytest.mark.parametrize("when", ["analyzing", "review"])
def test_cancel_writes_and_downloads_nothing(two, when):
    if when == "analyzing":
        job_id = two.api.call("POST", "/api/jobs", {"name": "R", "tracks": PLAYLIST, "review": True})[1]["id"]
        two.service.tick()
        assert searching(two, "New Song") is not None
    else:
        job_id = analyse(two)
    status, job = two.api.call("POST", f"/api/jobs/{job_id}/action", {"action": "cancel"})
    assert status == 200 and job["status"] == "cancelled"
    run_engine(two, 3)
    assert not two.core.search.allowed, "searches stopped"
    nothing_downloaded(two)
    assert two.api.call("POST", f"/api/jobs/{job_id}/confirm")[0] == 409


def test_retrying_a_cancelled_review_job_analyses_again(two):
    job_id = analyse(two)
    two.api.call("POST", f"/api/jobs/{job_id}/action", {"action": "cancel"})
    status, job = two.api.call("POST", f"/api/jobs/{job_id}/action", {"action": "retry_failed"})
    assert status == 200 and job["status"] == "analyzing"
    for _ in range(40):
        two.service.tick()
        track = searching(two, "New Song")
        if track is not None:
            two.events.emit("file-search-response", search_response(track["search_token"], "cd", [CD]))
        run_engine(two, 1)
        if two.service.db.get_job(job_id)["status"] == "review":
            break
    assert two.service.db.get_job(job_id)["status"] == "review", "reviewed again before anything downloads"
    assert by_title(plan(two, job_id))["New Song"]["category"] == "download"
    nothing_downloaded(two)


def test_retrying_a_cancelled_job_without_review_still_restarts_it(two):
    status, job = two.api.call("POST", "/api/jobs", {"name": "Plain", "tracks": PLAYLIST[:1]})
    two.api.call("POST", f"/api/jobs/{job['id']}/action", {"action": "cancel"})
    status, job = two.api.call("POST", f"/api/jobs/{job['id']}/action", {"action": "retry_failed"})
    assert status == 200 and job["status"] == "running"


def test_review_decisions_skip_include_and_possible_match(two):
    job_id = analyse(two)
    tracks = by_title(plan(two, job_id))
    new_id, possible_id = tracks["New Song"]["id"], tracks["Something (Remastered 2009)"]["id"]

    two.api.call("POST", f"/api/jobs/{job_id}/tracks/{new_id}/action", {"action": "skip"})
    body = plan(two, job_id)
    assert body["counts"]["download"] == 0 and body["counts"]["skipped"] == 1 and body["size"]["total"] == 0
    two.api.call("POST", f"/api/jobs/{job_id}/tracks/{new_id}/action", {"action": "include"})
    assert plan(two, job_id)["size"]["total"] == 90 * MB

    # "Download anyway" on a possible match: searched as part of the analysis, then back to review
    status, _ = two.api.call("POST", f"/api/jobs/{job_id}/tracks/{possible_id}/action", {"action": "download"})
    assert status == 200 and two.service.db.get_job(job_id)["status"] == "analyzing"
    answers = {"Something (Remastered 2009)": [
        ("beatles", [("Music\\The Beatles\\Abbey Road (2009 Remaster)\\02 Something (Remastered 2009).flac",
                      25 * MB, {1: 3, 4: 44100, 5: 16})])]}
    for _ in range(10):
        track = searching(two, "Something (Remastered 2009)")
        if track:
            two.events.emit("file-search-response", search_response(track["search_token"], *answers[
                "Something (Remastered 2009)"][0]))
        run_engine(two, 1)
    body = plan(two, job_id)
    assert body["job"]["status"] == "review"
    assert by_title(body)["Something (Remastered 2009)"]["category"] == "download"
    assert body["size"]["total"] == 115 * MB
    nothing_downloaded(two)


def test_review_survives_restart_with_choices(two, tmp_path):
    job_id = analyse(two)
    track_id = by_title(plan(two, job_id))["New Song"]["id"]
    two.api.call("POST", f"/api/jobs/{job_id}/tracks/{track_id}/action", {"action": "choose", "candidate": 1})
    two.service.stop()

    again = Service(FakeCore(str(tmp_path / "incomplete")), FakeEvents(), data_dir=str(tmp_path / "data"),
                    probe=FakeProbe({str(two.hdd): ("uuid:hdd", "hdd")}))
    try:
        body = again.engine.plan(job_id)
        assert body["job"]["status"] == "review"
        assert by_title(body)["New Song"]["chosen"]["user"] == "cd" and body["size"]["total"] == 30 * MB
    finally:
        again.stop()


def test_incomplete_folder_on_another_drive_needs_only_parallel_downloads(two, monkeypatch):
    incomplete = two.core.downloads.get_incomplete_download_folder()
    monkeypatch.setattr(dl, "same_filesystem", lambda first, second: False)
    monkeypatch.setattr(dl, "free_bytes", lambda path: 5 * GB + 100 * MB
                        if os.path.realpath(path).startswith(os.path.realpath(incomplete)) else 500 * GB)
    downloads = two.service.downloads
    space = downloads.plan_space(50 * GB, in_flight_bytes=60 * MB)
    assert space["ok"] and space["incomplete"]["needed"] == 60 * MB
    space = downloads.plan_space(50 * GB, in_flight_bytes=200 * MB)
    assert not space["ok"] and "incomplete-downloads folder" in space["problems"][0]


def test_jobs_without_review_still_start_downloading(two):
    status, job = two.api.call("POST", "/api/jobs", {"name": "Old", "tracks": PLAYLIST[1:2]})
    assert job["status"] == "running"
    two.service.tick()
    track = searching(two, "New Song")
    two.events.emit("file-search-response", search_response(track["search_token"], "cd", [CD]))
    run_engine(two, 2)
    assert two.service.db.get_track(track["id"])["state"] == "downloading"


def test_arrange_candidates():
    pool = [{"user": "a", "path": "1", "quality": {"kind": "dsd"}},
            {"user": "b", "path": "2", "quality": {"kind": "hires"}},
            {"user": "c", "path": "3", "quality": {"kind": "lossless"}},
            {"user": "d", "path": "4", "quality": {"kind": "lossy"}}]
    arrange = jobs_module.arrange_candidates
    assert [c["user"] for c in arrange(pool)] == ["a", "b", "c", "d"]
    assert [c["user"] for c in arrange(pool, "lossless")] == ["c", "d"]
    assert [c["user"] for c in arrange(pool, "best", {"user": "c", "path": "3"}, 3)] == ["c", "a", "b"]
