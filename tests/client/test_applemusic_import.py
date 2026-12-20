"""Complete playlist import: pagination, failures, retries, duplicates and the completeness report."""

import json
import urllib.parse

import pytest

from soulsync import applemusic as am

URL = "https://music.apple.com/in/playlist/long-test/pl.u-TestPlaylist1"
TOKEN = "test-developer-token"


def song(number, apple_id=None, isrc=None, title=None):
    return {"id": str(apple_id or 100_000 + number), "type": "songs", "attributes": {
        "name": title or f"Song {number}", "artistName": f"Artist {number % 97} & Guest {number % 5}",
        "albumName": f"Album {number % 211}", "durationInMillis": 180_000 + number, "trackNumber": number % 14 + 1,
        "discNumber": 1, "isrc": isrc or f"USXX{number:08d}", "contentRating": "explicit" if number % 9 == 0 else None,
        "artwork": {"url": "https://img.example/{w}x{h}bb.jpg"}}}


class FakeApple:
    """Apple Music API and public page for one playlist of *entries* (API song dicts)."""

    def __init__(self, entries, page_limit=300, send_total=True, send_next=True):
        self.entries = entries
        self.page_limit = page_limit
        self.send_total, self.send_next = send_total, send_next
        self.failures = {}          # offset -> list of exceptions to raise, one per request
        self.requests = []
        self.token_ok = True

    def fail(self, offset, *errors):
        self.failures.setdefault(offset, []).extend(errors)

    def __call__(self, url, headers=None, timeout=30):
        self.requests.append(url)
        parsed = urllib.parse.urlparse(url)
        if parsed.netloc == "api.music.apple.com":
            assert headers["Authorization"] == f"Bearer {TOKEN}"
            if not self.token_ok:
                raise am.TokenRejected("Apple Music refused the request (HTTP 401)", 401)
            if parsed.path.endswith("/tracks"):
                query = urllib.parse.parse_qs(parsed.query)
                offset, limit = int(query["offset"][0]), int(query["limit"][0])
                assert limit == 100
                pending = self.failures.get(offset)
                if pending:
                    raise pending.pop(0)
                data = self.entries[offset:offset + limit]
                body = {"data": data}
                if self.send_total:
                    body["meta"] = {"total": len(self.entries)}
                if self.send_next and offset + limit < len(self.entries):
                    body["next"] = f"/v1/catalog/in/playlists/pl.u-TestPlaylist1/tracks?offset={offset + limit}"
                return json.dumps(body)
            return json.dumps({"data": [{"id": "pl.u-TestPlaylist1", "attributes": {
                "name": "Long Test Playlist", "curatorName": "Someone", "artwork": {"url": "https://a/{w}x{h}.jpg"}}}]})
        return self.page()

    def page(self):
        shown = self.entries[:self.page_limit]
        items = [{"id": f"i{i}", "title": e["attributes"]["name"], "artistName": e["attributes"]["artistName"],
                  "subtitleLinks": [{"title": e["attributes"]["artistName"]}],
                  "tertiaryLinks": [{"title": e["attributes"]["albumName"]}],
                  "duration": e["attributes"]["durationInMillis"],
                  "contentDescriptor": {"kind": "song", "identifiers": {"storeAdamID": e["id"]}}}
                 for i, e in enumerate(shown)]
        page = {"sections": [
            {"itemKind": "containerDetailHeaderLockup", "items": [{"title": "Long Test Playlist",
                                                                    "trackCount": len(shown)}]},
            {"itemKind": "trackLockup", "items": items}]}
        if len(self.entries) > self.page_limit:
            page["nextIntent"] = {"$kind": "PlaylistPaginationIntent", "id": "pl.u-TestPlaylist1",
                                  "url": f"/v1/catalog/in/playlists/pl.u-TestPlaylist1/tracks?l=en-GB&offset="
                                         f"{self.page_limit}"}
        return ('<script type="application/json" id="serialized-server-data">'
                + json.dumps({"data": [{"data": page}]}) + "</script>")


@pytest.fixture
def apple(monkeypatch):
    def make(count=0, entries=None, **options):
        fake = FakeApple(entries if entries is not None else [song(n) for n in range(1, count + 1)], **options)
        monkeypatch.setattr(am, "_http_get", fake)
        return fake
    return make


def load(token=TOKEN, resume=None):
    return am.fetch_playlist(URL, token, resume=resume, sleep=lambda _s: None)


def api_pages(fake):
    return [url for url in fake.requests if "/tracks?" in url]


@pytest.mark.parametrize("count, pages", [(42, 1), (100, 1), (101, 2), (250, 3), (301, 4), (420, 5), (1455, 15)])
def test_every_track_is_imported(apple, count, pages):
    fake = apple(count)
    playlist = load()
    report = playlist["import"]
    assert report["complete"] is True and report["source"] == "api"
    assert report["reported_total"] == count and report["retrieved"] == count == len(playlist["tracks"])
    assert [track["position"] for track in playlist["tracks"]] == list(range(1, count + 1))
    assert len(api_pages(fake)) == pages
    assert playlist["truncated"] is False and report["message"] == f"Complete: all {count} tracks imported"


