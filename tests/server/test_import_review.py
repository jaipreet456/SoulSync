"""Playlist import completeness in the review: incomplete imports can't be confirmed unknowingly,
missing tracks can be added later, and big playlists stay small on the wire."""

import json

from test_review import CD, HIRES, MB, analyse, by_title, nothing_downloaded, plan, search_response, searching
from test_service import run_engine
from test_unified_service import two  # noqa: F401  (fixture)

COMPLETE = {"source": "api", "complete": True, "reported_total": 2, "retrieved": 2, "duplicates": 0,
            "message": "Complete: all 2 tracks imported"}
PARTIAL = {"source": "page", "complete": False, "at_least": 301, "retrieved": 1, "next_offset": 300,
           "failed_pages": [], "message": "Incomplete: 1 tracks imported; the playlist has at least 301",
           "note": "Apple's public page only lists the first 300 tracks"}
NEW_SONG = {"title": "New Song", "artists": ["New Artist"], "album": "New Album", "duration_ms": 240_000,
            "apple_id": "2001", "position": 1}
LATER = {"title": "Later Song", "artists": ["Later Artist"], "duration_ms": 200_000, "apple_id": "2002",
         "position": 2}


def create(env, tracks, report):
    status, job = env.api.call("POST", "/api/jobs", {"name": "Import", "tracks": tracks, "review": True,
                                                       "meta": {"import": report}})
    assert status == 200
    return job["id"]


def finish_analysis(env, job_id, answers):
    for _ in range(40):
        env.service.tick()
        for title, responses in answers.items():
            track = searching(env, title)
            if track is not None:
                for user, files in responses:
                    env.events.emit("file-search-response", search_response(track["search_token"], user, files))
        run_engine(env, 1)
        if env.service.db.get_job(job_id)["status"] == "review":
            return
    raise AssertionError("analysis did not finish")


ANSWERS = {"New Song": [("hires", [HIRES]), ("cd", [CD])],
           "Later Song": [("cd", [("Music\\Later Artist\\Later Song.flac", 25 * MB, {1: 200, 4: 44100, 5: 16})])]}


def test_complete_import_confirms_normally(two):
    job_id = create(two, [NEW_SONG], dict(COMPLETE, reported_total=1, retrieved=1))
    finish_analysis(two, job_id, ANSWERS)
    body = plan(two, job_id)
    assert body["import"]["complete"] is True and body["import"]["reported_total"] == 1
    status, _ = two.api.call("POST", f"/api/jobs/{job_id}/confirm")
    assert status == 200 and two.service.db.get_job(job_id)["status"] == "running"


def test_incomplete_import_blocks_confirm_until_explicitly_accepted(two):
    job_id = create(two, [NEW_SONG], PARTIAL)
    finish_analysis(two, job_id, ANSWERS)
    body = plan(two, job_id)
    assert body["import"]["complete"] is False and body["import"]["at_least"] == 301
    status, error = two.api.call("POST", f"/api/jobs/{job_id}/confirm")
    assert status == 409 and "at least 301" in error["error"] and "Retrieve the missing tracks" in error["error"]
    assert two.service.db.get_job(job_id)["status"] == "review"
    nothing_downloaded(two)

    status, _ = two.api.call("POST", f"/api/jobs/{job_id}/confirm", {"accept_incomplete": True})
    assert status == 200
    job = two.service.db.get_job(job_id)
    assert job["status"] == "running" and "at least 301" in job["meta"]["accepted_incomplete_import"]["message"]


