"""The unified library index: scanning several folders on several drives."""

import os
import threading

import pytest

from drives import FakeProbe
from ssbridge import library as library_module
from ssbridge.db import Database
from ssbridge.library import LibraryIndex
from ssbridge.paths import MARKER_NAME


def snapshot(root):
    state = {}
    for dirpath, dirnames, filenames in os.walk(root):
        for name in dirnames + filenames:
            path = os.path.join(dirpath, name)
            stat = os.lstat(path)
            state[path] = (stat.st_size, stat.st_mtime_ns, stat.st_mode)
    return state


@pytest.fixture
def drives(tmp_path, audio_factory):
    """SSD collection with an old SoulSync-Test inside; HDD music folder with the new destination inside."""
    ssd = tmp_path / "srv" / "soulseek"
    audio_factory(str(ssd / "Radiohead" / "In Rainbows" / "03 - Nude.flac"), seconds=3,
                  tags={"artist": "Radiohead", "album": "In Rainbows", "title": "Nude", "track": "3",
                        "ISRC": "GBAYE0601498"})
    audio_factory(str(ssd / "Joji" / "Joji - SLOW DANCING IN THE DARK.flac"), seconds=3)
    (ssd / "Radiohead" / "In Rainbows" / "cover.jpg").write_bytes(b"jpg")
    old_dest = ssd / "SoulSync-Test"
    audio_factory(str(old_dest / "Ed Sheeran" / "Divide" / "Supermarket Flowers.flac"), seconds=3,
                  tags={"artist": "Ed Sheeran", "album": "Divide", "title": "Supermarket Flowers"})
    (old_dest / MARKER_NAME).write_text("x")

    hdd = tmp_path / "mnt" / "hdd"
    music = hdd / "Music"
    audio_factory(str(music / "radiohead" / "OK Computer" / "Airbag.flac"), seconds=3,
                  tags={"artist": "Radiohead", "album": "OK Computer", "title": "Airbag"})
    dest = music / "SoulSync-Test"
    audio_factory(str(dest / "KAROL G" / "Album" / "BbY WOW.flac"), seconds=3,
                  tags={"artist": "KAROL G", "title": "BbY WOW", "album": "Album"})
    audio_factory(str(dest / ".incoming" / "9" / "partial.flac"), seconds=1)
    (dest / MARKER_NAME).write_text("x")
    (hdd / "files" / "Movies").mkdir(parents=True)

    settings = {"library_roots": [str(ssd), str(music)], "dest_root": str(dest), "dest_volume": "uuid:hdd"}
    probe = FakeProbe({str(hdd): ("uuid:hdd", "hdd")})
    db = Database(str(tmp_path / "data"))
    index = LibraryIndex(db, lambda: settings, probe=probe)

    class Drives:
        pass

    result = Drives()
    result.ssd, result.hdd, result.music, result.dest, result.old_dest = ssd, hdd, music, dest, old_dest
    result.settings, result.probe, result.db, result.index = settings, probe, db, index
    yield result
    db.close()


def by_title(index):
    return {entry["title"]: entry for entry in index.entries}


def test_one_index_for_both_drives_and_nothing_is_modified(drives):
    before = snapshot(drives.ssd), snapshot(drives.hdd)
    drives.index._scan()
    assert (snapshot(drives.ssd), snapshot(drives.hdd)) == before, "scanning must not modify anything"

    tracks = by_title(drives.index)
    assert set(tracks) == {"Nude", "SLOW DANCING IN THE DARK", "Supermarket Flowers", "Airbag", "BbY WOW"}
    assert len(drives.index.entries) == 5, "every file exactly once (nested destination not indexed twice)"
    assert tracks["Nude"]["location"] == "SSD" and tracks["Airbag"]["location"] == "HDD"
    assert tracks["BbY WOW"]["root"] == str(drives.dest) and tracks["BbY WOW"]["location"] == "HDD"
    assert tracks["Nude"]["path"] == str(drives.ssd / "Radiohead" / "In Rainbows" / "03 - Nude.flac")
    assert tracks["Nude"]["isrc"] == "GBAYE0601498"
    # The old SoulSync-Test on the SSD stays where it is and is part of the SSD collection
    flowers = tracks["Supermarket Flowers"]
    assert flowers["location"] == "SSD" and flowers["managed"] and flowers["group_artist"] == "Ed Sheeran"

    # One combined artist / album list: Radiohead has an album on each drive
    artists = {artist["name"]: artist for artist in drives.index.artists()}
    assert artists["Radiohead"]["albums"] == 2 and artists["Radiohead"]["locations"] == ["HDD", "SSD"]
    assert "SoulSync-Test" not in artists
    albums = [(album["artist"], album["name"]) for album in drives.index.albums(artist="radiohead")]
    assert albums == [("Radiohead", "In Rainbows"), ("Radiohead", "OK Computer")]
    stats = drives.index.stats()
    assert stats["files"] == 5 and stats["soulsync_files"] == 2
    assert {drive["label"]: drive["files"] for drive in stats["drives"]} == {"SSD": 3, "HDD": 2}

    track = drives.index.track(tracks["Airbag"]["id"])
    assert track["path"].endswith("Airbag.flac") and track["location"] == "HDD" and track["drive"]["online"]


def test_supermarket_flowers_already_in_library_on_ssd(drives):
    drives.index._scan()
    result = drives.index.match({"title": "Supermarket Flowers", "artists": ["Ed Sheeran"], "duration_ms": 3000})
    assert result["status"] == "existing" and result["entry"]["location"] == "SSD"


