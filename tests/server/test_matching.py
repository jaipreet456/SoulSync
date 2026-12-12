"""Cross-drive duplicate detection and version-aware matching."""

import pytest

from drives import FakeProbe, add_track
from ssbridge import textmatch as tm
from ssbridge.db import Database
from ssbridge.library import LibraryIndex


@pytest.fixture
def lib(tmp_path):
    ssd = tmp_path / "srv" / "soulseek"
    hdd = tmp_path / "mnt" / "hdd"
    (ssd).mkdir(parents=True)
    (hdd / "Music").mkdir(parents=True)
    settings = {"library_roots": [str(ssd), str(hdd / "Music")],
                "dest_root": str(hdd / "Music" / "SoulSync-Test"), "dest_volume": "uuid:hdd"}
    probe = FakeProbe({str(hdd): ("uuid:hdd", "hdd")})
    db = Database(str(tmp_path / "data"))
    index = LibraryIndex(db, lambda: settings, probe=probe)
    index._scan()   # registers the (empty) folders and their drives

    class Lib:
        pass

    result = Lib()
    result.index, result.db, result.probe = index, db, probe
    result.ssd, result.hdd_music = str(ssd), str(hdd / "Music")

    def add(root, relpath, **fields):
        add_track(db, root, relpath, **fields)
        index._reload()

    result.add = add
    yield result
    db.close()


def match(lib, title, artists, seconds=None, **extra):
    track = {"title": title, "artists": artists, "duration_ms": seconds * 1000 if seconds else None}
    track.update(extra)
    return lib.index.match(track, 4.0)


def test_supermarket_flowers_on_ssd_is_found_while_destination_is_hdd(lib):
    lib.add(lib.ssd, "SoulSync-Test/Ed Sheeran/Divide/Supermarket Flowers.flac", title="Supermarket Flowers",
            artist="Ed Sheeran", album="÷ (Deluxe)", duration=221.0, folder_artist="Ed Sheeran", managed=1)
    result = match(lib, "Supermarket Flowers", ["Ed Sheeran"], 221, album="÷ (Deluxe)")
    assert result["status"] == "existing"
    assert result["entry"]["location"] == "SSD"
    assert result["entry"]["path"].endswith("Supermarket Flowers.flac")


def test_any_drive_any_folder_layout_and_any_format(lib):
    lib.add(lib.hdd_music, "misc/ed_sheeran-supermarket_flowers.mp3", title="Supermarket Flowers",
            artist="Ed Sheeran", duration=221.4, bitrate=320)
    result = match(lib, "Supermarket Flowers", ["Ed Sheeran"], 221)
    assert result["status"] == "existing" and result["entry"]["location"] == "HDD"
    # A different file name with no useful tags, but artist/title in the folders
    lib.add(lib.ssd, "Joji/Joji - SLOW DANCING IN THE DARK.dsf", title="SLOW DANCING IN THE DARK", artist="Joji",
            folder_artist="Joji", duration=209.0)
    assert match(lib, "SLOW DANCING IN THE DARK", ["Joji"], 209)["status"] == "existing"


def test_featured_artists_and_noise_annotations_are_the_same_recording(lib):
    lib.add(lib.ssd, "Don Toliver/VOGUE.flac", title="VOGUE", artist="Don Toliver", duration=180.0)
    assert match(lib, "VOGUE (feat. Tame Impala & FKA twigs)", ["Don Toliver"], 181)["status"] == "existing"
    assert match(lib, "VOGUE - Album Version", ["Don Toliver"], 181)["status"] == "existing"
    assert match(lib, "VOGUE (Explicit)", ["Don Toliver"], 181)["status"] == "existing"


@pytest.mark.parametrize("wanted", [
    "Song (Live)", "Song - Live at Wembley", "Song (Demo)", "Song (Acoustic Version)", "Song (Remix)",
    "Song (Radio Edit)", "Song (Re-Recorded)", "Song (Taylor's Version)", "Song (Instrumental)",
    "Song (Extended Mix)", "Song (Sped Up)",
])
def test_different_recordings_are_never_matched(lib, wanted):
    lib.add(lib.ssd, "Artist/Album/Song.flac", title="Song", artist="Artist", duration=200.0)
    assert match(lib, wanted, ["Artist"], 200)["status"] == "missing"


def test_live_file_does_not_satisfy_studio_track(lib):
    lib.add(lib.ssd, "Artist/Live/Song (Live).flac", title="Song (Live)", artist="Artist", duration=200.0)
    assert match(lib, "Song", ["Artist"], 200)["status"] == "missing"
    assert match(lib, "Song - Live", ["Artist"], 200)["status"] == "existing"


