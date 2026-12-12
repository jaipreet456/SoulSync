from ssbridge import audio

SETTINGS = {"prefer_dsd": True, "allow_lossy": True, "min_mp3_kbps": 320, "min_aac_kbps": 256,
            "duration_tolerance_s": 4.0}
MB = 1024 * 1024


def attrs(bitrate=None, duration=None, sample_rate=None, bit_depth=None, vbr=0):
    result = {}
    if bitrate is not None:
        result[0] = bitrate
    if duration is not None:
        result[1] = duration
    result[2] = vbr
    if sample_rate is not None:
        result[4] = sample_rate
    if bit_depth is not None:
        result[5] = bit_depth
    return result


def test_video_and_non_audio_are_excluded():
    for name in ("clip.mp4", "movie.MKV", "x.avi", "y.webm", "z.mov"):
        info = audio.classify(name, 50 * MB)
        assert info["kind"] == "video" and not info["eligible"]
    assert audio.classify("cover.jpg", 1 * MB)["kind"] == "other"


def test_quality_ordering_dsd_hires_cd_lossy():
    dsd = audio.classify("a.dsf", 170 * MB, attrs(duration=240, sample_rate=2822400))
    hires = audio.classify("a.flac", 110 * MB, attrs(duration=240, sample_rate=96000, bit_depth=24))
    cd = audio.classify("a.flac", 30 * MB, attrs(duration=240, sample_rate=44100, bit_depth=16))
    mp3 = audio.classify("a.mp3", 9.6 * MB, attrs(bitrate=320, duration=240))
    mp3_low = audio.classify("a.mp3", 3.8 * MB, attrs(bitrate=128, duration=240))
    assert dsd["score"] > hires["score"] > cd["score"] > mp3["score"] > mp3_low["score"]
    assert dsd["label"] == "DSD64" and hires["kind"] == "hires"
    assert mp3["eligible"] and not mp3_low["eligible"]


def test_largest_file_is_not_automatically_best():
    # A huge WAV whose size matches 16/44.1 should not beat a real 24/96 FLAC
    wav = audio.classify("a.wav", 42 * MB, attrs(duration=240, sample_rate=44100, bit_depth=16))
    hires = audio.classify("a.flac", 110 * MB, attrs(duration=240, sample_rate=96000, bit_depth=24))
    big_dsd_fake = audio.classify("a.dff", 20 * MB, attrs(duration=240))
    assert hires["score"] > wav["score"]
    assert "Too small for DSD" in big_dsd_fake["flags"]


def test_fake_lossless_detected_from_size():
    fake = audio.classify("a.flac", 7.5 * MB, attrs(duration=240, sample_rate=44100, bit_depth=16))
    real = audio.classify("a.flac", 30 * MB, attrs(duration=240, sample_rate=44100, bit_depth=16))
    assert any("transcode" in flag for flag in fake["flags"])
    assert fake["score"] < audio.classify("a.mp3", 9.6 * MB, attrs(bitrate=320, duration=240))["score"]
    assert real["flags"] == []


def test_suspicious_hires_and_wav_size():
    small_hires = audio.classify("a.flac", 22 * MB, attrs(duration=240, sample_rate=96000, bit_depth=24))
    assert any("upsample" in flag for flag in small_hires["flags"])
    wrong_wav = audio.classify("a.wav", 10 * MB, attrs(duration=240, sample_rate=44100, bit_depth=16))
    assert wrong_wav["flags"]


def test_m4a_alac_vs_aac():
    assert audio.classify("a.m4a", 30 * MB, attrs(bitrate=1000, duration=240))["format"] == "ALAC"
    assert audio.classify("a.m4a", 8 * MB, attrs(bitrate=256, duration=240))["format"] == "AAC"


def test_lossy_can_be_disabled():
    settings = dict(SETTINGS, allow_lossy=False)
    assert not audio.classify("a.mp3", 9.6 * MB, attrs(bitrate=320, duration=240), settings)["eligible"]