def test_unplugged_drive_keeps_its_records_and_nothing_is_written(drives):
    drives.index._scan()
    drives.probe.unmount(str(drives.hdd))
    assert os.listdir(drives.hdd) == []
    drives.index._scan()
    assert os.listdir(drives.hdd) == [], "nothing may be created in the empty mount point"

    tracks = by_title(drives.index)
    assert len(tracks) == 5, "an unavailable drive is not a drive whose music was deleted"
    assert tracks["Airbag"]["online"] is False and tracks["Nude"]["online"] is True
    assert drives.db.query_one("SELECT COUNT(*) AS n FROM library_tracks WHERE status = 'missing'")["n"] == 0
    hdd = next(drive for drive in drives.index.stats()["drives"] if drive["label"] == "HDD")
    assert hdd["online"] is False and hdd["state"] == "offline" and hdd["files"] == 2
    assert drives.index.match({"title": "Airbag", "artists": ["Radiohead"]})["status"] == "existing"
    assert drives.index.destination_status()["online"] is False

    # Plugged in again: noticed and reconciled
    drives.probe.mount(str(drives.hdd))
    assert drives.index.destination_status()["online"] is True
    changes = drives.index.check_volumes()
    assert (str(drives.music), True) in changes
    drives.index._thread.join(30)
    assert all(entry["online"] for entry in drives.index.entries)


def test_folder_that_suddenly_looks_empty_is_not_believed(drives, audio_factory):
    for number in range(12):
        audio_factory(str(drives.music / "Bulk" / "Album" / f"{number:02d}.flac"), seconds=1,
                      tags={"artist": "Bulk", "title": f"Song {number}"})
    drives.index._scan()
    assert len(drives.index.entries) == 17
    for number in range(10):
        os.unlink(drives.music / "Bulk" / "Album" / f"{number:02d}.flac")
    drives.index._scan()
    assert len(drives.index.entries) == 17, "half the folder vanished: keep the records"
    root = drives.db.query_one("SELECT * FROM library_roots WHERE path = ?", (str(drives.music),))
    assert root["state"] == "suspect" and "nothing was marked as removed" in root["message"]

    drives.index._scan(only=str(drives.music), accept=True)
    assert len(drives.index.entries) == 7
    assert drives.db.query_one("SELECT COUNT(*) AS n FROM library_tracks WHERE status = 'missing'")["n"] == 10


def test_accepting_one_folder_never_accepts_another(drives, monkeypatch):
    """A queued 'accept' for one folder must not widen into accepting every folder."""
    calls = []
    release = threading.Event()
    real_scan = drives.index._scan

    def slow_scan(only=None, accept=frozenset()):
        calls.append((only, accept))
        if len(calls) == 1:
            release.wait(10)
        real_scan(only, accept)

    monkeypatch.setattr(drives.index, "_scan", slow_scan)
    assert drives.index.scan_async() is True
    assert drives.index.scan_async(only=str(drives.music), accept=True) is False
    assert drives.index.scan_async() is False          # another plain rescan request
    release.set()
    drives.index._thread.join(30)
    assert len(calls) == 2
    only, accept = calls[1]
    assert only is None and accept == frozenset([str(drives.music)])
    assert library_module.ALL_ROOTS is not accept


def test_removed_and_moved_files(drives):
    drives.index._scan()
    original = by_title(drives.index)["Nude"]
    os.unlink(drives.ssd / "Joji" / "Joji - SLOW DANCING IN THE DARK.flac")
    # Moved from the SSD to the HDD by hand
    target = drives.music / "Radiohead" / "In Rainbows"
    target.mkdir(parents=True)
    os.rename(drives.ssd / "Radiohead" / "In Rainbows" / "03 - Nude.flac", target / "03 - Nude.flac")
    drives.index._scan()
    tracks = by_title(drives.index)
    assert "SLOW DANCING IN THE DARK" not in tracks
    assert tracks["Nude"]["id"] == original["id"] and tracks["Nude"]["location"] == "HDD"
    assert tracks["Nude"]["first_seen"] == original["first_seen"]
    missing = drives.db.query("SELECT title FROM library_tracks WHERE status = 'missing'")
    assert [row["title"] for row in missing] == ["SLOW DANCING IN THE DARK"]


def test_rescans_only_read_tags_of_new_or_changed_files(drives, monkeypatch, audio_factory):
    drives.index._scan()
    calls = []
    real = library_module._read_tags
    monkeypatch.setattr(library_module, "_read_tags", lambda path: calls.append(path) or real(path))
    drives.index._scan()
    assert calls == []
    new = audio_factory(str(drives.music / "New" / "Album" / "New.flac"), seconds=1, tags={"title": "New"})
    drives.index._scan()
    assert calls == [new]


def test_same_folder_reached_twice_is_indexed_once(drives):
    os.symlink(drives.ssd / "Radiohead", drives.music / "Radiohead link")
    drives.settings["library_roots"].append(str(drives.ssd / "Radiohead"))
    drives.index._scan()
    assert len(drives.index.entries) == 5
    nude = by_title(drives.index)["Nude"]
    assert nude["root"] == str(drives.ssd / "Radiohead")     # the more specific folder owns it


def test_switching_destination_keeps_old_downloads_in_place(drives):
    drives.settings.update(dest_root=str(drives.old_dest), dest_volume="uuid:system-ssd")
    drives.index._scan()
    assert by_title(drives.index)["Supermarket Flowers"]["root"] == str(drives.old_dest)
    drives.settings.update(dest_root=str(drives.dest), dest_volume="uuid:hdd")
    drives.index._scan()
    tracks = by_title(drives.index)
    assert len(tracks) == 5
    assert tracks["Supermarket Flowers"]["root"] == str(drives.ssd)
    assert tracks["Supermarket Flowers"]["path"] == str(drives.old_dest / "Ed Sheeran" / "Divide" /
                                                        "Supermarket Flowers.flac")
