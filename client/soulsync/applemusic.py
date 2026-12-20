"""Read public Apple Music playlists — completely, or say exactly what is missing.

Two sources:

* **Apple Music API** (``api.music.apple.com``), used when the user has added
  their own Apple Developer (MusicKit) token in Settings.  It returns every
  track, 100 per page, with ISRC codes.  Works for curated playlists and for
  public user playlists (``pl.u-…``).
* **The public playlist web page**, which embeds the playlist as JSON
  (``<script id="serialized-server-data">``).  No token needed, but Apple
  only embeds the first 300 tracks; for longer playlists the page announces a
  next page (``nextIntent``, a ``PlaylistPaginationIntent`` pointing at the
  API) and every count on it, including ``trackCount``, says 300.  The true
  total is not on the page.  SoulSync does not use the token embedded in
  Apple's web player.

Every result carries an ``import`` report (see ``_report``): how many tracks
Apple reports, how many were retrieved, duplicates, entries Apple could not
return, pages that failed to load and where to resume.  ``complete`` is True
only when the whole playlist was read; an incomplete playlist is never
presented as complete.
"""

import http.client
import json
import re
import socket
import time
import urllib.error
import urllib.parse
import urllib.request

USER_AGENT = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
              "Chrome/140.0 Safari/537.36")
API_ROOT = "https://api.music.apple.com"
PAGE_LIMIT = 100           # the most Apple returns per page of playlist tracks
RETRIES = 3                # attempts per page before it counts as failed
MAX_TRACKS = 20_000        # safety stop for a misbehaving paginator
TOKEN_HINT = ("Add your Apple Music developer token in Settings → Apple Music to import the whole playlist "
              "(see docs/APPLE_MUSIC.md).")

_URL_RE = re.compile(r"^https?://(?:embed\.)?music\.apple\.com/(?P<sf>[a-z]{2})/playlist/(?:[^/?#]+/)?"
                     r"(?P<id>pl\.[A-Za-z0-9.\-]+)", re.IGNORECASE)
_DATA_RE = re.compile(r'<script[^>]*id="serialized-server-data"[^>]*>(.*?)</script>', re.S)
_LD_RE = re.compile(r'<script[^>]*id=["\']?schema:music-playlist["\']?[^>]*>(.*?)</script>', re.S)
_ISO_DURATION_RE = re.compile(r"^PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+(?:\.\d+)?)S)?$")


class AppleMusicError(Exception):
    """*status*: HTTP status if any; *transient*: worth retrying (network trouble, 429, 5xx)."""

    def __init__(self, message, status=None, transient=False):
        super().__init__(message)
        self.status = status
        self.transient = transient


class TokenRejected(AppleMusicError):
    pass


def parse_url(url):
    """Return (storefront, playlist_id) or raise AppleMusicError."""
    match = _URL_RE.match((url or "").strip())
    if not match:
        raise AppleMusicError("Not an Apple Music playlist link. Expected something like "
                              "https://music.apple.com/us/playlist/name/pl.xxxxxxxx")
    return match.group("sf").lower(), match.group("id")


# HTTP #

def _http_get(url, headers=None, timeout=30):
    """GET *url* and return the body.  Errors never include request headers (the token)."""
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept-Language": "en-US,en;q=0.8",
                                                   **(headers or {})})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as error:
        if error.code in (401, 403):
            raise TokenRejected(f"Apple Music refused the request (HTTP {error.code})", error.code) from None
        if error.code == 404:
            raise AppleMusicError("Playlist not found (is it public?)", 404) from None
        retry_after = error.headers.get("Retry-After") if error.headers else None
        failure = AppleMusicError(f"Apple Music returned HTTP {error.code}", error.code,
                                  transient=error.code == 429 or error.code >= 500)
        failure.retry_after = retry_after
        raise failure from None
    except urllib.error.URLError as error:
        raise AppleMusicError(f"Could not reach Apple Music: {error.reason}", transient=True) from None
    except (TimeoutError, socket.timeout):
        raise AppleMusicError("Apple Music did not answer in time", transient=True) from None
    except (http.client.HTTPException, ConnectionError, OSError) as error:
        raise AppleMusicError(f"The connection to Apple Music was interrupted ({type(error).__name__})",
                              transient=True) from None