def test_metadata_is_preserved(apple):
    apple(3)
    track = load()["tracks"][1]
    assert track == {"title": "Song 2", "artists": ["Artist 2", "Guest 2"], "artist": "Artist 2 & Guest 2",
                     "album": "Album 2", "duration_ms": 180_002, "apple_id": "100002", "isrc": "USXX00000002",
                     "explicit": False, "artwork": "https://img.example/120x120bb.jpg", "track_number": 3,
                     "disc_number": 1, "kind": "song", "position": 2}


def test_user_playlists_use_the_api_when_a_token_is_set(apple):
    """pl.u- playlists used to be read from the page only, which stops at 300."""
    fake = apple(1455)
    assert len(load()["tracks"]) == 1455
    assert not [url for url in fake.requests if url.startswith("https://music.apple.com")]


def test_without_token_the_public_page_is_marked_incomplete(apple):
    fake = apple(1455)
    playlist = load(token=None)
    report = playlist["import"]
    assert len(playlist["tracks"]) == 300 and report["source"] == "page"
    assert report["complete"] is False and playlist["truncated"] is True
    assert report["reported_total"] is None and report["at_least"] == 301 and report["next_offset"] == 300
    assert "first 300 tracks" in report["note"] and "developer token" in report["note"]
    assert report["message"] == "Incomplete: 300 tracks imported; the playlist has at least 301"
    assert not api_pages(fake)


def test_page_with_exactly_300_tracks_and_no_next_page_is_complete(apple):
    apple(300)
    playlist = load(token=None)
    assert playlist["import"]["complete"] is True and len(playlist["tracks"]) == 300


def test_missing_next_link_continues_by_offset_until_the_total(apple):
    fake = apple(350, send_next=False)
    playlist = load()
    assert playlist["import"]["complete"] is True and len(playlist["tracks"]) == 350
    assert len(api_pages(fake)) == 4


def test_without_a_total_the_next_links_are_followed_to_the_end(apple):
    apple(250, send_next=True, send_total=False)
    playlist = load()
    assert playlist["import"]["complete"] is True and len(playlist["tracks"]) == 250


def test_transient_failures_are_retried(apple):
    fake = apple(420)
    fake.fail(200, am.AppleMusicError("Apple Music returned HTTP 503", 503, transient=True),
              am.AppleMusicError("The connection to Apple Music was interrupted (IncompleteRead)", transient=True))
    playlist = load()
    assert playlist["import"]["complete"] is True and len(playlist["tracks"]) == 420
    assert len([url for url in api_pages(fake) if "offset=200" in url]) == 3


def test_a_page_that_keeps_failing_makes_the_import_incomplete_and_resumable(apple):
    fake = apple(1455)
    fake.fail(700, *[am.AppleMusicError("Apple Music did not answer in time", transient=True)] * am.RETRIES)
    first = load()
    report = first["import"]
    assert report["complete"] is False and first["truncated"] is True
    assert report["retrieved"] == 700 and report["reported_total"] == 1455 and report["next_offset"] == 700
    assert report["failed_pages"] == [{"offset": 700, "error": "Apple Music did not answer in time"}]
    assert report["message"] == "Incomplete: 700 of 1455 tracks imported (1 page failed to load)"

    before = len(fake.requests)
    second = load(resume=first)
    assert second["import"]["complete"] is True and len(second["tracks"]) == 1455
    assert [t["position"] for t in second["tracks"]] == list(range(1, 1456))
    assert all("offset=" not in url or int(url.rsplit("offset=", 1)[1]) >= 700 for url in fake.requests[before:])
    assert first["import"]["retrieved"] == 700, "the earlier result is not modified"


def test_non_transient_errors_are_not_retried(apple):
    fake = apple(300)
    fake.fail(100, am.AppleMusicError("Apple Music returned HTTP 400", 400))
    report = load()["import"]
    assert report["complete"] is False and report["failed_pages"][0]["offset"] == 100
    assert len([url for url in api_pages(fake) if "offset=100" in url]) == 1


def test_rejected_token_falls_back_to_the_page_and_says_why(apple):
    fake = apple(1455)
    fake.token_ok = False
    playlist = load()
    report = playlist["import"]
    assert report["source"] == "page" and report["complete"] is False and len(playlist["tracks"]) == 300
    assert "rejected the developer token" in report["note"] and "expired" in report["note"]
    assert TOKEN not in json.dumps(playlist)


