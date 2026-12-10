"""The real desktop API client against the real bridge (fake Nicotine+ core)."""

import os
import socket
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(__file__)), "server"))
pytest.importorskip("pynicotine")

from fakes import FakeCore, FakeEvents, search_response  # noqa: E402
from soulsync.api import ApiError, BridgeApi  # noqa: E402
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
    assert "library" in api.library_stats()
    assert "artists" in api.library_artists("library")
    assert "tracks" in api.library_tracks("library")
    assert "results" in api.library_match([{"title": "x", "artists": ["y"]}])
    job = api.create_job("Job", "https://x", [{"title": "Song", "artists": ["A"]}])
    assert api.job(job["id"])["tracks"][0]["title"] == "Song"
    assert api.jobs()["jobs"]
    assert api.job_action(job["id"], "pause")["status"] == "paused"
    assert "lines" in api.logs()
    api.stop_search(search["id"])


def test_bad_token_is_rejected(bridge):
    _service, _events, api = bridge
    api.token = "nope"
    with pytest.raises(ApiError) as error:
        api.status()
    assert error.value.status == 401