def result(path, size=30 * MB, a=None, free=True, queue=0, locked=False):
    return {"user": "u", "path": path, "size": size, "free_slot": free, "speed": 1_000_000, "queue": queue,
            "locked": locked, "quality": audio.classify(path, size, a or attrs(duration=240, sample_rate=44100,
                                                                                bit_depth=16), SETTINGS)}


TRACK = {"title": "Nude", "artists": ["Radiohead"], "duration_ms": 240_000}


def test_match_candidate_accepts_correct_file():
    score, _ = audio.match_candidate(TRACK, result("Music\\Radiohead\\In Rainbows\\03 - Nude.flac"), SETTINGS)
    assert score is not None


def test_match_candidate_rejects_versions_and_wrong_tracks():
    live = result("Music\\Radiohead\\Live\\03 - Nude (Live).flac")
    assert audio.match_candidate(TRACK, live, SETTINGS)[0] is None
    other = result("Music\\Radiohead\\In Rainbows\\04 - Weird Fishes.flac")
    assert audio.match_candidate(TRACK, other, SETTINGS)[0] is None
    long = result("Music\\Radiohead\\x\\Nude.flac", a=attrs(duration=400, sample_rate=44100, bit_depth=16))
    assert audio.match_candidate(TRACK, long, SETTINGS)[0] is None
    wrong_artist = result("Music\\Someone Else\\x\\Nude.flac", a=attrs(duration=300))
    assert audio.match_candidate(TRACK, wrong_artist, SETTINGS)[0] is None
    assert audio.match_candidate(TRACK, result("Music\\Radiohead\\x\\Nude.mp4"), SETTINGS)[0] is None
    locked = result("Music\\Radiohead\\x\\Nude.flac", locked=True)
    assert audio.match_candidate(TRACK, locked, SETTINGS)[0] is None


def test_match_candidate_prefers_quality_then_availability():
    hires = result("A\\Radiohead\\In Rainbows [24-96]\\03 Nude.flac", 110 * MB,
                   attrs(duration=240, sample_rate=96000, bit_depth=24), free=False, queue=10)
    cd = result("B\\Radiohead\\In Rainbows\\03 Nude.flac")
    cd_queued = result("C\\Radiohead\\In Rainbows\\03 Nude.flac", free=False, queue=60)
    s_hires = audio.match_candidate(TRACK, hires, SETTINGS)[0]
    s_cd = audio.match_candidate(TRACK, cd, SETTINGS)[0]
    s_cdq = audio.match_candidate(TRACK, cd_queued, SETTINGS)[0]
    assert s_hires > s_cd > s_cdq


def test_match_candidate_respects_version_markers():
    taylor = {"title": "Love Story (Taylor's Version)", "artists": ["Taylor Swift"], "duration_ms": 240_000}
    original = result("Music\\Taylor Swift\\Fearless\\03 - Love Story.flac")
    assert audio.match_candidate(taylor, original, SETTINGS)[0] is None
    tv = result("Music\\Taylor Swift\\Fearless (Taylor's Version)\\03 - Love Story (Taylor's Version).flac")
    assert audio.match_candidate(taylor, tv, SETTINGS)[0] is not None
    plain = {"title": "Love Story", "artists": ["Taylor Swift"], "duration_ms": 240_000}
    assert audio.match_candidate(plain, tv, SETTINGS)[0] is None
    radio = result("Music\\Radiohead\\Single\\Nude (Radio Edit).flac")
    assert audio.match_candidate(TRACK, radio, SETTINGS)[0] is None
    # The marker may come from the folder only
    live = {"title": "Nude - Live", "artists": ["Radiohead"], "duration_ms": 240_000}
    in_live_folder = result("Music\\Radiohead\\Live at the Basement\\03 Nude.flac")
    assert audio.match_candidate(live, in_live_folder, SETTINGS)[0] is not None
    # Another master is acceptable but ranked lower
    remaster = result("Music\\Radiohead\\In Rainbows\\03 - Nude (2017 Remaster).flac")
    plain_file = result("Music\\Radiohead\\In Rainbows\\03 - Nude.flac")
    assert audio.match_candidate(TRACK, remaster, SETTINGS)[0] < audio.match_candidate(TRACK, plain_file, SETTINGS)[0]
