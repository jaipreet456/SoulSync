"""Read public Apple Music playlists.

Primary source: the public playlist web page, which embeds the playlist as
JSON (``<script id="serialized-server-data">``).  No account or token needed.

Optional: Apple's official MusicKit catalog API, used only when the user has
configured their own Apple Developer token in Settings (needed for playlists
whose page does not embed every track).
"""

import json
import re
import urllib.error
import urllib.parse
import urllib.request

USER_AGENT = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
              "Chrome/140.0 Safari/537.36")
_URL_RE = re.compile(r"^https?://(?:embed\.)?music\.apple\.com/(?P<sf>[a-z]{2})/playlist/(?:[^/?#]+/)?"
                     r"(?P<id>pl\.[A-Za-z0-9.\-]+)", re.IGNORECASE)
_DATA_RE = re.compile(r'<script[^>]*id="serialized-server-data"[^>]*>(.*?)</script>', re.S)
_LD_RE = re.compile(r'<script[^>]*id=["\']?schema:music-playlist["\']?[^>]*>(.*?)</script>', re.S)
_ISO_DURATION_RE = re.compile(r"^PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+(?:\.\d+)?)S)?$")


class AppleMusicError(Exception):
    pass


def parse_url(url):
    """Return (storefront, playlist_id) or raise AppleMusicError."""
    match = _URL_RE.match((url or "").strip())
    if not match:
        raise AppleMusicError("Not an Apple Music playlist link. Expected something like "
                              "https://music.apple.com/us/playlist/name/pl.xxxxxxxx")
    return match.group("sf").lower(), match.group("id")


def _http_get(url, headers=None, timeout=30):
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept-Language": "en-US,en;q=0.8",
                                                   **(headers or {})})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as error:
        if error.code == 404:
            raise AppleMusicError("Playlist not found (is it public?)") from None
        raise AppleMusicError(f"Apple Music returned HTTP {error.code}") from None
    except urllib.error.URLError as error:
        raise AppleMusicError(f"Could not reach Apple Music: {error.reason}") from None


def _artwork(dictionary, size=600):
    url = (dictionary or {}).get("url") if isinstance(dictionary, dict) else None
    if not url:
        return None
    return url.replace("{w}", str(size)).replace("{h}", str(size)).replace("{f}", "jpg").replace("{c}", "")


def _iso_duration_ms(text):
    match = _ISO_DURATION_RE.match(text or "")
    if not match:
        return None
    hours, minutes, seconds = match.groups()
    return int(((int(hours or 0) * 60 + int(minutes or 0)) * 60 + float(seconds or 0)) * 1000)


def _split_artist_name(name):
    parts = re.split(r"\s*(?:,|&)\s*", name or "")
    return [part for part in (p.strip() for p in parts) if part]


def parse_page(html):
    """Parse a playlist page. Returns a playlist dict."""
    match = _DATA_RE.search(html)
    if match:
        try:
            playlist = _parse_server_data(json.loads(match.group(1)))
            if playlist["tracks"]:
                return playlist
        except (ValueError, KeyError, TypeError, IndexError):
            pass

    match = _LD_RE.search(html)
    if match:
        try:
            return _parse_ld_json(json.loads(match.group(1)))
        except (ValueError, KeyError, TypeError):
            pass

    raise AppleMusicError("Could not find the track list on the playlist page "
                          "(Apple may have changed their page format).")


def _parse_server_data(data):
    pages = data.get("data") if isinstance(data, dict) else data
    if isinstance(pages, list):
        page = pages[0]["data"]
    else:
        page = pages["data"] if "sections" not in pages else pages

    header = {}
    tracks = []
    for section in page["sections"]:
        kind = section.get("itemKind")
        if kind == "containerDetailHeaderLockup" and section.get("items"):
            header = section["items"][0]
        elif kind == "trackLockup":
            for item in section.get("items") or []:
                track = _parse_track_lockup(item)
                if track:
                    tracks.append(track)

    curator = ", ".join(link.get("title", "") for link in header.get("subtitleLinks") or [] if link.get("title"))
    for index, track in enumerate(tracks):
        track["position"] = index + 1

    track_count = header.get("trackCount") or len(tracks)
    return {
        "name": header.get("title") or "Apple Music playlist",
        "curator": curator or None,
        "description": None,
        "artwork": _artwork((header.get("artwork") or {}).get("dictionary")),
        "track_count": track_count,
        "tracks": tracks,
        "truncated": track_count > len(tracks),
        "source": "page",
    }


