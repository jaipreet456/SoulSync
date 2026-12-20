"""Deterministic, realistic library and playlist data for matching tests and benchmarks.

Shaped like a real ~1,500-track personal library on two drives:

* titles are mostly short (median about 10 characters, one or two words), with
  ``(feat. …)`` credits, version annotations and some non-Latin titles;
* about 78 % of the files carry an ISRC;
* the same recording exists on both drives (cross-drive duplicates), and some
  titles exist by several artists.

Playlists mix tracks that are in the library (sometimes with Apple-style title
decorations), alternate versions of library tracks (live, demo, acoustic,
remix, radio edit, re-recorded, Taylor's Version, remasters), misspelt titles,
ISRC-only matches, same-title-other-artist tracks and new songs.  Every
playlist track carries ``kind`` (its category) and, for library-derived ones,
``source`` (the library row it came from) so tests can check the outcome.

Nothing here comes from a real library: names are built from syllables and
word lists.
"""

import random

SYLLABLES = ["ka", "ri", "mo", "zen", "la", "dor", "vi", "nax", "tel", "sa", "ru", "phi", "jo", "ven", "ma",
             "lu", "ko", "tri", "an", "bel", "cy", "dra", "fen", "gu", "hal", "is", "jun", "kir", "mel", "nor"]
WORDS = ["love", "night", "you", "dream", "fire", "heart", "blue", "girl", "home", "light", "rain", "gold",
         "summer", "dance", "world", "time", "baby", "money", "quiet", "maple", "harbor", "lights", "stars",
         "ocean", "river", "honey", "ghost", "angel", "devil", "paradise", "midnight", "sunrise", "shadow",
         "mirror", "window", "letter", "promise", "secret", "storm", "thunder", "silver", "velvet", "diamond",
         "wild", "young", "free", "lost", "high", "low", "cold", "hot", "slow", "fast", "sweet", "bitter",
         "broken", "golden", "electric", "neon", "city", "street", "road", "train", "car", "boat", "bridge",
         "island", "mountain", "desert", "forest", "garden", "flower", "rose", "lily", "ivy", "jade", "ruby",
         "kiss", "touch", "feel", "breathe", "run", "fall", "rise", "fly", "drive", "stay", "go", "come",
         "back", "again", "forever", "never", "always", "tonight", "today", "tomorrow", "yesterday", "morning",
         "the", "a", "my", "your", "in", "of", "to", "me", "on", "with", "without", "for", "all", "no", "one",
         "dil", "ishq", "yaar", "pyaar", "sohni", "jatt", "mitran", "naina", "raatan", "chann", "kudi", "gabru",
         "tera", "mera", "sajna", "mahi", "nachle", "vela", "noor", "lover", "echo", "summit", "canyon"]
NON_LATIN = ["ਦਿਲ", "ਸੋਹਣੀ", "ਯਾਰ", "दिल", "प्यार", "사랑", "밤", "夜", "愛", "café", "señorita", "mañana", "déjà"]
VERSION_STRONG = ["Live", "Live at Wembley", "Demo", "Acoustic", "Acoustic Version", "Remix", "Radio Edit",
                  "Re-Recorded", "Taylor's Version", "Instrumental", "Extended Mix", "Sped Up"]
VERSION_SOFT = ["2011 Remaster", "Remastered 2009", "Deluxe Edition", "Anniversary Edition"]
SPELLING = [("colour", "color"), ("you", "u"), ("night", "nite"), ("light", "lite"), ("love", "luv")]


