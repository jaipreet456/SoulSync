import json

import pytest

from soulsync import applemusic as am


def link(title):
    return {"title": title, "segue": {"$kind": "flowAction"}}


def page_html(tracks, track_count=None, name="My Mix"):
    header = {"id": "header", "title": name, "subtitleLinks": [link("Curator Name")],
              "trackCount": track_count if track_count is not None else len(tracks),
              "artwork": {"dictionary": {"url": "https://img.example/{w}x{h}bb.{f}"}}}
    items = []
    for index, (title, artists, album, ms) in enumerate(tracks):
        items.append({"id": f"t{index}", "title": title, "subtitleLinks": [link(a) for a in artists],
                      "tertiaryLinks": [link(album)] if album else [], "duration": ms,
                      "artistName": " & ".join(artists), "showExplicitBadge": index == 0,
                      "contentDescriptor": {"kind": "song", "identifiers": {"storeAdamID": str(1000 + index)}},
                      "artwork": {"dictionary": {"url": "https://img.example/t/{w}x{h}bb.{f}"}}})
    data = {"data": [{"intent": {}, "data": {"sections": [
        {"id": "h", "itemKind": "containerDetailHeaderLockup", "items": [header]},
        {"id": "l", "itemKind": "trackLockup", "items": items},
        {"id": "f", "itemKind": "containerDetailTracklistFooterLockup", "items": [{}]},
    ]}}]}
    return ('<html><script type="application/json" id="serialized-server-data">'
            + json.dumps(data) + "</script></html>")


def test_parse_url_variants():
    assert am.parse_url("https://music.apple.com/us/playlist/todays-hits/pl.f4d106fed2bd41149aaacabb233eb5eb") == \
        ("us", "pl.f4d106fed2bd41149aaacabb233eb5eb")
    assert am.parse_url("https://music.apple.com/in/playlist/pl.u-Example123?l=en") == ("in", "pl.u-Example123")
    for bad in ("https://open.spotify.com/playlist/x", "https://music.apple.com/us/album/x/123", ""):
        with pytest.raises(am.AppleMusicError):
            am.parse_url(bad)


def test_parse_page_extracts_full_metadata():
    html = page_html([("BbY WOW", ["KAROL G", "Judeline"], "NO ME ARREPIENTO", 225835),
                      ("Housewife", ["Tate McRae"], "Housewife - Single", 208810)])
    playlist = am.parse_page(html)
    assert playlist["name"] == "My Mix" and playlist["curator"] == "Curator Name"
    assert playlist["track_count"] == 2 and not playlist["truncated"]
    assert playlist["import"]["complete"] is True and playlist["import"]["retrieved"] == 2
    first = playlist["tracks"][0]
    assert first["title"] == "BbY WOW" and first["artists"] == ["KAROL G", "Judeline"]
    assert first["album"] == "NO ME ARREPIENTO" and first["duration_ms"] == 225835
    assert first["apple_id"] == "1000" and first["explicit"] is True and first["position"] == 1
    assert playlist["artwork"] == "https://img.example/600x600bb.jpg"


def test_truncated_playlists_are_flagged():
    playlist = am.parse_page(page_html([("A", ["X"], "B", 1000)], track_count=250))
    assert playlist["truncated"] is True
    assert playlist["import"]["complete"] is False and playlist["import"]["reported_total"] == 250


def test_ld_json_fallback():
    ld = {"@type": "MusicPlaylist", "name": "Fallback", "numTracks": 1,
          "track": [{"@type": "MusicRecording", "name": "Song", "duration": "PT3M45S",
                     "url": "https://music.apple.com/us/song/song/123"}]}
    html = ('<script id=schema:music-playlist type="application/ld+json">' + json.dumps(ld) + "</script>")
    playlist = am.parse_page(html)
    assert playlist["tracks"][0]["duration_ms"] == 225000
    assert playlist["missing_artists"] is True


def test_unparseable_page():
    with pytest.raises(am.AppleMusicError):
        am.parse_page("<html>nothing here</html>")
