"""Two drives end to end through the bridge API (fake Nicotine+, simulated drives)."""

import os

import pytest

from drives import FakeProbe
from fakes import FakeCore, FakeEvents, search_response
from pynicotine.transfers import TransferStatus
from ssbridge import downloads as dl
from ssbridge.paths import MARKER_NAME
from ssbridge.service import Service
from test_service import confirm, Client, free_port, run_engine, wait_for

MB = 1024 * 1024


@pytest.fixture
def two(tmp_path, audio_factory, monkeypatch):
    monkeypatch.setattr(dl, "free_bytes", lambda path: 500 * 1024 ** 3)
    ssd = tmp_path / "srv" / "soulseek"
    audio_factory(str(ssd / "SoulSync-Test" / "Ed Sheeran" / "Divide" / "Supermarket Flowers.flac"), seconds=3,
                  tags={"artist": "Ed Sheeran", "album": "Divide", "title": "Supermarket Flowers"})
    (ssd / "SoulSync-Test" / MARKER_NAME).write_text("x")
    audio_factory(str(ssd / "The Beatles" / "Abbey Road" / "02 Something.flac"), seconds=3,
                  tags={"artist": "The Beatles", "album": "Abbey Road", "title": "Something"})
    hdd = tmp_path / "mnt" / "hdd"
    music = hdd / "Music"
    music.mkdir(parents=True)
    incomplete = tmp_path / "incomplete"
    incomplete.mkdir()
    port = free_port()

    probe = FakeProbe({str(hdd): ("uuid:hdd", "hdd")})
    core, events = FakeCore(str(incomplete)), FakeEvents()
    service = Service(core, events, data_dir=str(tmp_path / "data"), probe=probe)
    service.settings.update({"library_roots": [str(ssd), str(music)], "dest_root": str(music / "SoulSync-Test"),
                             "search_wait_s": 5.0, "search_interval_s": 3.0}, from_api=False)
    service.settings._values["api_port"] = port
    service.start()
    service.library._thread.join(30)
    sample = audio_factory(str(tmp_path / "src" / "sample.flac"), seconds=12,
                           tags={"artist": "New Artist", "album": "New Album", "title": "New Song"})

    class Env:
        pass

    env = Env()
    env.service, env.core, env.events, env.probe = service, core, events, probe
    env.ssd, env.hdd, env.music, env.dest = ssd, hdd, music, music / "SoulSync-Test"
    env.api = Client(port, service.token)
    env.sample, env.hook = sample, service.on_download_finished
    yield env
    service.stop()


def test_destination_on_hdd_is_registered_and_created(two):
    settings = two.service.settings.as_dict()
    assert settings["dest_volume"] == "uuid:hdd"
    assert (two.dest / MARKER_NAME).is_file()
    status, body = two.api.call("GET", "/api/status")
    assert body["destination"]["online"] is True and body["destination"]["label"] == "HDD"


def test_playlist_track_on_ssd_is_already_in_library_without_any_download(two):
    status, body = two.api.call("POST", "/api/library/match", {"tracks": [
        {"title": "Supermarket Flowers", "artists": ["Ed Sheeran"], "duration_ms": 3000},
        {"title": "Perfect", "artists": ["Ed Sheeran"]}]})
    assert [(r["status"], r["location"]) for r in body["results"]] == [("existing", "SSD"), ("missing", None)]

    tracks = [{"title": "Supermarket Flowers", "artists": ["Ed Sheeran"], "album": "÷ (Deluxe)",
               "duration_ms": 3000}]
    job_id = two.api.call("POST", "/api/jobs", {"name": "Test", "tracks": tracks})[1]["id"]
    two.service.tick()
    job = two.api.call("GET", f"/api/jobs/{job_id}")[1]
    track = job["tracks"][0]
    assert track["state"] == "existing" and track["detail"] == "Already in library · SSD"
    assert track["meta"]["match"]["path"].endswith("Supermarket Flowers.flac")
    assert job["status"] == "review"
    assert not two.core.search.allowed and not two.core.downloads.transfers
    assert two.api.call("GET", "/api/downloads")[1]["downloads"] == []
    assert sorted(os.listdir(two.dest)) == [MARKER_NAME]


def test_possible_match_waits_for_the_users_decision(two):
    tracks = [{"title": "Something (Remastered 2009)", "artists": ["The Beatles"], "duration_ms": 3000},
              {"title": "Something", "artists": ["The Beatles"], "duration_ms": 3000}]
    job_id = two.api.call("POST", "/api/jobs", {"name": "T", "tracks": tracks})[1]["id"]
    two.service.tick()
    job = two.api.call("GET", f"/api/jobs/{job_id}")[1]
    states = [(t["state"], t["detail"].split(":")[0]) for t in job["tracks"]]
    assert states == [("possible", "Possible match · SSD"), ("existing", "Already in library · SSD")]
    assert job["status"] == "review" and job["counts"]["possible"] == 1
    assert not two.core.search.allowed, "a possible match is never downloaded automatically"

    possible = job["tracks"][0]["id"]
    status, job = two.api.call("POST", f"/api/jobs/{job_id}/tracks/{possible}/action", {"action": "have"})
    assert status == 200 and job["tracks"][0]["state"] == "existing"
    status, job = two.api.call("POST", f"/api/jobs/{job_id}/tracks/{possible}/action", {"action": "download"})
    assert job["status"] == "analyzing" and job["tracks"][0]["state"] == "missing"
    run_engine(two, 1)
    track = two.service.db.get_track(possible)
    assert track["state"] == "searching", "'Download anyway' skips the library check"