def test_taylors_version_is_distinct_even_with_the_same_isrc(lib):
    lib.add(lib.ssd, "Taylor Swift/Fearless/Love Story.flac", title="Love Story", artist="Taylor Swift",
            duration=235.0, isrc="USCJY0803275")
    result = match(lib, "Love Story (Taylor's Version)", ["Taylor Swift"], 235, isrc="USCJY0803275")
    assert result["status"] == "possible"   # explicit marker beats the ISRC: the user decides
    assert match(lib, "Love Story (Taylor's Version)", ["Taylor Swift"], 235,
                 isrc="USUG12100341")["status"] == "missing"


def test_remasters_are_distinguished_and_ambiguous(lib):
    lib.add(lib.ssd, "Beatles/Abbey Road/Something.flac", title="Something", artist="The Beatles", duration=182.0)
    result = match(lib, "Something (Remastered 2009)", ["The Beatles"], 182)
    assert result["status"] == "possible" and "remaster" in result["reasons"][0]
    lib.add(lib.hdd_music, "Beatles/Abbey Road 2019/Here Comes the Sun.flac",
            title="Here Comes the Sun - 2019 Mix", artist="The Beatles", duration=185.0)
    assert match(lib, "Here Comes the Sun", ["The Beatles"], 185)["status"] == "missing"  # a new mix
    lib.add(lib.hdd_music, "Beatles/1/Let It Be.flac", title="Let It Be - Remastered 2015", artist="The Beatles",
            duration=243.0)
    assert match(lib, "Let It Be - Remastered 2015", ["The Beatles"], 243)["status"] == "existing"
    assert match(lib, "Let It Be - Remastered 2009", ["The Beatles"], 243)["status"] == "possible"
    assert match(lib, "Let It Be", ["The Beatles"], 243)["status"] == "possible"


def test_isrc_is_a_strong_signal(lib):
    lib.add(lib.ssd, "Artist/Album/01.flac", title="Track 01", artist="Unknown", duration=200.0,
            isrc="GBAYE0601498")
    result = match(lib, "Ein ganz anderer Titel", ["Artist"], 200, isrc="GB-AYE-06-01498")
    assert result["status"] == "possible" and "ISRC" in result["reasons"][0]
    lib.add(lib.ssd, "Artist/Album/02.flac", title="Nur ein Lied", artist="Somebody Else", duration=150.0,
            isrc="GBAYE0601499")
    assert match(lib, "Nur ein Lied", ["Artist"], 150, isrc="GBAYE0601499")["status"] == "existing"


def test_different_isrc_or_length_needs_a_decision(lib):
    lib.add(lib.ssd, "Artist/Album/Song.flac", title="Song", artist="Artist", duration=200.0, isrc="USAAA1111111")
    result = match(lib, "Song", ["Artist"], 200, isrc="USBBB2222222")
    assert result["status"] == "possible" and "different ISRC" in result["reasons"]
    result = match(lib, "Song", ["Artist"], 260)
    assert result["status"] == "possible" and "length differs by 60s" in result["reasons"]
    assert match(lib, "Song", ["Artist"], 203)["status"] == "existing"


def test_other_artists_song_with_same_title_is_not_a_match(lib):
    lib.add(lib.ssd, "Radiohead/In Rainbows/Nude.flac", title="Nude", artist="Radiohead", duration=255.0)
    assert match(lib, "Nude", ["Coldplay"], 999)["status"] == "missing"
    assert match(lib, "Airbag", ["Radiohead"])["status"] == "missing"


def test_offline_drive_still_counts(lib):
    lib.add(lib.hdd_music, "SoulSync-Test/Artist/Album/Song.flac", title="Song", artist="Artist", duration=200.0)
    lib.probe.unmount(lib.hdd_music.rsplit("/", 1)[0])
    lib.index._scan()
    result = match(lib, "Song", ["Artist"], 200)
    assert result["status"] == "existing" and result["entry"]["online"] is False
    assert result["entry"]["location"] == "HDD"


def test_fast_mode_skips_fuzzy_search(lib):
    lib.add(lib.ssd, "A/B/Karma Police.flac", title="Karma Police", artist="Radiohead", duration=260.0)
    assert lib.index.match({"title": "Karma Polise", "artists": ["Radiohead"]}, 4, fast=True)["status"] == "missing"
    assert lib.index.match({"title": "Karma Polise", "artists": ["Radiohead"]}, 4)["status"] == "existing"


def test_parse_title_markers():
    assert tm.parse_title("Sisyphus - Demo (2023 Remastered Version)") == (
        "Sisyphus", frozenset({"demo"}), frozenset({"remaster 2023"}))
    assert tm.parse_title("Live Forever") == ("Live Forever", frozenset(), frozenset())
    assert tm.parse_title("Part 1 - The Beginning")[0] == "Part 1 - The Beginning"
    assert tm.parse_title("Song (Taylor's Version)")[1] == {"taylors version"}
    assert tm.parse_title("Song (Version 2)")[1] == {"version"}
    assert tm.parse_title("Song - Single Version") == ("Song", frozenset(), frozenset())
    assert tm.parse_title("Song (Deluxe Edition)")[2] == {"edition"}