def _parse_track_lockup(item):
    title = (item.get("title") or "").strip()
    if not title:
        return None
    artists = [link.get("title") for link in item.get("subtitleLinks") or [] if link.get("title")]
    if not artists and item.get("artistName"):
        artists = _split_artist_name(item["artistName"])
    album = None
    tertiary = item.get("tertiaryLinks") or []
    if tertiary:
        album = tertiary[0].get("title")
    descriptor = item.get("contentDescriptor") or {}
    apple_id = (descriptor.get("identifiers") or {}).get("storeAdamID")
    return {
        "title": title,
        "artists": artists,
        "artist": item.get("artistName") or ", ".join(artists),
        "album": album or "",
        "duration_ms": int(item.get("duration") or 0) or None,
        "apple_id": apple_id,
        "explicit": bool(item.get("showExplicitBadge")),
        "artwork": _artwork((item.get("artwork") or {}).get("dictionary"), 120),
        "track_number": item.get("trackNumber"),
    }


def _parse_ld_json(data):
    tracks = []
    for index, item in enumerate(data.get("track") or []):
        by_artist = item.get("byArtist")
        artists = []
        if isinstance(by_artist, list):
            artists = [artist.get("name") for artist in by_artist if artist.get("name")]
        elif isinstance(by_artist, dict) and by_artist.get("name"):
            artists = [by_artist["name"]]
        album = item.get("inAlbum", {}).get("name") if isinstance(item.get("inAlbum"), dict) else ""
        tracks.append({"title": item.get("name", ""), "artists": artists, "artist": ", ".join(artists),
                       "album": album or "", "duration_ms": _iso_duration_ms(item.get("duration")),
                       "apple_id": (item.get("url") or "").rstrip("/").rsplit("/", 1)[-1] or None,
                       "explicit": False, "artwork": None, "track_number": None, "position": index + 1})
    track_count = data.get("numTracks") or len(tracks)
    return {"name": data.get("name") or "Apple Music playlist",
            "curator": (data.get("author") or {}).get("name") if isinstance(data.get("author"), dict) else None,
            "description": data.get("description"), "artwork": None, "track_count": track_count,
            "tracks": tracks, "truncated": track_count > len(tracks), "source": "ld+json",
            "missing_artists": any(not track["artists"] for track in tracks)}


def fetch_catalog_playlist(storefront, playlist_id, developer_token):
    """Official MusicKit catalog API (needs the user's own Apple Developer token)."""
    base = f"https://api.music.apple.com/v1/catalog/{storefront}/playlists/{urllib.parse.quote(playlist_id)}"
    headers = {"Authorization": f"Bearer {developer_token}"}
    meta = json.loads(_http_get(base, headers))["data"][0]
    attributes = meta.get("attributes", {})
    tracks = []
    url = base + "/tracks?limit=100"
    while url:
        payload = json.loads(_http_get(url, headers))
        for item in payload.get("data", []):
            attrs = item.get("attributes", {})
            tracks.append({
                "title": attrs.get("name", ""),
                "artists": _split_artist_name(attrs.get("artistName", "")),
                "artist": attrs.get("artistName", ""),
                "album": attrs.get("albumName", ""),
                "duration_ms": attrs.get("durationInMillis"),
                "apple_id": item.get("id"),
                "isrc": attrs.get("isrc"),
                "explicit": attrs.get("contentRating") == "explicit",
                "artwork": _artwork(attrs.get("artwork"), 120),
                "track_number": attrs.get("trackNumber"),
                "position": len(tracks) + 1,
            })
        next_path = payload.get("next")
        url = f"https://api.music.apple.com{next_path}" if next_path else None
    return {"name": attributes.get("name") or "Apple Music playlist", "curator": attributes.get("curatorName"),
            "description": (attributes.get("description") or {}).get("standard"),
            "artwork": _artwork(attributes.get("artwork")), "track_count": len(tracks), "tracks": tracks,
            "truncated": False, "source": "api"}


def fetch_playlist(url, developer_token=None):
    """Fetch and parse a public playlist URL."""
    storefront, playlist_id = parse_url(url)
    playlist = None
    error = None
    try:
        playlist = parse_page(_http_get(f"https://music.apple.com/{storefront}/playlist/{playlist_id}"))
    except AppleMusicError as exc:
        error = exc

    needs_api = playlist is None or playlist.get("truncated") or playlist.get("missing_artists")
    if needs_api and developer_token and not playlist_id.startswith("pl.u-"):
        try:
            playlist = fetch_catalog_playlist(storefront, playlist_id, developer_token)
        except (AppleMusicError, KeyError, IndexError, ValueError) as exc:
            if playlist is None:
                raise AppleMusicError(f"Apple Music API failed: {exc}") from None

    if playlist is None:
        raise error or AppleMusicError("Could not read playlist")

    playlist.update({"url": url, "storefront": storefront, "id": playlist_id})
    return playlist