class Generator:

    def __init__(self, seed=1455):
        self.rng = random.Random(seed)
        self._isrc = 0

    # Names #

    def name(self, parts=(2, 3)):
        return "".join(self.rng.choice(SYLLABLES) for _ in range(self.rng.randint(*parts))).capitalize()

    def artist(self):
        return " ".join(self.name() for _ in range(self.rng.choice((1, 1, 2))))

    def isrc(self):
        self._isrc += 1
        return f"QZ{self.rng.choice('ABCDEFGH')}{self.rng.choice('ABCDEFGH')}{26:02d}{self._isrc:05d}"

    def title_words(self):
        count = self.rng.choices((1, 2, 3, 4, 5, 6, 7), weights=(32, 34, 19, 8, 4, 2, 1))[0]
        if self.rng.random() < 0.04:
            return [self.rng.choice(NON_LATIN) for _ in range(min(count, 2))]
        return [self.rng.choice(WORDS) for _ in range(count)]

    def title(self):
        return " ".join(self.title_words()).title()

    # Library #

    def library(self, size=1500, cross_drive=80, other_artist=40):
        """Rows for ``add_track``: dicts with root ("ssd"/"hdd"), relpath and tag fields."""
        rng = self.rng
        artists = [self.artist() for _ in range(215)]
        albums = {artist: [self.title() for _ in range(rng.randint(1, 4))] for artist in artists}
        rows, seen = [], set()
        while len(rows) < size - cross_drive - other_artist:
            artist = rng.choice(artists)
            album = rng.choice(albums[artist])
            title = self.title()
            roll = rng.random()
            if roll < 0.08:
                title += f" (feat. {rng.choice(artists)})"
            elif roll < 0.12:
                title += f" ({rng.choice(VERSION_STRONG)})"
            elif roll < 0.13:
                title += f" - {rng.choice(VERSION_SOFT)}"
            key = (title.lower(), artist)
            if key in seen:
                continue
            seen.add(key)
            number = rng.randint(1, 14)
            rows.append({
                "root": "ssd" if rng.random() < 0.7 else "hdd",
                "relpath": f"{artist}/{album}/{number:02d} {title}.{rng.choice(('flac', 'flac', 'mp3', 'm4a'))}",
                "title": title, "artist": artist, "albumartist": artist, "album": album,
                "folder_artist": artist, "folder_album": album, "track_no": number,
                "duration": round(rng.uniform(120, 420), 1),
                "isrc": self.isrc() if rng.random() < 0.78 else None,
            })
        # The same recording on both drives (e.g. a copy made long ago)
        for row in rng.sample(rows, cross_drive):
            copy = dict(row)
            copy["root"] = "hdd" if row["root"] == "ssd" else "ssd"
            copy["relpath"] = "Backup/" + row["relpath"].rsplit(".", 1)[0] + ".mp3"
            copy["duration"] = round(row["duration"] + rng.uniform(-0.8, 0.8), 1)
            rows.append(copy)
        # The same title by someone else
        for row in rng.sample(rows[:size // 2], other_artist):
            artist = rng.choice([name for name in artists if name != row["artist"]])
            rows.append(dict(row, artist=artist, albumartist=artist, folder_artist=artist,
                             relpath=f"{artist}/Singles/{row['title']}.flac",
                             duration=round(rng.uniform(120, 420), 1), isrc=self.isrc()))
        return rows

    # Playlists #

    def playlist(self, library_rows, size):
        """Apple-like playlist tracks with ``kind`` and ``source``."""
        rng = self.rng
        plain = [row for row in library_rows if "(" not in row["title"] and " - " not in row["title"]]
        kinds = rng.choices(["exact", "decorated", "alternate", "remaster", "misspelt", "isrc_only",
                             "other_artist", "new"], weights=(30, 8, 8, 3, 4, 3, 3, 41), k=size)
        tracks = []
        for position, kind in enumerate(kinds):
            if kind == "new":
                title = self.title() + " " + self.name((3, 4))      # a word no library title contains
                track = {"title": title, "artists": [self.artist()], "album": self.title(),
                         "duration_ms": rng.randint(120, 420) * 1000, "isrc": self.isrc()}
            else:
                row = rng.choice(plain if kind in ("decorated", "alternate", "remaster", "misspelt") else library_rows)
                seconds = row.get("duration") or rng.uniform(120, 420)
                track = {"title": row["title"] or "", "artists": [row["artist"]] if row.get("artist") else [],
                         "album": row["album"], "duration_ms": int((seconds + rng.uniform(-1.5, 1.5)) * 1000),
                         "isrc": row["isrc"], "track_number": row["track_no"], "source": row}
                if kind == "decorated":
                    track["title"] = row["title"] + rng.choice((" (feat. Someone Else)", " - Single Version",
                                                                " (Explicit)", " [Album Version]"))
                elif kind == "alternate":
                    track["title"] = f"{row['title']} ({rng.choice(VERSION_STRONG)})"
                    track["isrc"] = self.isrc()
                elif kind == "remaster":
                    track["title"] = f"{row['title']} - {rng.choice(VERSION_SOFT)}"
                    track["isrc"] = None
                elif kind == "misspelt":
                    title = row["title"]
                    for old, new in SPELLING:
                        if old in title.lower():
                            title = title.lower().replace(old, new).title()
                            break
                    else:
                        title = title[:-1] if len(title) > 6 else title + "s"
                    track["title"] = title
                    track["isrc"] = None
                elif kind == "isrc_only":
                    track["title"] = row["title"] + " (Original Mix)" if row["isrc"] else row["title"]
                elif kind == "other_artist":
                    track["artists"] = [self.artist()]
                    track["isrc"] = None
            track["kind"] = kind
            track["position"] = position
            tracks.append(track)
        return tracks


def wanted(track):
    """The fields the bridge receives for a playlist track (no test-only keys)."""
    return {key: track.get(key) for key in ("title", "artists", "album", "duration_ms", "isrc", "track_number")}


ROW_FIELDS = ("title", "artist", "albumartist", "album", "folder_artist", "folder_album", "track_no", "duration",
              "isrc")


def build_index(base_dir, rows):
    """A LibraryIndex over an SSD root and an HDD root (a separate drive) holding *rows*.

    Returns (index, db, roots) where roots maps "ssd"/"hdd" to the root folders.
    """
    import os

    from drives import FakeProbe, add_track
    from ssbridge.db import Database
    from ssbridge.library import LibraryIndex

    ssd = os.path.join(base_dir, "srv", "soulseek")
    hdd = os.path.join(base_dir, "mnt", "hdd")
    roots = {"ssd": ssd, "hdd": os.path.join(hdd, "Music")}
    for path in roots.values():
        os.makedirs(path, exist_ok=True)
    settings = {"library_roots": [roots["ssd"], roots["hdd"]],
                "dest_root": os.path.join(roots["hdd"], "SoulSync-Test"), "dest_volume": "uuid:hdd"}
    db = Database(os.path.join(base_dir, "data"))
    index = LibraryIndex(db, lambda: settings, probe=FakeProbe({hdd: ("uuid:hdd", "hdd")}))
    index._scan()   # registers both (empty) folders and their drives
    with db.transaction():
        for row in rows:
            add_track(db, roots[row["root"]], row["relpath"], **{key: row.get(key) for key in ROW_FIELDS})
    index._reload()
    return index, db, roots
