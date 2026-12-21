"""End-to-end tests of the bridge through its HTTP API with a fake Nicotine+ core."""

import json
import os
import socket
import urllib.error
import urllib.request

import pytest

from fakes import FakeCore, FakeEvents, search_response
from pynicotine.transfers import TransferStatus
from ssbridge import downloads as dl
from ssbridge.paths import MARKER_NAME
from ssbridge.service import Service

MB = 1024 * 1024


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class Client:

    def __init__(self, port, token):
        self.base = f"http://127.0.0.1:{port}"
        self.token = token

    def call(self, method, path, body=None, auth=True):
        data = json.dumps(body).encode() if body is not None else None
        request = urllib.request.Request(self.base + path, data=data, method=method)
        request.add_header("Content-Type", "application/json")
        if auth:
            request.add_header("Authorization", f"Bearer {self.token}")
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                return response.status, json.loads(response.read())
        except urllib.error.HTTPError as error:
            return error.code, json.loads(error.read())


@pytest.fixture
def env(tmp_path, audio_factory):
    library = tmp_path / "soulseek"
    audio_factory(str(library / "Radiohead" / "In Rainbows" / "03 - Nude.flac"), seconds=3,
                  tags={"artist": "Radiohead", "album": "In Rainbows", "title": "Nude"})
    data = tmp_path / "data"
    incomplete = tmp_path / "incomplete"
    incomplete.mkdir()
    port = free_port()

    core = FakeCore(str(incomplete))
    events = FakeEvents()
    service = Service(core, events, data_dir=str(data))
    service.settings.update({"dest_root": str(library / "SoulSync-Test"), "min_free_gb": 5.0,
                             "search_wait_s": 5.0, "search_interval_s": 3.0}, from_api=False)
    service.settings._values["library_roots"] = [str(library)]
    service.settings._values["api_port"] = port
    service.start()
    service.library._thread.join(10)

    sample = audio_factory(str(tmp_path / "src" / "sample.flac"), seconds=12,
                           tags={"artist": "Tag Artist", "album": "Tag Album", "title": "Tag Title"})
    fake320 = audio_factory(str(tmp_path / "src" / "fake.flac"), seconds=12, via_mp3="128k")

    class Env:
        pass

    result = Env()
    result.service, result.core, result.events = service, core, events
    result.library, result.dest = library, library / "SoulSync-Test"
    result.api = Client(port, service.token)
    result.sample, result.fake = sample, fake320
    result.hook = service.on_download_finished
    yield result
    service.stop()


def library_snapshot(library):
    state = {}
    for dirpath, dirnames, filenames in os.walk(library):
        if "SoulSync-Test" in dirpath.split(os.sep):
            continue
        for name in filenames:
            path = os.path.join(dirpath, name)
            state[path] = os.stat(path).st_mtime_ns
    return state


def test_auth_and_ping(env):
    status, body = env.api.call("GET", "/api/ping", auth=False)
    assert status == 200 and body["app"] == "soulsync-bridge"
    status, _ = env.api.call("GET", "/api/status", auth=False)
    assert status == 401
    bad = Client(env.api.base.rsplit(":", 1)[1], "wrong-token")
    bad.base = env.api.base
    assert bad.call("GET", "/api/status")[0] == 401
    status, body = env.api.call("GET", "/api/status")
    assert status == 200 and body["nicotine"]["logged_in"] is True
    assert body["dest_problems"] == []


def test_destination_created_with_marker(env):
    assert (env.dest / MARKER_NAME).exists()


def test_settings_validation(env):
    status, body = env.api.call("PUT", "/api/settings", {"settings": {"min_free_gb": 1}})
    assert status == 400 and "between" in body["error"]
    status, body = env.api.call("PUT", "/api/settings", {"settings": {"dest_root": str(env.library)}})
    assert status == 400
    status, body = env.api.call("PUT", "/api/settings",
                                {"settings": {"dest_root": str(env.library / "Radiohead")}})
    assert status == 400
    status, body = env.api.call("PUT", "/api/settings", {"settings": {"library_roots": ["/"]}})
    assert status == 400
    status, body = env.api.call("PUT", "/api/settings", {"settings": {"file_template": "{track} - {title}"}})
    assert status == 200 and body["settings"]["file_template"] == "{track} - {title}"
    status, body = env.api.call("PUT", "/api/settings", {"settings": {"file_template": "../{title}"}})
    assert status == 400


