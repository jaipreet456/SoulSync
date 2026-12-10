"""Read-only index of the existing music library and of SoulSync-Test.

Scanning only uses os.scandir() and tag *reads*; nothing in the library is
ever opened for writing.
"""

import json
import os
import threading
import time

from . import audio
from . import textmatch
from .paths import INCOMING_DIR, QUARANTINE_DIR, is_within
from .util import log, log_exception

try:  # Bundled with Nicotine+
    from pynicotine.external.tinytag import TinyTag  # pylint: disable=import-error
except Exception:  # pylint: disable=broad-except
    try:
        from tinytag import TinyTag  # pylint: disable=import-error
    except Exception:  # pylint: disable=broad-except
        TinyTag = None

SOURCE_LIBRARY = "library"
SOURCE_SOULSYNC = "soulsync"
CACHE_VERSION = 2


def _read_tags(path):
    if TinyTag is None:
        return {}
    try:
        tag = TinyTag.get(path, tags=True, duration=True, image=False)
    except Exception:  # pylint: disable=broad-except
        return {}

    def text(value):
        if value is None:
            return None
        value = str(value).strip().strip("\x00")
        return value or None

    track = text(getattr(tag, "track", None))
    try:
        track = int(str(track).split("/")[0]) if track else None
    except ValueError:
        track = None

    return {
        "artist": text(getattr(tag, "artist", None)),
        "albumartist": text(getattr(tag, "albumartist", None)),
        "album": text(getattr(tag, "album", None)),
        "title": text(getattr(tag, "title", None)),
        "track": track,
        "year": text(getattr(tag, "year", None)),
        "duration": round(tag.duration, 2) if getattr(tag, "duration", None) else None,
        "sample_rate": getattr(tag, "samplerate", None),
        "bit_depth": getattr(tag, "bitdepth", None),
        "bitrate": round(tag.bitrate) if getattr(tag, "bitrate", None) else None,
    }