def _get(url, headers=None, sleep=time.sleep, retries=RETRIES, parse_json=True):
    """GET with retries for transient failures; returns text or parsed JSON."""
    for attempt in range(retries):
        try:
            body = _http_get(url, headers)
            if not parse_json:
                return body
            try:
                return json.loads(body)
            except ValueError:
                raise AppleMusicError("Apple Music sent an incomplete or invalid reply", transient=True) from None
        except AppleMusicError as error:
            if not error.transient or attempt == retries - 1:
                raise
            wait = 2 ** attempt
            try:
                wait = max(wait, min(30.0, float(getattr(error, "retry_after", None) or 0)))
            except ValueError:
                pass
            sleep(wait)
    raise AppleMusicError("unreachable")  # pragma: no cover


# Parsing helpers #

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


def _offset_of(path):
    try:
        return int(urllib.parse.parse_qs(urllib.parse.urlparse(path).query).get("offset", [None])[0])
    except (TypeError, ValueError):
        return None


# Import report #

def _report(source, tracks, reported_total=None, at_least=None, unavailable=None, failed_pages=None,
            next_offset=None, note=None):
    """What was imported, and whether it is the whole playlist."""
    unavailable = unavailable or []
    failed_pages = failed_pages or []
    retrieved = len(tracks)
    accounted = retrieved + len(unavailable)
    # Only once every page was read: tracks after a failed page are "not loaded yet", not "not returned"
    finished = not failed_pages and next_offset is None
    not_returned = max(0, reported_total - accounted) if reported_total is not None and finished else 0
    complete = not failed_pages and next_offset is None and at_least is None and not not_returned
    duplicates = sum(1 for track in tracks if track.get("duplicate_of"))
    if complete:
        message = f"Complete: all {reported_total if reported_total is not None else retrieved} tracks imported"
    elif reported_total is not None:
        message = f"Incomplete: {retrieved} of {reported_total} tracks imported"
    else:
        message = f"Incomplete: {retrieved} tracks imported; the playlist has at least {at_least or retrieved + 1}"
    details = []
    if duplicates:
        details.append(f"{duplicates} duplicate entr{'ies' if duplicates != 1 else 'y'}")
    if unavailable:
        details.append(f"{len(unavailable)} unavailable on Apple Music")
    if not_returned:
        details.append(f"{not_returned} not returned by Apple")
    if failed_pages:
        details.append(f"{len(failed_pages)} page{'s' if len(failed_pages) != 1 else ''} failed to load")
    if details:
        message += " (" + ", ".join(details) + ")"
    return {
        "source": source, "complete": complete, "reported_total": reported_total,
        "at_least": at_least, "retrieved": retrieved, "duplicates": duplicates,
        "unavailable": len(unavailable), "unavailable_positions": [item["position"] for item in unavailable],
        "not_returned": not_returned, "failed_pages": failed_pages, "next_offset": next_offset,
        "message": message, "note": note,
    }


def _mark_duplicates(tracks):
    """Flag repeated entries; never on title alone, so alternate versions stay separate.

    Same Apple ID → the same entry added twice ("same_entry").  Same ISRC under
    another Apple ID → the same recording from another release ("same_recording").
    Live/remix/remaster/re-recorded versions have their own ISRC and Apple ID.
    """
    by_id, by_isrc = {}, {}
    for track in tracks:
        track.pop("duplicate_of", None)
        track.pop("duplicate_kind", None)
        apple_id, isrc = track.get("apple_id"), (track.get("isrc") or "").upper() or None
        first = by_id.get(apple_id) if apple_id else None
        kind = "same_entry"
        if first is None and isrc:
            first, kind = by_isrc.get(isrc), "same_recording"
        if first is not None:
            track["duplicate_of"] = first["position"]
            track["duplicate_kind"] = kind
        else:
            if apple_id:
                by_id[apple_id] = track
            if isrc:
                by_isrc[isrc] = track
    return tracks


# Public web page #

