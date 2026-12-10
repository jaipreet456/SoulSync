from ssbridge import textmatch as tm


def test_clean_title_removes_noise_but_keeps_versions():
    assert tm.clean_title("VOGUE (feat. Tame Impala & FKA twigs)") == "VOGUE"
    assert tm.clean_title("Karma Police - Remastered 2017") == "Karma Police"
    assert tm.clean_title("Song (2011 Remaster)") == "Song"
    assert tm.clean_title("Song (Live at Wembley)") == "Song (Live at Wembley)"
    assert tm.clean_title("Song - Acoustic") == "Song - Acoustic"


def test_clean_album_strips_single_and_ep():
    assert tm.clean_album("Housewife - Single") == "Housewife"
    assert tm.clean_album("Something - EP") == "Something"
    assert tm.clean_album("OK Computer") == "OK Computer"


def test_tokens_fold_latin_accents_but_keep_other_scripts():
    assert tm.tokens("Beyoncé – Déjà Vu") == ["beyonce", "deja", "vu"]
    devanagari = tm.tokens("तुम ही हो")
    assert len(devanagari) == 3 and all(devanagari)
    assert tm.tokens("Can't Stop") == ["cant", "stop"]


def test_artist_matching():
    assert tm.artist_matches(["KAROL G"], "Music\\Karol G\\Album\\01 - Song.flac")
    assert tm.artist_matches(["Radiohead"], "radiohead - in rainbows")
    assert tm.artist_matches(["Don Toliver"], "Don Toliver feat. Someone")
    assert tm.artist_matches(["A$AP ROCKY"], "ASAP Rocky - LONG.LIVE.A$AP")
    assert not tm.artist_matches(["Coldplay"], "Music\\Radiohead\\OK Computer\\01 - Airbag.flac")


def test_parse_remote_path_common_layouts():
    guess = tm.parse_remote_path("Music\\Radiohead\\In Rainbows (2007) [FLAC 24-96]\\03 - Nude.flac")
    assert guess == {"artist": "Radiohead", "album": "In Rainbows", "title": "Nude", "track": 3}

    guess = tm.parse_remote_path("share\\Joji - BALLADS 1\\05. Joji - SLOW DANCING IN THE DARK.flac")
    assert guess["artist"] == "Joji" and guess["album"] == "BALLADS 1"
    assert guess["title"] == "SLOW DANCING IN THE DARK" and guess["track"] == 5

    guess = tm.parse_remote_path("Downloads\\Adele - Hello.mp3")
    assert guess["artist"] == "Adele" and guess["title"] == "Hello"

    guess = tm.parse_remote_path("Music\\Artist\\Album\\CD1\\01 Track.flac")
    assert guess["album"] == "Album" and guess["artist"] == "Artist" and guess["title"] == "Track"


def test_search_query_is_soulseek_friendly():
    assert tm.search_query("KAROL G", "BbY WOW") == "KAROL BbY WOW"
    assert tm.search_query("Don Toliver", "VOGUE (feat. Tame Impala & FKA twigs)") == "Don Toliver VOGUE"
    assert tm.search_query("Simon & Garfunkel", "The Boxer") == "Simon The Boxer"
    assert tm.search_query(None, "Can't Stop", include_artist=False) == "Can Stop"


def test_similarity():
    assert tm.similarity("Karma Police", "karma police") == 1.0
    assert tm.similarity("Karma Police", "Paranoid Android") < 0.5
