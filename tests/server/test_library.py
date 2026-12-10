import os

from ssbridge.library import LibraryIndex


def snapshot(root):
    state = {}
    for dirpath, dirnames, filenames in os.walk(root):
        for name in dirnames + filenames:
            path = os.path.join(dirpath, name)
            stat = os.lstat(path)
            state[path] = (stat.st_size, stat.st_mtime_ns, stat.st_mode)
    return state


def build_library(tmp_path, audio_factory):
    lib = tmp_path / "soulseek"
    audio_factory(str(lib / "Radiohead" / "In Rainbows" / "03 - Nude.flac"), seconds=3,
                  tags={"artist": "Radiohead", "album": "In Rainbows", "title": "Nude", "track": "3"})
    # Untagged loose file directly in the artist folder
    audio_factory(str(lib / "Joji" / "Joji - SLOW DANCING IN THE DARK.flac"), seconds=3)
    audio_factory(str(lib / "Abdul Hannan" / "Abdul Hannan - Kehdena.flac"), seconds=3,
                  tags={"artist": "Abdul Hannan", "title": "Kehdena"})
    (lib / "Radiohead" / "In Rainbows" / "cover.jpg").write_bytes(b"jpg")
    dest = lib / "SoulSync-Test"
    audio_factory(str(dest / "KAROL G" / "Album" / "BbY WOW.flac"), seconds=3,
                  tags={"artist": "KAROL G", "title": "BbY WOW"})
    audio_factory(str(dest / ".incoming" / "9" / "partial.flac"), seconds=1)
    return lib, dest


def test_scan_is_read_only_and_matches(tmp_path, audio_factory):
    lib, dest = build_library(tmp_path, audio_factory)
    before = snapshot(lib)
    data = tmp_path / "data"
    data.mkdir()
    settings = {"dest_root": str(dest), "library_roots": [str(lib)]}
    index = LibraryIndex(str(data), lambda: settings)
    index._scan()  # synchronous for the test
    assert snapshot(lib) == before, "library scan must not modify anything"

    stats = index.stats()
    assert stats["library"]["files"] == 3
    assert stats["soulsync"]["files"] == 1  # .incoming is ignored

    entry, _ = index.match({"title": "Nude", "artists": ["Radiohead"], "duration_ms": 3000})
    assert entry and entry["source"] == "library"
    entry, _ = index.match({"title": "Slow Dancing in the Dark", "artists": ["Joji"], "duration_ms": 3000})
    assert entry and entry["path"].startswith("Joji")
    entry, _ = index.match({"title": "Kehdena", "artists": ["Abdul Hannan"]})
    assert entry is not None
    entry, _ = index.match({"title": "BbY WOW", "artists": ["KAROL G", "Judeline"], "duration_ms": 3000})
    assert entry and entry["source"] == "soulsync"
    # different version / different artist must not match
    assert index.match({"title": "Nude (Live)", "artists": ["Radiohead"], "duration_ms": 3000})[0] is None
    assert index.match({"title": "Nude", "artists": ["Coldplay"], "duration_ms": 999000})[0] is None
    assert index.match({"title": "Airbag", "artists": ["Radiohead"]})[0] is None


def test_cache_reload(tmp_path, audio_factory):
    lib, dest = build_library(tmp_path, audio_factory)
    data = tmp_path / "data"
    data.mkdir()
    settings = {"dest_root": str(dest), "library_roots": [str(lib)]}
    index = LibraryIndex(str(data), lambda: settings)
    index._scan()
    again = LibraryIndex(str(data), lambda: settings)
    assert again.state == "ready" and len(again.entries) == len(index.entries)
    artists = [artist["name"] for artist in again.artists("library")]
    assert artists == ["Abdul Hannan", "Joji", "Radiohead"]
    assert again.tracks("library", query="nude")[0]["title"] == "Nude"