def parse_page(html):
    """Parse a playlist page. Returns a playlist dict with an ``import`` report."""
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
    _mark_duplicates(tracks)

    # Apple embeds at most 300 tracks and then points at the next page of the API.  On such a page
    # "trackCount" is the number embedded, not the size of the playlist: the real total is unknown.
    next_intent = page.get("nextIntent") or {}
    more = bool(next_intent) and ("Pagination" in str(next_intent.get("$kind") or "")
                                  or "offset=" in str(next_intent.get("url") or ""))
    header_count = header.get("trackCount")
    if more:
        report = _report("page", tracks, at_least=len(tracks) + 1,
                         next_offset=_offset_of(next_intent.get("url") or "") or len(tracks),
                         note=f"Apple's public page only lists the first {len(tracks)} tracks of this playlist and "
                              f"does not say how many there are in total. {TOKEN_HINT}")
    elif isinstance(header_count, int) and header_count > len(tracks):
        report = _report("page", tracks, reported_total=header_count, note=TOKEN_HINT)
    else:
        report = _report("page", tracks, reported_total=len(tracks))
    return _playlist(header.get("title"), curator or None, None,
                     _artwork((header.get("artwork") or {}).get("dictionary")), tracks, report)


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
        "apple_id": str(apple_id) if apple_id else None,
        "isrc": None,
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
                       "apple_id": (item.get("url") or "").rstrip("/").rsplit("/", 1)[-1] or None, "isrc": None,
                       "explicit": False, "artwork": None, "track_number": None, "position": index + 1})
    _mark_duplicates(tracks)
    total = data.get("numTracks")
    total = total if isinstance(total, int) and total >= len(tracks) else len(tracks)
    playlist = _playlist(data.get("name"),
                         (data.get("author") or {}).get("name") if isinstance(data.get("author"), dict) else None,
                         data.get("description"), None, tracks,
                         _report("ld+json", tracks, reported_total=total,
                                 note=TOKEN_HINT if total > len(tracks) else None))
    playlist["missing_artists"] = any(not track["artists"] for track in tracks)
    return playlist


def _playlist(name, curator, description, artwork, tracks, report):
    return {"name": name or "Apple Music playlist", "curator": curator, "description": description,
            "artwork": artwork, "tracks": tracks, "import": report,
            # Older names, kept for callers that still read them
            "track_count": report["reported_total"] if report["reported_total"] is not None else report["at_least"],
            "truncated": not report["complete"], "source": report["source"]}


# Apple Music API #

def _api_track(item, position):
    """A playlist entry from the API, or None if Apple returned it without usable data."""
    attrs = item.get("attributes") or {}
    title = (attrs.get("name") or "").strip()
    if not title:
        return None
    return {
        "title": title,
        "artists": _split_artist_name(attrs.get("artistName", "")),
        "artist": attrs.get("artistName", ""),
        "album": attrs.get("albumName", ""),
        "duration_ms": attrs.get("durationInMillis"),
        "apple_id": str(item.get("id")) if item.get("id") else None,
        "isrc": attrs.get("isrc"),
        "explicit": attrs.get("contentRating") == "explicit",
        "artwork": _artwork(attrs.get("artwork"), 120),
        "track_number": attrs.get("trackNumber"),
        "disc_number": attrs.get("discNumber"),
        "kind": "video" if item.get("type") == "music-videos" else "song",
        "position": position,
    }


def fetch_catalog_playlist(storefront, playlist_id, developer_token, resume=None, sleep=time.sleep):
    """The whole playlist from the official Apple Music API (needs the user's own developer token).

    Pages of 100 are read until Apple reports no next page and the reported
    total is reached.  A page that still fails after ``RETRIES`` attempts ends
    the import early: the result is marked incomplete with the failed offset,
    and passing it back as *resume* continues from there.
    """
    base = f"{API_ROOT}/v1/catalog/{storefront}/playlists/{urllib.parse.quote(playlist_id)}"
    headers = {"Authorization": f"Bearer {developer_token}"}
    if resume and resume.get("import", {}).get("source") == "api":
        info = {key: resume.get(key) for key in ("name", "curator", "description", "artwork")}
        tracks = [dict(track) for track in resume["tracks"]]
        unavailable = [{"position": position} for position in resume["import"].get("unavailable_positions") or []]
        offset = resume["import"].get("next_offset") or 0
        total = resume["import"].get("reported_total")
    else:
        meta = _get(base, headers, sleep)["data"][0]
        attributes = meta.get("attributes") or {}
        info = {"name": attributes.get("name"), "curator": attributes.get("curatorName"),
                "description": (attributes.get("description") or {}).get("standard"),
                "artwork": _artwork(attributes.get("artwork"))}
        tracks, unavailable, offset, total = [], [], 0, None

    failed_pages = []
    next_offset = None
    while offset is not None:
        if offset >= MAX_TRACKS:
            failed_pages.append({"offset": offset, "error": f"Stopped after {MAX_TRACKS} tracks"})
            next_offset = offset
            break
        url = f"{base}/tracks?limit={PAGE_LIMIT}&offset={offset}"
        try:
            payload = _get(url, headers, sleep)
        except AppleMusicError as error:
            if isinstance(error, TokenRejected) and not tracks:
                raise
            failed_pages.append({"offset": offset, "error": str(error)})
            next_offset = offset
            break
        items = payload.get("data") or []
        reported = (payload.get("meta") or {}).get("total")
        if isinstance(reported, int):
            total = reported
        for index, item in enumerate(items):
            track = _api_track(item, offset + index + 1)
            if track is None:
                unavailable.append({"position": offset + index + 1, "id": item.get("id")})
            else:
                tracks.append(track)
        following = _offset_of(payload.get("next") or "") if payload.get("next") else None
        if not items:
            offset = None
        elif following is not None and following > offset:
            offset = following
        elif total is not None and offset + len(items) < total:
            offset += len(items)          # Apple sometimes leaves out "next"; the total says there is more
        else:
            offset = None

    _mark_duplicates(tracks)
    if total is None and not failed_pages:
        total = len(tracks) + len(unavailable)
    note = None
    report = _report("api", tracks, reported_total=total, unavailable=unavailable, failed_pages=failed_pages,
                     next_offset=next_offset)
    if failed_pages:
        note = "Some pages could not be loaded from Apple Music. Try again to load the rest."
    elif report["not_returned"]:
        note = (f"Apple Music reports {total} tracks but returned only {len(tracks) + len(unavailable)}; "
                "the others may not be available in this country's catalogue. Try again later.")
    report["note"] = note
    return _playlist(info["name"], info["curator"], info["description"], info["artwork"], tracks, report)