def test_manual_search_download_and_organise(env):
    before = library_snapshot(env.library)
    status, search = env.api.call("POST", "/api/search", {"query": "tag artist"})
    assert status == 200
    token = search["id"]
    assert token in env.core.search.allowed
    # Nicotine+'s own GUI must not see our search
    assert token not in env.core.search.searches

    msg = search_response(token, "peer1", [
        ("Music\\Tag Artist\\Tag Album\\01 - Tag Title.flac", 2 * MB, {1: 12, 4: 44100, 5: 16}),
        ("Music\\Tag Artist\\video.mp4", 50 * MB, {}),
        ("Music\\Tag Artist\\cover.jpg", 1000, {}),
    ], locked_files=[("Music\\Tag Artist\\locked.flac", 2 * MB, {})])
    env.events.emit("file-search-response", msg)

    status, body = env.api.call("GET", f"/api/search/{token}?since=0")
    assert status == 200
    results = body["results"]
    assert [r["filename"] for r in results] == ["01 - Tag Title.flac", "locked.flac"]
    assert body["search"]["dropped"]["video"] == 1 and body["search"]["dropped"]["non_audio"] == 1
    assert results[1]["locked"] is True
    assert results[0]["quality"]["kind"] == "lossless"

    item = results[0]
    status, body = env.api.call("POST", "/api/downloads", {"items": [item]})
    assert status == 200 and not body["errors"]
    record_id = body["created"][0]["id"]
    transfer = env.core.downloads.transfers["peer1" + item["path"]]
    # Per-download folder inside the SoulSync destination; global setting untouched
    assert transfer.folder_path == os.path.join(str(env.dest), ".incoming", str(record_id))

    env.core.downloads.progress("peer1", item["path"], MB)
    env.service.tick()
    status, body = env.api.call("GET", "/api/downloads")
    record = next(d for d in body["downloads"] if d["id"] == record_id)
    assert record["status"] == "downloading" and 0.4 < record["progress"] < 0.6

    env.core.downloads.finish("peer1", item["path"], env.sample, env.hook)
    wait_for(lambda: env.service.downloads.get(record_id)["status"] == dl.COMPLETED)
    record = env.service.downloads.get(record_id)
    assert record["final_path"] == os.path.join(str(env.dest), "Tag Artist", "Tag Album", "Tag Title.flac")
    assert os.path.isfile(record["final_path"])
    assert not os.path.exists(os.path.join(str(env.dest), ".incoming", str(record_id)))
    assert library_snapshot(env.library) == before


def test_second_download_of_same_name_does_not_overwrite(env):
    target_dir = env.dest / "Tag Artist" / "Tag Album"
    target_dir.mkdir(parents=True)
    (target_dir / "Tag Title.flac").write_text("existing")
    item = {"user": "peer2", "path": "x\\Tag Title.flac", "size": 2 * MB, "attrs": {}}
    status, body = env.api.call("POST", "/api/downloads", {"items": [item]})
    record_id = body["created"][0]["id"]
    env.core.downloads.finish("peer2", item["path"], env.sample, env.hook)
    wait_for(lambda: env.service.downloads.get(record_id)["status"] == dl.COMPLETED)
    assert (target_dir / "Tag Title.flac").read_text() == "existing"
    assert (target_dir / "Tag Title (2).flac").exists()


def test_video_download_refused(env):
    status, body = env.api.call("POST", "/api/downloads",
                                {"items": [{"user": "p", "path": "a\\b.mkv", "size": 10}]})
    assert status == 200 and body["errors"] and not body["created"]