def test_missing_tracks_added_later_are_analysed_then_the_import_is_complete(two):
    job_id = create(two, [NEW_SONG], PARTIAL)
    finish_analysis(two, job_id, ANSWERS)
    assert plan(two, job_id)["counts"]["download"] == 1

    # The re-imported playlist is sent whole; the entry the job already has is recognised
    status, body = two.api.call("POST", f"/api/jobs/{job_id}/tracks", {
        "tracks": [NEW_SONG, LATER], "import": dict(COMPLETE)})
    assert status == 200 and body["added"] == 1
    assert body["plan"]["job"]["status"] == "analyzing" and body["plan"]["import"]["complete"] is True
    assert body["plan"]["counts"]["total"] == 2 and body["plan"]["counts"]["pending"] == 1
    nothing_downloaded(two)

    finish_analysis(two, job_id, ANSWERS)
    body = plan(two, job_id)
    assert body["counts"]["download"] == 2 and body["size"]["total"] == 115 * MB
    assert [t["position"] for t in body["tracks"]] == [1, 2]
    assert two.api.call("POST", f"/api/jobs/{job_id}/confirm")[0] == 200


def test_adding_the_same_tracks_again_adds_nothing_and_keeps_repeats(two):
    repeat = dict(NEW_SONG, position=3, duplicate_of=1, selected=False)
    job_id = create(two, [NEW_SONG, LATER, repeat], COMPLETE)
    status, body = two.api.call("POST", f"/api/jobs/{job_id}/tracks",
                                {"tracks": [NEW_SONG, LATER, repeat], "import": COMPLETE})
    assert status == 200 and body["added"] == 0
    tracks = two.service.db.job_tracks(job_id)
    assert len(tracks) == 3
    assert tracks[2]["state"] == "skipped" and tracks[2]["detail"] == "Duplicate of #1 in the playlist"


def test_tracks_cannot_be_added_after_downloading_started(two):
    job_id = create(two, [NEW_SONG], COMPLETE)
    finish_analysis(two, job_id, ANSWERS)
    two.api.call("POST", f"/api/jobs/{job_id}/confirm")
    status, error = two.api.call("POST", f"/api/jobs/{job_id}/tracks", {"tracks": [LATER]})
    assert status == 400 and "before downloading" in error["error"]


def test_an_import_report_without_complete_is_not_trusted(two):
    job_id = create(two, [NEW_SONG], {"retrieved": 1})
    assert two.service.db.get_job(job_id)["meta"]["import"]["complete"] is False


def test_a_1455_track_review_stays_small_and_counts_every_track(two):
    tracks = [{"title": f"Song {i}", "artists": [f"Artist {i % 300}"], "album": f"Album {i % 500}",
               "duration_ms": 200_000 + i, "apple_id": str(10_000 + i), "position": i + 1,
               "artwork": "https://img.example/120x120bb.jpg"} for i in range(1455)]
    tracks[700] = dict(tracks[3], position=701, duplicate_of=4, selected=False)
    report = {"source": "api", "complete": True, "reported_total": 1455, "retrieved": 1455, "duplicates": 1}
    job_id = create(two, tracks, report)
    db = two.service.db
    cand = {"user": "u", "path": "Music\\A\\B\\01 Song.flac", "size": 30 * MB, "label": "FLAC 16/44.1",
            "score": 50, "reasons": ["lossless"], "free_slot": True, "queue": 0,
            "quality": {"kind": "lossless", "sample_rate": 44100, "bit_depth": 16, "duration": 200}}
    for row in db.job_tracks(job_id):
        if row["state"] == "skipped":
            continue
        pool = [dict(cand, user=f"user{n}") for n in range(13)]
        db.update("job_tracks", row["id"], {"state": "ready", "candidates": pool[:5],
                                            "meta": dict(row["meta"], pool=pool)})
    db.update("jobs", job_id, {"status": "review"})
    body = plan(two, job_id)
    assert body["counts"]["total"] == 1455 and body["counts"]["download"] == 1454 and body["counts"]["skipped"] == 1
    assert body["import"]["reported_total"] == 1455 and body["import"]["complete"] is True
    by_position = {t["position"]: t for t in body["tracks"]}
    assert len(by_position) == 1455 and by_position[701]["duplicate_of"] == 4
    assert by_position[701]["category"] == "skipped" and by_position[4]["category"] == "download"
    assert body["size"]["total"] == 1454 * 30 * MB
    assert len(json.dumps(body)) < 1_500_000, "no per-track candidate lists in the plan"