def fetch_playlist(url, developer_token=None, resume=None, sleep=time.sleep):
    """Fetch a public playlist: all of it through the API when a token is set, else the public page.

    *resume*: an earlier, incomplete result of this function; loading continues
    where it stopped (failed API pages) instead of starting again.
    """
    storefront, playlist_id = parse_url(url)
    playlist = None
    api_problem = None
    if developer_token:
        try:
            playlist = fetch_catalog_playlist(storefront, playlist_id, developer_token, resume=resume, sleep=sleep)
        except TokenRejected as error:
            api_problem = (f"Apple rejected the developer token (HTTP {error.status}); it may have expired. "
                           "Add a new one in Settings → Apple Music.")
        except (AppleMusicError, KeyError, IndexError, ValueError, TypeError) as error:
            api_problem = f"The Apple Music API could not be used: {error}"

    if playlist is None:
        playlist = parse_page(_get(f"https://music.apple.com/{storefront}/playlist/{playlist_id}", sleep=sleep,
                                   parse_json=False))
        if api_problem:
            report = playlist["import"]
            report["note"] = api_problem + ((" " + report["note"].replace(TOKEN_HINT, "").strip())
                                            if report.get("note") else "")
            report["api_problem"] = api_problem

    playlist.update({"url": url, "storefront": storefront, "id": playlist_id})
    return playlist


def token_info(token):
    """What can be read from a developer token without verifying it: is it shaped like Apple's ES256 JWT,
    and when does it expire?  Never returns the token or its signature."""
    import base64
    parts = (token or "").strip().split(".")
    if len(parts) != 3 or not all(parts):
        return {"valid_format": False, "expires": None}
    try:
        def decode(part):
            return json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
        header, payload = decode(parts[0]), decode(parts[1])
    except (ValueError, TypeError):
        return {"valid_format": False, "expires": None}
    expires = payload.get("exp") if isinstance(payload.get("exp"), (int, float)) else None
    return {"valid_format": header.get("alg") == "ES256" and bool(header.get("kid")) and bool(payload.get("iss")),
            "expires": expires}


def import_summary(playlist):
    """One line for the UI, e.g. 'Complete: all 1455 tracks imported (7 duplicate entries)'."""
    report = playlist.get("import") or {}
    return report.get("message") or f"{len(playlist.get('tracks') or [])} tracks"


def track_payload(track):
    """A playlist track as sent to the SoulSync Bridge when creating or extending a job."""
    selected = track.get("selected")
    if selected is None:
        selected = not track.get("duplicate_of")
    return {key: track.get(key) for key in (
        "title", "artists", "album", "duration_ms", "apple_id", "isrc", "artwork", "track_number", "disc_number",
        "explicit", "position", "duplicate_of", "duplicate_kind")} | {"selected": bool(selected)}