def test_disk_guard_holds_downloads(env, monkeypatch):
    monkeypatch.setattr(dl, "free_bytes", lambda path: 5 * 1024 ** 3 + 10 * MB)
    item = {"user": "peer3", "path": "x\\Big.flac", "size": 50 * MB, "attrs": {}}
    status, body = env.api.call("POST", "/api/downloads", {"items": [item]})
    record = body["created"][0]
    assert record["status"] == "waiting_space"
    assert "peer3x\\Big.flac" not in env.core.downloads.transfers

    monkeypatch.setattr(dl, "free_bytes", lambda path: 50 * 1024 ** 3)
    env.service.tick()
    assert env.service.downloads.get(record["id"])["status"] == "queued"

    # Space drops below the minimum while downloading -> paused, then resumed
    env.core.downloads.progress("peer3", item["path"], MB)
    monkeypatch.setattr(dl, "free_bytes", lambda path: 4 * 1024 ** 3)
    env.service.tick()
    assert env.service.downloads.get(record["id"])["status"] == "paused"
    assert env.core.downloads.transfers["peer3" + item["path"]].status == TransferStatus.PAUSED
    monkeypatch.setattr(dl, "free_bytes", lambda path: 50 * 1024 ** 3)
    env.service.tick()
    assert env.service.downloads.get(record["id"])["status"] == "queued"


def test_cancel_and_retry(env):
    item = {"user": "peer4", "path": "x\\Song.flac", "size": MB, "attrs": {}}
    record_id = env.api.call("POST", "/api/downloads", {"items": [item]})[1]["created"][0]["id"]
    status, body = env.api.call("POST", "/api/downloads/action", {"action": "cancel", "ids": [record_id]})
    assert body["results"][str(record_id)] is True
    assert env.service.downloads.get(record_id)["status"] == "cancelled"
    assert "peer4x\\Song.flac" not in env.core.downloads.transfers
    status, body = env.api.call("POST", "/api/downloads/action", {"action": "retry", "ids": [record_id]})
    assert env.service.downloads.get(record_id)["status"] == "queued"


def wait_for(predicate, timeout=60):
    import time
    end = time.time() + timeout
    while time.time() < end:
        if predicate():
            return
        time.sleep(0.1)
    raise AssertionError("condition not met in time")


def run_engine(env, seconds):
    """Advance the engine, faking elapsed time for search waits."""
    import time
    for _ in range(seconds):
        for track in env.service.db.query("SELECT * FROM job_tracks WHERE state = 'searching'"):
            env.service.db.update("job_tracks", track["id"], {"search_started": time.time() - 3600})
        env.service.engine._last_auto_search = 0
        env.service.tick()


def confirm(env, job_id):
    """The user's "Download" on a finished review."""
    status, body = env.api.call("POST", f"/api/jobs/{job_id}/confirm", {})
    assert status == 200, body
    return body


def test_playlist_job_end_to_end(env, monkeypatch):
    tracks = [
        {"title": "Nude", "artists": ["Radiohead"], "album": "In Rainbows", "duration_ms": 3000},
        {"title": "Tag Title", "artists": ["Tag Artist"], "album": "Tag Album - Single", "duration_ms": 12000},
        {"title": "Unwanted", "artists": ["X"], "selected": False},
    ]
    status, job = env.api.call("POST", "/api/jobs", {"name": "Test", "source_url": "https://x", "tracks": tracks})
    assert status == 200
    job_id = job["id"]

    env.service.tick()  # match against library
    status, job = env.api.call("GET", f"/api/jobs/{job_id}")
    states = {t["title"]: t["state"] for t in job["tracks"]}
    assert states == {"Nude": "existing", "Tag Title": "searching", "Unwanted": "skipped"}

    track = next(t for t in env.service.db.job_tracks(job_id) if t["title"] == "Tag Title")
    token = track["search_token"]
    good = "Music\\Tag Artist\\Tag Album\\01 - Tag Title.flac"
    fake = "Share\\Tag Artist\\Tag Album\\01 Tag Title.flac"
    env.events.emit("file-search-response", search_response(token, "fakepeer", [
        (fake, 3 * MB, {1: 12, 4: 96000, 5: 24}),    # claims hi-res: ranked first
    ]))
    env.events.emit("file-search-response", search_response(token, "goodpeer", [
        (good, 2 * MB, {1: 12, 4: 44100, 5: 16}),
        ("Music\\Tag Artist\\Live\\Tag Title (Live).flac", 2 * MB, {1: 12}),
        ("Music\\Tag Artist\\clip\\Tag Title.mp4", 20 * MB, {1: 12}),
    ]))
    run_engine(env, 1)
    assert not env.core.downloads.transfers, "nothing before the confirmation"
    confirm(env, job_id)
    run_engine(env, 1)
    track = env.service.db.get_track(track["id"])
    assert track["state"] == "downloading"
    assert [c["user"] for c in track["candidates"]] == ["fakepeer", "goodpeer"]

    # First candidate turns out to be a transcode -> rejected + quarantined
    env.core.downloads.finish("fakepeer", fake, env.fake, env.hook)
    wait_for(lambda: env.service.downloads.get(track["download_id"])["status"] == dl.REJECTED)
    rejected = env.service.downloads.get(track["download_id"])
    assert ".quarantine" in rejected["final_path"]
    assert env.service.db.is_blocked("fakepeer", fake)

    run_engine(env, 2)
    track = env.service.db.get_track(track["id"])
    assert track["state"] == "downloading" and track["cand_index"] == 1
    env.core.downloads.finish("goodpeer", good, env.sample, env.hook)
    wait_for(lambda: env.service.downloads.get(track["download_id"])["status"] == dl.COMPLETED)
    run_engine(env, 1)

    status, job = env.api.call("GET", f"/api/jobs/{job_id}")
    assert job["status"] == "completed"
    assert job["counts"]["existing"] == 1 and job["counts"]["completed"] == 1 and job["counts"]["skipped"] == 1
    final = env.service.downloads.get(track["download_id"])["final_path"]
    # Playlist metadata decides the folders; " - Single" suffix removed
    assert final == os.path.join(str(env.dest), "Tag Artist", "Tag Album", "Tag Title.flac")