def test_duplicates_across_pages_are_flagged_not_removed(apple):
    entries = [song(n) for n in range(1, 451)]
    entries[349] = song(5)                                   # same entry again, on page 4
    entries[399] = song(400, isrc="USXX00000010")             # same recording (ISRC) from another release
    entries[419] = song(420, title="Song 20")                 # same title as #20 but another recording
    apple(entries=entries)
    playlist = load()
    tracks = {t["position"]: t for t in playlist["tracks"]}
    assert len(playlist["tracks"]) == 450 and playlist["import"]["complete"] is True
    assert tracks[350]["duplicate_of"] == 5 and tracks[350]["duplicate_kind"] == "same_entry"
    assert tracks[400]["duplicate_of"] == 10 and tracks[400]["duplicate_kind"] == "same_recording"
    assert "duplicate_of" not in tracks[420] and "duplicate_of" not in tracks[5]
    assert playlist["import"]["duplicates"] == 2
    assert playlist["import"]["message"] == "Complete: all 450 tracks imported (2 duplicate entries)"


def test_duplicates_in_the_public_page(apple):
    entries = [song(n) for n in range(1, 11)]
    entries[7] = song(3)
    apple(entries=entries)
    playlist = load(token=None)
    assert [t.get("duplicate_of") for t in playlist["tracks"]][7] == 3
    assert playlist["import"]["duplicates"] == 1 and playlist["import"]["complete"] is True


def test_entries_apple_cannot_return_are_counted(apple):
    entries = [song(n) for n in range(1, 151)]
    entries[120] = {"id": "999", "type": "songs"}             # no attributes: unavailable in this storefront
    apple(entries=entries)
    report = load()["import"]
    assert report["retrieved"] == 149 and report["unavailable"] == 1 and report["unavailable_positions"] == [121]
    assert report["complete"] is True, "every entry is accounted for"
    assert report["message"] == "Complete: all 150 tracks imported (1 unavailable on Apple Music)"


def test_tracks_apple_reports_but_never_returns_make_it_incomplete(apple):
    fake = apple(1455)
    fake.entries = fake.entries[:1400]                       # total still says 1455
    original = fake.__call__

    def short(url, headers=None, timeout=30):
        body = original(url, headers, timeout)
        if "/tracks?" in url:
            payload = json.loads(body)
            payload["meta"] = {"total": 1455}
            return json.dumps(payload)
        return body

    import soulsync.applemusic as module
    module._http_get = short
    report = load()["import"]
    assert report["complete"] is False and report["not_returned"] == 55 and report["retrieved"] == 1400
    assert report["message"] == "Incomplete: 1400 of 1455 tracks imported (55 not returned by Apple)"


def test_runaway_pagination_is_stopped(apple, monkeypatch):
    monkeypatch.setattr(am, "MAX_TRACKS", 300)
    apple(1455)
    report = load()["import"]
    assert report["complete"] is False and report["retrieved"] == 300


@pytest.mark.parametrize("failure, transient, kind", [
    (lambda: __import__("http.client").client.IncompleteRead(b"partial", 1000), True, am.AppleMusicError),
    (lambda: ConnectionResetError(104, "reset"), True, am.AppleMusicError),
    (lambda: TimeoutError("timed out"), True, am.AppleMusicError),
    (lambda: __import__("urllib.error").error.URLError("Name or service not known"), True, am.AppleMusicError),
    (lambda: __import__("urllib.error").error.HTTPError("u", 503, "busy", {}, None), True, am.AppleMusicError),
    (lambda: __import__("urllib.error").error.HTTPError("u", 429, "slow", {"Retry-After": "2"}, None), True,
     am.AppleMusicError),
    (lambda: __import__("urllib.error").error.HTTPError("u", 401, "no", {}, None), False, am.TokenRejected),
    (lambda: __import__("urllib.error").error.HTTPError("u", 404, "gone", {}, None), False, am.AppleMusicError),
])
def test_real_network_failures_are_classified(monkeypatch, failure, transient, kind):
    def urlopen(request, timeout=30):
        assert request.get_header("Authorization") == f"Bearer {TOKEN}"
        raise failure()
    monkeypatch.setattr(am.urllib.request, "urlopen", urlopen)
    with pytest.raises(kind) as error:
        am._http_get("https://api.music.apple.com/v1/x", {"Authorization": f"Bearer {TOKEN}"})
    assert error.value.transient is transient
    assert TOKEN not in str(error.value), "error messages never contain the token"


def test_retry_after_is_honoured(monkeypatch):
    calls, waits = [], []

    def flaky(url, headers=None, timeout=30):
        calls.append(url)
        if len(calls) == 1:
            error = am.AppleMusicError("Apple Music returned HTTP 429", 429, transient=True)
            error.retry_after = "7"
            raise error
        return '{"ok": true}'
    monkeypatch.setattr(am, "_http_get", flaky)
    assert am._get("https://api.music.apple.com/v1/x", sleep=waits.append) == {"ok": True}
    assert waits == [7.0]
