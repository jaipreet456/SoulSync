"""The real desktop API client against the real bridge (fake Nicotine+ core)."""

import os
import socket
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(__file__)), "server"))
pytest.importorskip("pynicotine")

from fakes import FakeCore, FakeEvents, search_response  # noqa: E402
from soulsync.api import API_VERSION, ApiError, BridgeApi  # noqa: E402
from soulsync.applemusic import track_payload  # noqa: E402
from ssbridge.service import Service  # noqa: E402


@pytest.fixture
def bridge(tmp_path):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    library = tmp_path / "soulseek"
    library.mkdir()
    events = FakeEvents()
    service = Service(FakeCore(str(tmp_path)), events, data_dir=str(tmp_path / "data"))
    service.settings._values["library_roots"] = [str(library)]
    service.settings._values["api_port"] = port
    service.settings.update({"dest_root": str(library / "SoulSync-Test")}, from_api=False)
    service.start()
    yield service, events, BridgeApi(f"http://127.0.0.1:{port}", service.token)
    service.stop()


def test_client_methods_match_server_routes(bridge):
    service, events, api = bridge
    assert api.ping()["app"] == "soulsync-bridge"
    assert api.status()["dest_root"].endswith("SoulSync-Test")
    assert "settings" in api.settings()
    search = api.start_search("artist title")
    events.emit("file-search-response", search_response(search["id"], "u", [("a\\Artist\\Title.flac", 1000, {})]))
    results = api.search_results(search["id"])
    assert results["results"][0]["filename"] == "Title.flac"
    created = api.create_downloads([results["results"][0]])
    assert created["created"]
    assert api.downloads()["downloads"]
    assert api.download_action("cancel", [created["created"][0]["id"]])["results"]
    assert "downloads" in api.nicotine_downloads()
    assert "drives" in api.library_stats()
    assert "artists" in api.library_artists()
    assert "albums" in api.library_albums()
    assert "tracks" in api.library_tracks(artist="x", album="y", query="z", location="SSD")
    with pytest.raises(ApiError) as missing:
        api.library_track(999)
    assert missing.value.status == 404
    assert "started" in api.library_rescan()
    assert api.library_match([{"title": "x", "artists": ["y"]}])["results"][0]["status"] == "missing"
    job = api.create_job("Job", "https://x", [{"title": "Song", "artists": ["A"]}])
    assert api.job(job["id"])["tracks"][0]["title"] == "Song"
    assert api.jobs()["jobs"]
    track_id = api.job(job["id"])["tracks"][0]["id"]
    assert api.job_track_action(job["id"], track_id, "have")["tracks"][0]["state"] == "existing"
    assert api.job_action(job["id"], "pause")["status"] in ("paused", "completed")
    # Pre-download review
    review = api.create_job("Review", "https://x", [{"title": "Song", "artists": ["A"]}], review=True)
    assert review["status"] == "analyzing"
    plan = api.job_review(review["id"])
    assert plan["counts"]["total"] == 1 and "space" in plan and "size" in plan
    assert api.job_quality(review["id"], "lossless")["ceiling"] == "lossless"
    review_track = plan["tracks"][0]["id"]
    with pytest.raises(ApiError) as not_ready:
        api.job_track_action(review["id"], review_track, "choose", candidate=0)
    assert not_ready.value.status == 400
    with pytest.raises(ApiError) as still_analysing:
        api.job_confirm(review["id"])
    assert still_analysing.value.status == 409
    assert api.job_track_candidates(review["id"], review_track) == {"track_id": review_track, "chosen": None,
                                                                    "pool": []}
    # Import completeness: the app's report is stored; tracks retrieved later are added
    partial = {"source": "page", "complete": False, "at_least": 301, "retrieved": 1, "message": "Incomplete"}
    incomplete = api.create_job("Partial", "https://x", [track_payload({"title": "Song", "artists": ["A"],
                                                                        "apple_id": "1", "position": 1})],
                                {"import": partial}, review=True)
    assert api.job_review(incomplete["id"])["import"]["complete"] is False
    added = api.job_add_tracks(incomplete["id"], [track_payload({"title": "Song", "artists": ["A"], "apple_id": "1",
                                                                 "position": 1}),
                                                  track_payload({"title": "Two", "artists": ["B"], "apple_id": "2",
                                                                 "position": 2})],
                               dict(partial, complete=True, reported_total=2, retrieved=2))
    assert added["added"] == 1 and added["plan"]["counts"]["total"] == 2 and added["plan"]["import"]["complete"]
    with pytest.raises(ApiError) as analysing:
        api.job_confirm(incomplete["id"], accept_incomplete=True)
    assert analysing.value.status == 409
    assert api.job_action(incomplete["id"], "cancel")["status"] == "cancelled"
    assert api.job_action(review["id"], "cancel")["status"] == "cancelled"
    assert "lines" in api.logs()
    api.stop_search(search["id"])


def test_bad_token_is_rejected(bridge):
    _service, _events, api = bridge
    api.token = "nope"
    with pytest.raises(ApiError) as error:
        api.status()
    assert error.value.status == 401


def test_client_and_bridge_agree_on_api_version(bridge):
    _service, _events, api = bridge
    assert api.ping()["api"] == API_VERSION
