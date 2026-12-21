"""Fast library matching: same results as comparing with every title, at realistic size.

The library and playlists come from tests/server/realistic.py: about 1,500
tracks on an SSD and an HDD (with the same recordings on both drives), and
playlists of 300 and 1,455 tracks mixing library tracks, alternate versions,
misspellings, ISRC-only matches and new songs.
"""

import random
import threading
import time

import pytest

import realistic
from ssbridge import textmatch
from ssbridge.library import FUZZY_TITLE


@pytest.fixture(scope="module")
def data(tmp_path_factory):
    generator = realistic.Generator(1455)
    rows = generator.library()
    index, db, roots = realistic.build_index(str(tmp_path_factory.mktemp("lib")), rows)
    playlists = {300: generator.playlist(rows, 300), 1455: generator.playlist(rows, 1455)}
    yield {"index": index, "rows": rows, "playlists": playlists, "roots": roots}
    db.close()


def reference_match(index, track):
    """The previous algorithm: compare the title with every library title."""
    original = index._fuzzy_candidates

    def scan_all(view, base, _key):
        return [entry for entry in view[0] if textmatch.similarity(base, entry["base"]) >= FUZZY_TITLE]

    index._fuzzy_candidates = scan_all
    try:
        return index.match(realistic.wanted(track), 4.0)
    finally:
        index._fuzzy_candidates = original


def summary(result):
    entry = result["entry"]
    return (result["status"], entry["id"] if entry else None, result["confidence"], tuple(result["reasons"]))


# The index never misses a similar title #

def _texts(rng, count):
    words = realistic.WORDS + realistic.NON_LATIN + ["a", "u", "ok", "22", "7", "x"]
    texts = []
    for _ in range(count):
        roll = rng.random()
        if roll < 0.15:
            text = rng.choice(words)                                  # one (often short) word
        elif roll < 0.25:
            word = rng.choice(words)
            text = " ".join([word] * rng.randint(2, 3))               # repeated words
        else:
            text = " ".join(rng.choice(words) for _ in range(rng.randint(1, 6)))
        if rng.random() < 0.3 and len(text) > 3:                       # typos: drop, double or swap a letter
            at = rng.randrange(len(text) - 1)
            text = rng.choice((text[:at] + text[at + 1:], text[:at] + text[at] + text[at:],
                               text[:at] + text[at + 1] + text[at] + text[at + 2:]))
        texts.append(text)
    return texts


@pytest.mark.parametrize("threshold", [0.5, 0.7, 0.85, FUZZY_TITLE, 0.95])
def test_title_index_finds_every_title_that_reaches_the_threshold(threshold):
    rng = random.Random(int(threshold * 1000))
    stored = _texts(rng, 400)
    keys = [textmatch.norm(text) for text in stored]
    index = textmatch.TitleIndex(keys)
    checked = 0
    for wanted in _texts(rng, 150) + stored[:50]:
        key = textmatch.norm(wanted)
        expected = {position for position, text in enumerate(stored) if textmatch.similarity(wanted, text) >= threshold}
        candidates = index.candidates(key, threshold)
        assert expected <= set(candidates), (wanted, threshold)
        assert candidates == sorted(candidates)
        checked += len(expected)
    assert checked > 60        # the data really contains similar titles


def test_title_index_handles_empty_and_tiny_titles():
    index = textmatch.TitleIndex(["", "a", "ab", "abc", "abcd", "love", "love love"])
    assert index.candidates("", FUZZY_TITLE) == []
    assert 5 in index.candidates("love", FUZZY_TITLE) and 6 in index.candidates("love", FUZZY_TITLE)
    assert 1 in index.candidates("a", FUZZY_TITLE)
    assert 0 not in index.candidates("a", 0.0)


# Same results as before, at realistic size #

@pytest.mark.parametrize("size, part", [(300, 0)] + [(1455, part) for part in range(4)])      # parts can run in parallel
def test_results_identical_to_comparing_with_every_title(data, size, part):
    index = data["index"]
    fuzzy_used = 0
    for track in data["playlists"][size][part::4 if size == 1455 else 1]:
        fast = index.match(realistic.wanted(track), 4.0)
        assert summary(fast) == summary(reference_match(index, track)), track["title"]
        fuzzy_used += fast["status"] != "missing" and fast["entry"]["key"] != textmatch.norm(
            textmatch.parse_title(track["title"])[0])
    assert fuzzy_used > 0      # some matches really went through the fuzzy path


def test_matching_rules_hold_on_a_realistic_playlist(data):
    index = data["index"]
    outcomes = {}
    for track in data["playlists"][1455]:
        result = index.match(realistic.wanted(track), 4.0)
        outcomes.setdefault(track["kind"], []).append(result["status"])
        if track["kind"] in ("exact", "decorated"):
            assert result["status"] == "existing", track["title"]
        elif track["kind"] == "alternate":
            # live / demo / acoustic / remix / radio edit / re-recorded / Taylor's Version: never the same
            assert result["status"] != "existing", track["title"]
        elif track["kind"] == "remaster":
            assert result["status"] == "possible", track["title"]
            assert any("remaster/edition differs" in reason for reason in result["reasons"])
        elif track["kind"] == "isrc_only":
            assert result["status"] in ("existing", "possible"), track["title"]
        elif track["kind"] == "other_artist":
            assert result["status"] != "existing", track["title"]
        elif track["kind"] == "new":
            assert result["status"] == "missing", track["title"]
    assert set(outcomes) == {"exact", "decorated", "alternate", "remaster", "misspelt", "isrc_only",
                             "other_artist", "new"}
    assert {"existing", "possible"} & set(outcomes["misspelt"])     # misspelt titles still found (fuzzy)


def test_same_recording_on_both_drives_is_found_on_either(data):
    index = data["index"]
    by_recording = {}
    for entry in index.entries:
        by_recording.setdefault((entry["key"], entry["artist"], entry["album"]), []).append(entry)
    pairs = [entries for entries in by_recording.values() if {entry["location"] for entry in entries} == {"SSD", "HDD"}]
    assert len(pairs) >= 70
    for entries in pairs[:40]:
        entry = entries[0]
        track = {"title": entry["title"], "artists": [entry["artist"]], "album": entry["album"],
                 "duration_ms": int(entry["duration"] * 1000), "isrc": entry["isrc"]}
        result = index.match(track, 4.0)
        assert result["status"] == "existing"
        assert result["entry"]["location"] in ("SSD", "HDD")


# Speed #

@pytest.mark.parametrize("size, limit", [(300, 1.5), (1455, 6.0)])
def test_matching_a_playlist_is_fast(data, size, limit):
    """Target well under a second for 300 tracks (about 0.15 s on a laptop; the old way took 15 s)."""
    index = data["index"]
    start = time.perf_counter()
    for track in data["playlists"][size]:
        index.match(realistic.wanted(track), 4.0)
    elapsed = time.perf_counter() - start
    assert elapsed < limit, f"{size} tracks took {elapsed:.2f} s"


def test_matching_does_not_hold_the_library_lock(data):
    """Nicotine+'s main thread (engine tick) must never wait for a long match on an API thread."""
    index = data["index"]
    worker = threading.Thread(target=lambda: [index.match(realistic.wanted(track), 4.0)
                                              for track in data["playlists"][1455]])
    worker.start()
    longest = 0.0
    while worker.is_alive():
        began = time.perf_counter()
        with index._lock:
            pass
        longest = max(longest, time.perf_counter() - began)
        time.sleep(0.002)
    worker.join()
    assert longest < 0.05