def test_playlist_queue_timeout_moves_to_next_candidate(env):
    tracks = [{"title": "Tag Title", "artists": ["Tag Artist"], "album": "A", "duration_ms": 12000}]
    job_id = env.api.call("POST", "/api/jobs", {"name": "T", "tracks": tracks})[1]["id"]
    env.service.tick()
    track = env.service.db.job_tracks(job_id)[0]
    env.events.emit("file-search-response", search_response(track["search_token"], "slow", [
        ("M\\Tag Artist\\A\\Tag Title.flac", 2 * MB, {1: 12, 4: 44100, 5: 16})], free=True))
    env.events.emit("file-search-response", search_response(track["search_token"], "other", [
        ("N\\Tag Artist\\A\\Tag Title.flac", 2 * MB, {1: 12, 4: 44100, 5: 16})], free=False, queue=5))
    run_engine(env, 1)
    confirm(env, job_id)
    run_engine(env, 1)
    track = env.service.db.get_track(track["id"])
    first = env.service.downloads.get(track["download_id"])
    assert first["user"] == "slow"

    # Pretend it has been queued for longer than the timeout
    env.service.downloads.active[first["id"]]["queued_since"] = 0
    run_engine(env, 2)
    assert env.service.downloads.get(first["id"])["status"] == dl.FAILED
    assert "slowM\\Tag Artist\\A\\Tag Title.flac" not in env.core.downloads.transfers
    track = env.service.db.get_track(track["id"])
    assert track["state"] == "downloading" and track["cand_index"] == 1

    # Cancelling the job cancels the active download
    status, body = env.api.call("POST", f"/api/jobs/{job_id}/action", {"action": "cancel"})
    assert body["status"] == "cancelled"
    assert env.service.downloads.get(track["download_id"])["status"] == dl.CANCELLED


def test_library_match_endpoint(env):
    status, body = env.api.call("POST", "/api/library/match", {"tracks": [
        {"title": "Nude", "artists": ["Radiohead"], "duration_ms": 3000},
        {"title": "Airbag", "artists": ["Radiohead"]},
    ]})
    assert [r["status"] for r in body["results"]] == ["existing", "missing"]


def test_job_survives_service_restart(env, tmp_path):
    tracks = [{"title": "Something", "artists": ["Someone"]}]
    job_id = env.api.call("POST", "/api/jobs", {"name": "Persist", "tracks": tracks})[1]["id"]
    env.service.stop()
    again = Service(env.core, env.events, data_dir=env.service.data_dir, start_api=False)
    assert again.db.get_job(job_id)["status"] == "analyzing"
    again.db.close()