def test_same_track_in_two_playlists_is_searched_once(two):
    track = {"title": "New Song", "artists": ["New Artist"], "duration_ms": 12000}
    first = two.api.call("POST", "/api/jobs", {"name": "A", "tracks": [track]})[1]["id"]
    second = two.api.call("POST", "/api/jobs", {"name": "B", "tracks": [track]})[1]["id"]
    run_engine(two, 1)
    states = {job: two.service.db.job_tracks(job)[0]["state"] for job in (first, second)}
    assert sorted(states.values()) == ["missing", "searching"]
    if states[first] != "searching":
        first, second = second, first

    searching = two.service.db.job_tracks(first)[0]
    path = "Music\\New Artist\\New Album\\New Song.flac"
    two.events.emit("file-search-response", search_response(searching["search_token"], "peer", [
        (path, 2 * MB, {1: 12, 4: 44100, 5: 16})]))
    two.service.db.update("job_tracks", searching["id"], {"search_started": 0})
    two.service.engine._last_auto_search = float("inf")         # the other playlist doesn't get to search yet
    two.service.tick()
    confirm(two, first)
    run_engine(two, 2)
    downloading = two.service.db.job_tracks(first)[0]
    assert downloading["state"] == "downloading"
    assert two.service.db.job_tracks(second)[0]["state"] == "missing", "not started while the other is in flight"
    two.core.downloads.finish("peer", path, two.sample, two.hook)
    wait_for(lambda: two.service.downloads.get(downloading["download_id"])["status"] == dl.COMPLETED)
    run_engine(two, 2)
    other = two.service.db.job_tracks(second)[0]
    assert other["state"] == "existing" and other["detail"] == "Already in library · HDD"
    assert len(two.core.downloads.transfers) == 1


def test_unplugged_destination_never_receives_downloads(two):
    two.probe.unmount(str(two.hdd))
    item = {"user": "peer", "path": "x\\Song.flac", "size": MB, "attrs": {}}
    status, body = two.api.call("POST", "/api/downloads", {"items": [item]})
    record = body["created"][0]
    assert record["status"] == "waiting_drive" and "HDD" in record["error"]
    assert not two.core.downloads.transfers
    two.service.tick()
    assert os.listdir(two.hdd) == [], "nothing may be written into the empty mount point"

    two.probe.mount(str(two.hdd))
    two.service.tick()
    assert two.service.downloads.get(record["id"])["status"] == "queued"
    transfer = two.core.downloads.transfers["peer" + item["path"]]
    assert transfer.folder_path.startswith(str(two.dest))

    # The drive disappears during the transfer: paused, then resumed
    two.core.downloads.progress("peer", item["path"], MB // 2)
    two.service.tick()
    two.probe.unmount(str(two.hdd))
    two.service.tick()
    assert two.service.downloads.get(record["id"])["status"] == "waiting_drive"
    assert transfer.status == TransferStatus.PAUSED
    two.probe.mount(str(two.hdd))
    two.service.tick()
    assert two.service.downloads.get(record["id"])["status"] == "queued"
    assert transfer.status == TransferStatus.QUEUED


def test_library_endpoints_show_one_collection_with_locations(two):
    body = two.api.call("GET", "/api/library/stats")[1]
    assert body["files"] == 2 and {d["label"] for d in body["drives"]} == {"SSD", "HDD"}
    artists = two.api.call("GET", "/api/library/artists")[1]["artists"]
    assert [a["name"] for a in artists] == ["Ed Sheeran", "The Beatles"]
    tracks = two.api.call("GET", "/api/library/tracks?artist=ed%20sheeran")[1]["tracks"]
    assert tracks[0]["location"] == "SSD" and tracks[0]["path"].startswith(str(two.ssd))
    detail = two.api.call("GET", f"/api/library/track/{tracks[0]['id']}")[1]
    assert detail["drive"]["label"] == "SSD" and detail["managed"] is True
    albums = two.api.call("GET", "/api/library/albums")[1]["albums"]
    assert {album["name"] for album in albums} == {"Divide", "Abbey Road"}


def test_library_folders_are_validated(two, tmp_path):
    status, body = two.api.call("PUT", "/api/settings", {"settings": {"library_roots": [str(two.ssd), "/nope"]}})
    assert status == 400 and "not found" in body["error"]
    status, body = two.api.call("PUT", "/api/settings", {"settings": {"library_roots": [str(two.ssd)] * 2}})
    assert status == 400
    status, body = two.api.call("PUT", "/api/settings", {"settings": {"dest_volume": "uuid:other"}})
    assert status == 400
    extra = tmp_path / "extra"
    extra.mkdir()
    status, body = two.api.call("PUT", "/api/settings", {"settings": {
        "library_roots": [str(two.ssd), str(two.music), str(extra)]}})
    assert status == 200 and str(extra) in body["settings"]["library_roots"]


def test_search_results_show_what_is_already_in_the_library(two):
    search = two.api.call("POST", "/api/search", {"query": "supermarket flowers"})[1]
    two.events.emit("file-search-response", search_response(search["id"], "peer", [
        ("Music\\Ed Sheeran\\Divide\\04 - Supermarket Flowers.flac", 2 * MB, {1: 3}),
        ("Music\\Ed Sheeran\\Divide\\05 - Barcelona.flac", 2 * MB, {1: 3})]))
    results = two.api.call("GET", f"/api/search/{search['id']}")[1]["results"]
    assert results[0]["library"]["status"] == "existing" and results[0]["library"]["location"] == "SSD"
    assert results[1]["library"] is None