class LibraryIndex:

    def __init__(self, data_dir, get_settings):
        self.cache_path = os.path.join(data_dir, "library-cache.json")
        self._get_settings = get_settings
        self._lock = threading.RLock()
        self.entries = []          # list of dicts
        self._by_title = {}        # normalised clean title -> [entry]
        self.state = "idle"        # idle | scanning | ready | error
        self.last_scan = None
        self.scan_progress = 0
        self.error = None
        self._thread = None
        self._load_cache()

    # Cache #

    def _load_cache(self):
        try:
            with open(self.cache_path, encoding="utf-8") as file_handle:
                data = json.load(file_handle)
            if data.get("version") == CACHE_VERSION:
                self._set_entries(data.get("entries", []))
                self.last_scan = data.get("scanned_at")
                self.state = "ready"
        except (OSError, ValueError):
            pass

    def _save_cache(self):
        tmp = self.cache_path + ".tmp"
        with self._lock:
            payload = {"version": CACHE_VERSION, "scanned_at": self.last_scan, "entries": self.entries}
        with open(tmp, "w", encoding="utf-8") as file_handle:
            json.dump(payload, file_handle)
        os.replace(tmp, self.cache_path)

    def _set_entries(self, entries):
        by_title = {}
        for entry in entries:
            key = textmatch.norm(textmatch.clean_title(entry.get("title") or ""))
            if key:
                by_title.setdefault(key, []).append(entry)
        with self._lock:
            self.entries = entries
            self._by_title = by_title

    # Scanning #

    def roots(self):
        settings = self._get_settings()
        dest = os.path.realpath(settings["dest_root"])
        roots = [(SOURCE_LIBRARY, os.path.realpath(root)) for root in settings["library_roots"]]
        roots.append((SOURCE_SOULSYNC, dest))
        return roots, dest

    def scan_async(self):
        with self._lock:
            if self._thread and self._thread.is_alive():
                return False
            self.state = "scanning"
            self._thread = threading.Thread(target=self._scan, name="SoulSyncLibraryScan", daemon=True)
            self._thread.start()
            return True

    def _scan(self):
        try:
            started = time.time()
            old = {(entry["source"], entry["path"]): entry for entry in self.entries}
            roots, dest = self.roots()
            entries = []
            self.scan_progress = 0

            for source, root in roots:
                if not os.path.isdir(root):
                    continue
                for dirpath, dirnames, filenames in os.walk(root):
                    # Keep the two trees separate and skip SoulSync's internal folders
                    if source == SOURCE_LIBRARY:
                        dirnames[:] = [d for d in dirnames
                                       if not is_within(os.path.join(dirpath, d), dest)]
                    else:
                        dirnames[:] = [d for d in dirnames if d not in (INCOMING_DIR, QUARANTINE_DIR)]
                    dirnames[:] = [d for d in dirnames if not d.startswith(".")]

                    for filename in filenames:
                        if not audio.is_audio(filename):
                            continue
                        full = os.path.join(dirpath, filename)
                        try:
                            stat = os.stat(full)
                        except OSError:
                            continue
                        rel = os.path.relpath(full, root)
                        previous = old.get((source, rel))
                        if previous and previous.get("mtime") == int(stat.st_mtime) and previous.get("size") == stat.st_size:
                            entries.append(previous)
                        else:
                            entries.append(self._make_entry(source, root, rel, full, stat))
                        self.scan_progress = len(entries)

            self.last_scan = time.time()
            self._set_entries(entries)
            self._save_cache()
            self.state = "ready"
            self.error = None
            log("Library scan finished: %d files in %.1fs", len(entries), time.time() - started)

        except Exception as error:  # pylint: disable=broad-except
            self.state = "error"
            self.error = str(error)
            log_exception("library scan")

    @staticmethod
    def _make_entry(source, root, rel, full, stat):
        tags = _read_tags(full)
        parts = rel.split(os.sep)
        folder_artist = parts[0] if len(parts) >= 2 else None
        folder_album = parts[-2] if len(parts) >= 3 else None
        stem = os.path.splitext(parts[-1])[0]
        parsed = textmatch.parse_remote_path("\\".join(parts))
        title = tags.get("title") or parsed["title"] or stem
        artist = tags.get("artist") or tags.get("albumartist") or parsed["artist"] or folder_artist

        if not tags.get("title") and parsed["artist"] is None and folder_artist:
            # "Artist/Title.flac" with no tags
            artist = folder_artist

        return {
            "source": source,
            "root": root,
            "path": rel,
            "folder_artist": folder_artist,
            "folder_album": folder_album,
            "artist": artist,
            "albumartist": tags.get("albumartist"),
            "album": tags.get("album") or folder_album,
            "title": title,
            "track": tags.get("track") or parsed["track"],
            "duration": tags.get("duration"),
            "sample_rate": tags.get("sample_rate"),
            "bit_depth": tags.get("bit_depth"),
            "bitrate": tags.get("bitrate"),
            "ext": audio.extension(rel),
            "size": stat.st_size,
            "mtime": int(stat.st_mtime),
        }

    def add_file(self, source, root, full_path):
        """Add a single new file (after a SoulSync download) without a rescan."""
        try:
            stat = os.stat(full_path)
        except OSError:
            return None
        rel = os.path.relpath(full_path, root)
        entry = self._make_entry(source, root, rel, full_path, stat)
        with self._lock:
            entries = [e for e in self.entries if not (e["source"] == source and e["path"] == rel)]
            entries.append(entry)
        self._set_entries(entries)
        return entry

    # Matching #

    def match(self, track, tolerance_s=4.0):
        """Find *track* ({title, artists, album, duration_ms}) in the index.

        Returns (entry, confidence) or (None, 0).
        """
        title = textmatch.clean_title(track.get("title", ""))
        key = textmatch.norm(title)
        artists = track.get("artists") or ([track["artist"]] if track.get("artist") else [])
        wanted_duration = (track.get("duration_ms") or 0) / 1000
        wanted_versions = textmatch.version_words(track.get("title", ""))

        with self._lock:
            candidates = list(self._by_title.get(key, []))
            if not candidates and key:
                # Fuzzy fallback across all entries (library is small: a few thousand files)
                candidates = [entry for entry in self.entries
                              if textmatch.similarity(title, textmatch.clean_title(entry.get("title") or "")) >= 0.88]

        best, best_score = None, 0.0
        for entry in candidates:
            entry_title = entry.get("title") or ""
            if textmatch.version_words(entry_title) != wanted_versions:
                continue

            title_sim = textmatch.similarity(title, textmatch.clean_title(entry_title))
            haystack = " ".join(filter(None, [entry.get("artist"), entry.get("albumartist"),
                                              entry.get("folder_artist"), entry.get("path")]))
            artist_ok = textmatch.artist_matches(artists, haystack) if artists else False
            duration_ok = None
            if wanted_duration and entry.get("duration"):
                duration_ok = abs(wanted_duration - entry["duration"]) <= max(tolerance_s, 2.0)

            if not artist_ok and not duration_ok:
                continue
            if duration_ok is False and not artist_ok:
                continue

            score = title_sim + (0.3 if artist_ok else 0) + (0.2 if duration_ok else 0) - \
                (0.25 if duration_ok is False else 0)
            if entry["source"] == SOURCE_LIBRARY:
                score += 0.01  # prefer reporting the main library copy
            if score > best_score:
                best, best_score = entry, score

        if best is None or best_score < 1.05:
            return None, 0.0
        return best, round(min(1.0, best_score / 1.5), 2)

    # Browsing #

    def stats(self):
        with self._lock:
            entries = list(self.entries)

        result = {}
        for source in (SOURCE_LIBRARY, SOURCE_SOULSYNC):
            subset = [entry for entry in entries if entry["source"] == source]
            formats = {}
            for entry in subset:
                formats[entry["ext"]] = formats.get(entry["ext"], 0) + 1
            artists = {(entry.get("folder_artist") or entry.get("artist") or "Unknown") for entry in subset}
            result[source] = {
                "files": len(subset),
                "bytes": sum(entry["size"] for entry in subset),
                "artists": len(artists),
                "formats": formats,
                "hires": sum(1 for entry in subset if (entry.get("bit_depth") or 0) >= 24
                             or (entry.get("sample_rate") or 0) > 48000 or entry["ext"] in audio.DSD_EXTS),
            }
        result["state"] = self.state
        result["last_scan"] = self.last_scan
        result["scan_progress"] = self.scan_progress
        result["error"] = self.error
        return result

    def artists(self, source):
        with self._lock:
            entries = [entry for entry in self.entries if entry["source"] == source]
        grouped = {}
        for entry in entries:
            name = entry.get("folder_artist") or entry.get("artist") or "Unknown"
            item = grouped.setdefault(name, {"name": name, "tracks": 0, "albums": set(), "bytes": 0})
            item["tracks"] += 1
            item["bytes"] += entry["size"]
            if entry.get("folder_album"):
                item["albums"].add(entry["folder_album"])
        result = []
        for item in grouped.values():
            item["albums"] = len(item["albums"])
            result.append(item)
        result.sort(key=lambda item: item["name"].lower())
        return result

    def tracks(self, source, artist=None, query=None, limit=5000):
        with self._lock:
            entries = [entry for entry in self.entries if entry["source"] == source]
        if artist:
            entries = [entry for entry in entries
                       if (entry.get("folder_artist") or entry.get("artist") or "Unknown") == artist]
        if query:
            words = textmatch.tokens(query)
            filtered = []
            for entry in entries:
                hay = set(textmatch.tokens(" ".join(filter(None, [entry.get("artist"), entry.get("album"),
                                                                     entry.get("title"), entry["path"]]))))
                if all(any(h.startswith(word) for h in hay) for word in words):
                    filtered.append(entry)
            entries = filtered
        entries.sort(key=lambda e: ((e.get("folder_artist") or "").lower(), (e.get("folder_album") or "").lower(),
                                    e.get("track") or 0, (e.get("title") or "").lower()))
        return [{key: value for key, value in entry.items() if key != "root"} for entry in entries[:limit]]
