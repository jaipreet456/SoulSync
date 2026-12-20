"""Unified, read-only index of every configured music folder on every drive.

* One index for all folders (e.g. the collection on an SSD and the download
  destination on an HDD).  Every track keeps its real location: folder, drive
  and full path.
* Scanning only uses ``os.scandir()`` and tag *reads*; nothing in a music
  folder is ever opened for writing.
* A folder is only scanned when it is on the drive recorded for it (see
  ``volumes.py``).  Tracks of an unavailable drive keep their records, stay
  visible and still count as "already in library".
* A folder that suddenly looks (almost) empty is not believed: its records are
  kept and the folder is flagged as *suspect* until a rescan is accepted.
"""

import os
import re
import threading
import time

from . import audio
from . import textmatch
from .paths import MARKER_NAME, free_bytes, is_within
from .util import log, log_exception
from .volumes import VolumeProbe

try:  # Bundled with Nicotine+
    from pynicotine.external.tinytag import TinyTag  # pylint: disable=import-error
except Exception:  # pylint: disable=broad-except
    try:
        from tinytag import TinyTag  # pylint: disable=import-error
    except Exception:  # pylint: disable=broad-except
        TinyTag = None

ROLE_LIBRARY = "library"
ROLE_DESTINATION = "destination"
MISSING_PURGE_S = 30 * 86400
FUZZY_TITLE = 0.88           # titles at least this similar are compared when no title matches exactly
SUSPECT_MIN_PREVIOUS = 10


class _AllRoots:
    """Sentinel: a rescan that accepts every folder."""

    def __repr__(self):
        return "ALL_ROOTS"


ALL_ROOTS = _AllRoots()

EXISTING = "existing"
POSSIBLE = "possible"
MISSING = "missing"

_ISRC_RE = re.compile(r"^[A-Z]{2}[A-Z0-9]{3}\d{7}$")
_TRACK_FIELDS = ("title", "artist", "albumartist", "album", "track_no", "disc_no", "year", "duration",
                 "sample_rate", "bit_depth", "bitrate", "isrc", "folder_artist", "folder_album", "managed", "ext")


def normalize_isrc(value):
    if isinstance(value, (list, tuple)):
        value = value[0] if value else None
    value = re.sub(r"[\s\-]", "", str(value or "")).upper()
    return value if _ISRC_RE.match(value) else None


def _number(value):
    try:
        return int(str(value).split("/")[0]) if value not in (None, "") else None
    except ValueError:
        return None


def _read_tags(path):
    if TinyTag is None:
        return {}
    try:
        tag = TinyTag.get(path, tags=True, duration=True, image=False)
    except Exception:  # pylint: disable=broad-except
        return {}

    def text(value):
        if isinstance(value, (list, tuple)):
            value = value[0] if value else None
        if value is None:
            return None
        value = str(value).strip().strip("\x00")
        return value or None

    extra = getattr(tag, "extra", None) or getattr(tag, "other", None) or {}
    isrc = next((value for key, value in extra.items() if str(key).lower() == "isrc"), None)

    return {
        "artist": text(getattr(tag, "artist", None)),
        "albumartist": text(getattr(tag, "albumartist", None)),
        "album": text(getattr(tag, "album", None)),
        "title": text(getattr(tag, "title", None)),
        "track": _number(text(getattr(tag, "track", None))),
        "disc": _number(text(getattr(tag, "disc", None))),
        "year": text(getattr(tag, "year", None)),
        "duration": round(tag.duration, 2) if getattr(tag, "duration", None) else None,
        "sample_rate": getattr(tag, "samplerate", None),
        "bit_depth": getattr(tag, "bitdepth", None),
        "bitrate": round(tag.bitrate) if getattr(tag, "bitrate", None) else None,
        "isrc": normalize_isrc(isrc),
    }


def _name_rank(pair):
    """Most used spelling wins; on a tie prefer one with capitals ("Radiohead" over "radiohead")."""
    name, count = pair
    return count, name != name.lower(), name


def _depth(path):
    return path.rstrip(os.sep).count(os.sep)


class LibraryIndex:

    def __init__(self, db, get_settings, probe=None):
        self.db = db
        self._get_settings = get_settings
        self.probe = probe or VolumeProbe()
        self._lock = threading.RLock()
        self.entries = []            # present tracks (dicts), all drives
        self._by_key = {}            # normalised base title -> [entry]
        self._by_isrc = {}           # ISRC -> [entry]
        self._titles = textmatch.TitleIndex([])   # fuzzy title lookup, same order as entries
        self._roots = {}             # root id -> row
        self.state = "idle"          # idle | scanning | ready | error
        self.last_scan = None
        self.scan_progress = 0
        self.error = None
        self._thread = None
        self._again = None
        self._reload()
        if self.entries or self._roots:
            self.state = "ready"
            self.last_scan = max((row.get("last_scan") or 0 for row in self._roots.values()), default=None) or None

    # Configuration #

    def configured_roots(self):
        """[(real path, role)] from the settings; the destination is a root of its own."""
        settings = self._get_settings()
        result, seen = [], set()
        for path in settings.get("library_roots") or []:
            real = os.path.realpath(path)
            if real not in seen:
                seen.add(real)
                result.append((real, ROLE_LIBRARY))
        dest = settings.get("dest_root")
        if dest:
            real = os.path.realpath(dest)
            if real not in seen:
                result.append((real, ROLE_DESTINATION))
        return result

    def _owner(self, path, roots):
        """Id of the deepest root containing *path* (a nested root owns its files)."""
        best = None
        for row in roots:
            if is_within(path, row["path"]) and (best is None or _depth(row["path"]) > _depth(best["path"])):
                best = row
        return best

    def _sync_roots(self):
        settings = self._get_settings()
        configured = self.configured_roots()
        rows = {row["path"]: row for row in self.db.query("SELECT * FROM library_roots")}
        now = time.time()

        for path, role in configured:
            row = rows.get(path)
            dest_volume = (settings.get("dest_volume") or None) if role == ROLE_DESTINATION else None
            if row is None:
                self.db.insert("library_roots", {"path": path, "role": role, "volume_id": dest_volume,
                                                 "state": "new", "added": now})
            else:
                changes = {}
                if row["role"] != role:
                    changes["role"] = role
                if dest_volume and row["volume_id"] != dest_volume:
                    changes["volume_id"] = dest_volume
                if changes:
                    self._update_root(row["id"], changes)

        wanted = {path for path, _role in configured}
        roots = [row for row in self.db.query("SELECT * FROM library_roots") if row["path"] in wanted]
        removed = [row for row in self.db.query("SELECT * FROM library_roots") if row["path"] not in wanted]
        by_id = {row["id"]: row for row in roots}

        # Every record belongs to the deepest configured root containing it.  Records
        # of a folder removed from the configuration move to the folder around it, or
        # are forgotten if no configured folder contains them (files are never touched).
        tracks = self.db.query("SELECT id, root_id, path FROM library_tracks")
        reassign, forget = [], []
        for track in tracks:
            owner = self._owner(track["path"], roots)
            if owner is None:
                forget.append((track["id"],))
            elif owner["id"] != track["root_id"]:
                reassign.append((owner["id"], os.path.relpath(track["path"], owner["path"]), track["id"]))
        if reassign or forget or removed:
            with self.db.transaction() as conn:
                conn.executemany("UPDATE library_tracks SET root_id = ?, relpath = ? WHERE id = ?", reassign)
                conn.executemany("DELETE FROM library_tracks WHERE id = ?", forget)
                conn.executemany("DELETE FROM library_roots WHERE id = ?", [(row["id"],) for row in removed])
        return by_id

    def _update_root(self, root_id, values):
        self.db.update("library_roots", root_id, values)

    def _check_root(self, row, accept=False):
        """(online, identity, message) and records the drive identity on first sight."""
        allow_missing = row["role"] == ROLE_DESTINATION
        online, identity, message = self.probe.check(row["path"], row.get("volume_id"), allow_missing)
        if not row.get("volume_id") and identity and os.path.isdir(row["path"]):
            # First time this folder is seen: remember which drive it is on
            online, message = True, None
            self._update_root(row["id"], {"volume_id": identity["id"]})
            row["volume_id"] = identity["id"]
        elif accept and not online and identity and os.path.isdir(row["path"]) and row["role"] == ROLE_LIBRARY:
            log("Library folder %s accepted on a different drive (%s)", row["path"], identity["id"],
                to_nicotine=True)
            self._update_root(row["id"], {"volume_id": identity["id"]})
            row["volume_id"] = identity["id"]
            online, message = True, None
        if identity and online:
            self._update_root(row["id"], {"volume": {key: identity.get(key) for key in
                                                     ("kind", "mount_point", "device", "fstype", "uuid")}})
        return online, identity, message

    # Scanning #

    def scan_async(self, only=None, accept=False):
        """Scan in the background. ``accept`` applies to the ``only`` folder (every folder if none given)."""
        only = os.path.realpath(only) if only else None
        accepted = frozenset() if not accept else frozenset([only]) if only else ALL_ROOTS
        with self._lock:
            if self._thread and self._thread.is_alive():
                if self._again is None:
                    self._again = (only, accepted)
                else:
                    # Merge with the queued request; an acceptance never widens to other folders
                    queued_only, queued_accepted = self._again
                    if accepted is ALL_ROOTS or queued_accepted is ALL_ROOTS:
                        merged = ALL_ROOTS
                    else:
                        merged = accepted | queued_accepted
                    self._again = (only if only == queued_only else None, merged)
                return False
            self.state = "scanning"
            self._thread = threading.Thread(target=self._scan_loop, args=(only, accepted),
                                            name="SoulSyncLibraryScan", daemon=True)
            self._thread.start()
            return True

    def _scan_loop(self, only, accept):
        while True:
            self._scan(only, accept)
            with self._lock:
                if self._again is None:
                    return
                only, accept = self._again
                self._again = None

    def _scan(self, only=None, accept=frozenset()):
        """One scan. ``accept``: True / ALL_ROOTS for every folder, or a set of folder paths."""
        if accept is True:
            accept = ALL_ROOTS
        elif not accept:
            accept = frozenset()
        try:
            started = time.time()
            self.state = "scanning"
            self.scan_progress = 0
            roots = self._sync_roots()
            configured = {row["path"] for row in roots.values()}
            rows = {row["path"]: row for row in
                    self.db.query("SELECT id, root_id, path, size, mtime_ns, status FROM library_tracks")}
            visited = set()
            scan_id = started

            for root in sorted(roots.values(), key=lambda row: _depth(row["path"]), reverse=True):
                if only and root["path"] != os.path.realpath(only):
                    continue
                accepted = accept is ALL_ROOTS or root["path"] in accept
                online, _identity, message = self._check_root(root, accepted)
                if not online:
                    if root["state"] != "offline":
                        log("Library folder %s unavailable: %s", root["path"], message, to_nicotine=True)
                    self._update_root(root["id"], {"state": "offline", "message": message})
                    continue
                try:
                    self._scan_root(root, configured - {root["path"]}, visited, rows, scan_id, accepted)
                except OSError as error:
                    self._update_root(root["id"], {"state": "error", "message": str(error)})
                    log("Could not scan %s: %s", root["path"], error, to_nicotine=True)

            self._detect_moves(scan_id)
            self.db.execute("DELETE FROM library_tracks WHERE status = 'missing' AND missing_since < ?",
                            (time.time() - MISSING_PURGE_S,))
            self.last_scan = time.time()
            self._reload()
            self.state = "ready"
            self.error = None
            log("Library scan finished: %d tracks on %d drive(s) in %.1fs", len(self.entries),
                len({entry["volume_id"] for entry in self.entries}), time.time() - started)

        except Exception as error:  # pylint: disable=broad-except
            self.state = "error"
            self.error = str(error)
            log_exception("library scan")

    def _scan_root(self, root, other_roots, visited, rows, scan_id, accept):
        root_path = root["path"]
        root_dev = os.stat(root_path).st_dev
        previous = self.db.query_one("SELECT COUNT(*) AS n FROM library_tracks WHERE root_id = ? AND "
                                     "status = 'present'", (root["id"],))["n"]
        touch, upserts, skipped = [], [], []
        seen = total_bytes = 0
        stack = [(root_path, None)]

        while stack:
            directory, base = stack.pop()
            try:
                info = os.stat(directory, follow_symlinks=False)
                if info.st_dev != root_dev:
                    continue           # another drive mounted inside: configure it as its own folder
                if (info.st_dev, info.st_ino) in visited:
                    continue           # same directory reached twice (bind mount): index it once
                visited.add((info.st_dev, info.st_ino))
                with os.scandir(directory) as iterator:
                    entries = list(iterator)
            except OSError as error:
                skipped.append(directory)
                log("Skipping unreadable folder %s: %s", directory, error)
                continue

            if any(entry.name == MARKER_NAME for entry in entries):
                base = directory       # a SoulSync download folder: Artist/Album below it

            for entry in entries:
                if entry.name.startswith("."):
                    continue           # hidden folders, SoulSync's .incoming / .quarantine
                try:
                    if entry.is_dir(follow_symlinks=False):
                        if os.path.realpath(entry.path) not in other_roots:
                            stack.append((entry.path, base))
                        continue
                    if not entry.is_file(follow_symlinks=False) or not audio.is_audio(entry.name):
                        continue
                    stat = entry.stat(follow_symlinks=False)
                except OSError:
                    continue

                seen += 1
                total_bytes += stat.st_size
                self.scan_progress += 1
                row = rows.get(entry.path)
                if row and row["size"] == stat.st_size and row["mtime_ns"] == stat.st_mtime_ns \
                        and row["root_id"] == root["id"] and row["status"] == "present":
                    touch.append((scan_id, scan_id, row["id"]))
                else:
                    upserts.append((row, self._make_record(root, entry.path, stat, base)))

        suspect = not accept and previous > 0 and (seen == 0 or (previous >= SUSPECT_MIN_PREVIOUS
                                                                 and seen < previous * 0.5))
        with self.db.transaction() as conn:
            conn.executemany("UPDATE library_tracks SET last_seen = ?, scan_id = ? WHERE id = ?", touch)
            for row, record in upserts:
                record.update(last_seen=scan_id, scan_id=scan_id, status="present", missing_since=None)
                if row is None:
                    record["first_seen"] = scan_id
                    keys = list(record)
                    conn.execute(f"INSERT INTO library_tracks ({', '.join(keys)}) VALUES "
                                 f"({', '.join('?' for _ in keys)})", [record[key] for key in keys])
                else:
                    keys = list(record)
                    conn.execute(f"UPDATE library_tracks SET {', '.join(f'{key} = ?' for key in keys)} WHERE id = ?",
                                 [record[key] for key in keys] + [row["id"]])

            if not suspect:
                gone = conn.execute("SELECT id, path FROM library_tracks WHERE root_id = ? AND status = 'present' "
                                    "AND (scan_id IS NULL OR scan_id != ?)", (root["id"], scan_id)).fetchall()
                gone = [(scan_id, track[0]) for track in gone
                        if not any(is_within(track[1], folder) for folder in skipped)]
                conn.executemany("UPDATE library_tracks SET status = 'missing', missing_since = ? WHERE id = ?", gone)
                if gone:
                    log("%d track(s) no longer found in %s", len(gone), root["path"])

        if suspect:
            message = (f"Found {seen} of {previous} tracks; nothing was marked as removed. "
                       "Rescan and accept if the files were really removed.")
            log("Library folder %s looks incomplete: %s", root_path, message, to_nicotine=True)
            self._update_root(root["id"], {"state": "suspect", "message": message, "last_scan": scan_id})
        else:
            self._update_root(root["id"], {"state": "online", "message": None, "files": seen, "bytes": total_bytes,
                                           "last_scan": scan_id, "last_ok_scan": scan_id})

    @staticmethod
    def _make_record(root, path, stat, base):
        tags = _read_tags(path)
        rel = os.path.relpath(path, root["path"])
        parts = os.path.relpath(path, base or root["path"]).split(os.sep)
        folder_artist = parts[0] if len(parts) >= 2 else None
        folder_album = parts[-2] if len(parts) >= 3 else None
        stem = os.path.splitext(parts[-1])[0]
        parsed = textmatch.parse_remote_path("\\".join(parts))
        title = tags.get("title") or parsed["title"] or stem
        artist = tags.get("artist") or tags.get("albumartist") or parsed["artist"] or folder_artist
        if not tags.get("title") and parsed["artist"] is None and folder_artist:
            artist = folder_artist     # "Artist/Title.flac" with no tags

        return {
            "root_id": root["id"], "path": path, "relpath": rel, "size": stat.st_size,
            "mtime_ns": stat.st_mtime_ns, "ext": audio.extension(path),
            "title": title, "artist": artist, "albumartist": tags.get("albumartist"),
            "album": tags.get("album") or folder_album, "track_no": tags.get("track") or parsed["track"],
            "disc_no": tags.get("disc"), "year": tags.get("year"), "duration": tags.get("duration"),
            "sample_rate": tags.get("sample_rate"), "bit_depth": tags.get("bit_depth"),
            "bitrate": tags.get("bitrate"), "isrc": tags.get("isrc"),
            "folder_artist": folder_artist, "folder_album": folder_album, "managed": 1 if base else 0,
        }

    def _detect_moves(self, scan_id):
        """A new file identical to one that just went missing is the same track, moved."""
        new = self.db.query("SELECT * FROM library_tracks WHERE first_seen = ? AND status = 'present'", (scan_id,))
        if not new:
            return
        missing = self.db.query("SELECT * FROM library_tracks WHERE status = 'missing'")
        by_size = {}
        for row in missing:
            by_size.setdefault(row["size"], []).append(row)
        for row in new:
            for old in by_size.get(row["size"], []):
                same = (row["isrc"] and row["isrc"] == old["isrc"]) or (
                    textmatch.title_key(row["title"]) == textmatch.title_key(old["title"])
                    and textmatch.norm(row["artist"]) == textmatch.norm(old["artist"]))
                close = abs((row["duration"] or 0) - (old["duration"] or 0)) <= 1.0
                if not (same and close):
                    continue
                values = {key: row[key] for key in row if key not in ("id", "first_seen")}
                with self.db.transaction() as conn:
                    conn.execute("DELETE FROM library_tracks WHERE id = ?", (row["id"],))
                    conn.execute(f"UPDATE library_tracks SET {', '.join(f'{key} = ?' for key in values)} "
                                 "WHERE id = ?", [values[key] for key in values] + [old["id"]])
                by_size[row["size"]].remove(old)
                log("Track moved: %s -> %s", old["path"], row["path"])
                break

    def add_file(self, full_path):
        """Index one new file (after a SoulSync download) without a rescan."""
        try:
            stat = os.stat(full_path)
        except OSError:
            return None
        roots = self.db.query("SELECT * FROM library_roots")
        root = self._owner(os.path.realpath(full_path), roots)
        if root is None:
            return None
        path = os.path.realpath(full_path)
        base, probe = None, os.path.dirname(path)
        while is_within(probe, root["path"]):
            if os.path.exists(os.path.join(probe, MARKER_NAME)):
                base = probe
                break
            if probe == root["path"]:
                break
            probe = os.path.dirname(probe)
        record = self._make_record(root, path, stat, base)
        now = time.time()
        record.update(last_seen=now, scan_id=None, status="present", missing_since=None)
        existing = self.db.query_one("SELECT id FROM library_tracks WHERE path = ?", (path,))
        if existing:
            self.db.update("library_tracks", existing["id"], record)
        else:
            record["first_seen"] = now
            self.db.insert("library_tracks", record)
        self._reload()
        return next((entry for entry in self.entries if entry["path"] == path), None)

    # Drives #

    def check_volumes(self):
        """Cheap periodic check (main thread): notice drives going away or coming back."""
        if self.state == "scanning":
            return []
        changes = []
        for row in self.db.query("SELECT * FROM library_roots"):
            if row["state"] == "new":
                continue
            online, _identity, message = self.probe.check(row["path"], row.get("volume_id"),
                                                          row["role"] == ROLE_DESTINATION)
            was_online = row["state"] in ("online", "suspect")
            if online and not was_online:
                changes.append((row["path"], True))
            elif not online and row["state"] != "offline":
                self._update_root(row["id"], {"state": "offline", "message": message})
                log("Library folder %s unavailable: %s", row["path"], message, to_nicotine=True)
                changes.append((row["path"], False))
        if changes:
            self._reload()
            if any(online for _path, online in changes):
                log("A library drive is available again; rescanning", to_nicotine=True)
                self.scan_async()
        return changes

    def destination_status(self):
        """Is the download destination on the drive it was configured on?"""
        settings = self._get_settings()
        dest = settings.get("dest_root")
        volume_id = settings.get("dest_volume") or None
        if not dest:
            return {"online": False, "message": "No destination folder configured", "label": None}
        if not volume_id:
            return {"online": False, "label": None,
                    "message": "The destination's drive is not registered yet (set the destination again)"}
        online, identity, message = self.probe.check(dest, volume_id, allow_missing=True)
        kind = (identity or {}).get("kind") if online else None
        label = self.label_for(volume_id, kind or self._known_kind(volume_id), (identity or {}).get("device"))
        return {"online": online, "message": message, "label": label, "volume_id": volume_id}

    def _known_kind(self, volume_id):
        for row in self._roots.values():
            if row.get("volume_id") == volume_id:
                return (row.get("volume") or {}).get("kind")
        return None

    def label_for(self, volume_id, kind=None, device=None):
        labels = self._get_settings().get("volume_labels") or {}
        if volume_id and labels.get(volume_id):
            return labels[volume_id]
        base = {"ssd": "SSD", "hdd": "HDD"}.get(kind or "", "Drive")
        # Two drives of the same kind get the device name added
        same = {row.get("volume_id") for row in self._roots.values()
                if (row.get("volume") or {}).get("kind") == kind and row.get("volume_id")}
        if len(same) > 1 and device:
            return f"{base} ({os.path.basename(device)})"
        return base

    # In-memory view #

    def _reload(self):
        roots = {row["id"]: row for row in self.db.query("SELECT * FROM library_roots")}
        with self._lock:
            self._roots = roots
        tracks = self.db.query("SELECT * FROM library_tracks WHERE status = 'present'")
        labels = {}
        for row in roots.values():
            volume = row.get("volume") or {}
            labels[row["id"]] = self.label_for(row.get("volume_id"), volume.get("kind"), volume.get("device"))

        entries, by_key, by_isrc = [], {}, {}
        for track in tracks:
            root = roots.get(track["root_id"])
            if root is None:
                continue
            base, strong, soft = textmatch.parse_title(track["title"] or "")
            artist_name = track["folder_artist"] or track["albumartist"] or track["artist"] or "Unknown"
            album_name = track["album"] or track["folder_album"] or "Unknown album"
            entry = dict(track)
            entry.update({
                "key": textmatch.norm(base), "base": base, "strong": strong, "soft": soft,
                "group_artist": artist_name, "artist_key": textmatch.norm(artist_name) or "unknown",
                "group_album": album_name, "album_key": textmatch.norm(album_name) or "unknown",
                "location": labels.get(root["id"], "Drive"), "volume_id": root.get("volume_id"),
                "online": root["state"] in ("online", "suspect", "new"), "root": root["path"],
                "role": root["role"],
            })
            entries.append(entry)
            if entry["key"]:
                by_key.setdefault(entry["key"], []).append(entry)
            if entry["isrc"]:
                by_isrc.setdefault(entry["isrc"], []).append(entry)
        titles = textmatch.TitleIndex(entry["key"] for entry in entries)
        with self._lock:
            # Replaced as a whole: a match() running meanwhile keeps using the previous, consistent view
            self.entries, self._by_key, self._by_isrc, self._titles = entries, by_key, by_isrc, titles

    @staticmethod
    def public(entry):
        return {
            "id": entry["id"], "title": entry["title"], "artist": entry["artist"],
            "albumartist": entry["albumartist"], "album": entry["album"], "track": entry["track_no"],
            "disc": entry["disc_no"], "year": entry["year"], "duration": entry["duration"], "ext": entry["ext"],
            "sample_rate": entry["sample_rate"], "bit_depth": entry["bit_depth"], "bitrate": entry["bitrate"],
            "size": entry["size"], "isrc": entry["isrc"], "path": entry["path"], "relpath": entry["relpath"],
            "folder": entry["root"], "location": entry["location"], "online": entry["online"],
            "managed": bool(entry["managed"]), "artist_group": entry["group_artist"],
            "album_group": entry["group_album"],
        }

    # Matching #

    def match(self, track, tolerance_s=4.0, fast=False):
        """Is *track* ({title, artists, album, duration_ms, isrc, track_number}) already on any drive?

        Returns {"status": existing | possible | missing, "entry", "confidence", "reasons"}.
        Every drive counts, including drives that are currently unavailable;
        where downloads go makes no difference.  Version markers always win: a
        live / demo / remix / re-recorded / Taylor's Version track is never
        "existing" for a different version, whatever ISRC or duration say.  A
        different remaster or edition, a different ISRC or a duration outside
        the tolerance makes it a *possible* match for the user to decide.
        """
        title = track.get("title") or ""
        base, strong, soft = textmatch.parse_title(title)
        key = textmatch.norm(base)
        artists = [artist for artist in (track.get("artists") or ([track["artist"]] if track.get("artist") else []))
                   if artist]
        isrc = normalize_isrc(track.get("isrc"))
        wanted_duration = (track.get("duration_ms") or 0) / 1000
        tolerance = max(float(tolerance_s or 4.0), 2.0)
        wanted_album = textmatch.norm(textmatch.clean_album(track.get("album") or ""))
        wanted_number = _number(track.get("track_number"))

        with self._lock:     # only to take a consistent view; matching itself runs without the lock
            entries, by_key, by_isrc, titles = self.entries, self._by_key, self._by_isrc, self._titles
        candidates = list(by_key.get(key, []))
        if isrc:
            ids = {entry["id"] for entry in candidates}
            candidates.extend(entry for entry in by_isrc.get(isrc, []) if entry["id"] not in ids)
        if not candidates and key and not fast:
            candidates = self._fuzzy_candidates((entries, titles), base, key)

        best = {EXISTING: (None, 0.0, []), POSSIBLE: (None, 0.0, [])}
        for entry in candidates:
            title_sim = 1.0 if entry["key"] == key else textmatch.similarity(base, entry["base"])
            same_isrc = bool(isrc and entry["isrc"] and isrc == entry["isrc"])
            isrc_differs = bool(isrc and entry["isrc"] and isrc != entry["isrc"])
            haystack = " ".join(filter(None, [entry["artist"], entry["albumartist"], entry["folder_artist"],
                                              entry["relpath"]]))
            artist_ok = textmatch.artist_matches(artists, haystack) if artists else None
            duration_ok, diff = None, None
            if wanted_duration and entry["duration"]:
                diff = abs(wanted_duration - entry["duration"])
                duration_ok = diff <= tolerance

            verdict, reasons = EXISTING, []
            if entry["strong"] != strong:
                if not same_isrc:
                    continue           # a different recording (live, demo, remix, …)
                verdict = POSSIBLE
                reasons.append(f"version differs ({textmatch.describe_markers(entry['strong'])} vs "
                               f"{textmatch.describe_markers(strong)}) although the ISRC is the same")
            if entry["soft"] != soft:
                verdict = POSSIBLE
                reasons.append(f"remaster/edition differs ({textmatch.describe_markers(entry['soft'])} vs "
                               f"{textmatch.describe_markers(soft)})")
            if same_isrc:
                if title_sim < 0.6:
                    verdict = POSSIBLE
                    reasons.append("same ISRC but the title differs")
            else:
                if title_sim < 0.85:
                    continue
                if artist_ok is False:
                    # Same title by someone else: only worth asking about when it is clearly the same length
                    if not (title_sim == 1.0 and diff is not None and diff <= 1.5
                            and (len(key.split()) >= 2 or len(key) >= 8)):
                        continue
                    verdict = POSSIBLE
                    reasons.append("artist differs")
                elif artist_ok is None:
                    # No artist known (e.g. a search result without folders)
                    if not (title_sim == 1.0 and duration_ok):
                        verdict = POSSIBLE
                        reasons.append("artist unknown")
                if isrc_differs:
                    verdict = POSSIBLE
                    reasons.append("different ISRC")
            if duration_ok is False:
                verdict = POSSIBLE
                reasons.append(f"length differs by {diff:.0f}s")

            score = title_sim + (0.3 if artist_ok else 0) + (0.2 if duration_ok else 0) + (0.5 if same_isrc else 0)
            album = textmatch.norm(textmatch.clean_album(entry["album"] or ""))
            if wanted_album and album and wanted_album == album:
                score += 0.1
            if wanted_number and entry["track_no"] == wanted_number:
                score += 0.05
            if score > best[verdict][1]:
                best[verdict] = (entry, score, reasons)

        for verdict in (EXISTING, POSSIBLE):
            entry, score, reasons = best[verdict]
            if entry is not None:
                return {"status": verdict, "entry": entry, "confidence": round(min(1.0, score / 1.5), 2),
                        "reasons": reasons}
        return {"status": MISSING, "entry": None, "confidence": 0.0, "reasons": []}

    @staticmethod
    def _fuzzy_candidates(view, base, key):
        """Library tracks whose title is at least FUZZY_TITLE similar to *base*, in index order.

        Exactly the tracks a comparison with every title would find (see
        ``textmatch.TitleIndex``), but only the few that can qualify are compared.
        """
        entries, titles = view
        return [entries[position] for position in titles.candidates(key, FUZZY_TITLE)
                if textmatch.similarity(base, entries[position]["base"]) >= FUZZY_TITLE]

    # Browsing #

    def _roots_public(self):
        with self._lock:
            roots = list(self._roots.values())
        result = []
        for row in sorted(roots, key=lambda item: item["path"]):
            volume = row.get("volume") or {}
            result.append({
                "path": row["path"], "role": row["role"], "state": row["state"], "message": row["message"],
                "files": row["files"], "bytes": row["bytes"], "last_scan": row["last_scan"],
                "volume_id": row["volume_id"], "kind": volume.get("kind"),
                "location": self.label_for(row["volume_id"], volume.get("kind"), volume.get("device")),
            })
        return result

    def drives(self):
        drives = {}
        for root in self._roots_public():
            drive = drives.setdefault(root["volume_id"] or root["path"], {
                "id": root["volume_id"], "label": root["location"], "kind": root["kind"], "online": True,
                "state": "online", "files": 0, "bytes": 0, "free": None, "roots": []})
            drive["roots"].append(root)
            if root["state"] in ("offline", "error", "new"):
                drive["online"] = drive["online"] and root["state"] == "new"
                drive["state"] = root["state"] if root["state"] != "new" else drive["state"]
            elif root["state"] == "suspect" and drive["state"] == "online":
                drive["state"] = "suspect"
            if drive["free"] is None and root["state"] in ("online", "suspect"):
                try:
                    drive["free"] = free_bytes(root["path"])
                except OSError:
                    pass
        with self._lock:
            entries = list(self.entries)
        for entry in entries:
            drive = drives.get(entry["volume_id"] or entry["root"])
            if drive is not None:
                drive["files"] += 1
                drive["bytes"] += entry["size"]
        return sorted(drives.values(), key=lambda drive: drive["label"])

    def stats(self):
        with self._lock:
            entries = list(self.entries)
        formats = {}
        for entry in entries:
            formats[entry["ext"]] = formats.get(entry["ext"], 0) + 1
        missing = self.db.query_one("SELECT COUNT(*) AS n FROM library_tracks WHERE status = 'missing'")["n"]
        return {
            "files": len(entries),
            "bytes": sum(entry["size"] for entry in entries),
            "artists": len({entry["artist_key"] for entry in entries}),
            "albums": len({(entry["artist_key"], entry["album_key"]) for entry in entries}),
            "formats": formats,
            "hires": sum(1 for entry in entries if (entry["bit_depth"] or 0) >= 24
                         or (entry["sample_rate"] or 0) > 48000 or entry["ext"] in audio.DSD_EXTS),
            "soulsync_files": sum(1 for entry in entries if entry["managed"]),
            "missing": missing,
            "drives": self.drives(),
            "state": self.state,
            "last_scan": self.last_scan,
            "scan_progress": self.scan_progress,
            "error": self.error,
        }

    def _filtered(self, artist=None, album=None, location=None):
        with self._lock:
            entries = list(self.entries)
        if location:
            entries = [entry for entry in entries if entry["location"] == location]
        if artist:
            entries = [entry for entry in entries if entry["artist_key"] == artist]
        if album:
            entries = [entry for entry in entries if entry["album_key"] == album]
        return entries

    @staticmethod
    def _group(entries, key_func, name_func):
        groups = {}
        for entry in entries:
            item = groups.setdefault(key_func(entry), {"key": key_func(entry), "names": {}, "tracks": 0,
                                                       "bytes": 0, "albums": set(), "locations": set()})
            for name in name_func(entry):
                item["names"][name] = item["names"].get(name, 0) + 1
            item["tracks"] += 1
            item["bytes"] += entry["size"]
            item["albums"].add(entry["album_key"])
            item["locations"].add(entry["location"])
        return groups

    def artists(self, location=None):
        def names(entry):
            # The folder name, plus tag spellings of the same name ("radiohead" folder, "Radiohead" tag)
            result = [entry["group_artist"]]
            result += [tag for tag in (entry["albumartist"], entry["artist"])
                       if tag and textmatch.norm(tag) == entry["artist_key"]]
            return result

        groups = self._group(self._filtered(location=location), lambda e: e["artist_key"], names)
        result = []
        for item in groups.values():
            name = max(item["names"].items(), key=_name_rank)[0]
            result.append({"key": item["key"], "name": name, "tracks": item["tracks"], "albums": len(item["albums"]),
                           "bytes": item["bytes"], "locations": sorted(item["locations"])})
        result.sort(key=lambda item: item["name"].lower())
        return result

    def albums(self, artist=None, location=None):
        entries = self._filtered(artist=artist, location=location)
        groups = {}
        for entry in entries:
            key = (entry["artist_key"], entry["album_key"])
            item = groups.setdefault(key, {"key": entry["album_key"], "artist_key": entry["artist_key"],
                                           "names": {}, "artists": {}, "tracks": 0, "bytes": 0, "years": set(),
                                           "locations": set()})
            item["names"][entry["group_album"]] = item["names"].get(entry["group_album"], 0) + 1
            for name in [entry["group_artist"]] + [tag for tag in (entry["albumartist"], entry["artist"])
                                                   if tag and textmatch.norm(tag) == entry["artist_key"]]:
                item["artists"][name] = item["artists"].get(name, 0) + 1
            item["tracks"] += 1
            item["bytes"] += entry["size"]
            if entry["year"]:
                item["years"].add(str(entry["year"])[:4])
            item["locations"].add(entry["location"])
        result = []
        for item in groups.values():
            result.append({
                "key": item["key"], "artist_key": item["artist_key"],
                "name": max(item["names"].items(), key=_name_rank)[0],
                "artist": max(item["artists"].items(), key=_name_rank)[0],
                "tracks": item["tracks"], "bytes": item["bytes"], "year": min(item["years"]) if item["years"] else None,
                "locations": sorted(item["locations"]),
            })
        result.sort(key=lambda item: (item["artist"].lower(), item["name"].lower()))
        return result

    def tracks(self, artist=None, album=None, query=None, location=None, limit=5000):
        entries = self._filtered(artist=artist, album=album, location=location)
        if query:
            words = textmatch.tokens(query)
            filtered = []
            for entry in entries:
                hay = set(textmatch.tokens(" ".join(filter(None, [entry["artist"], entry["albumartist"],
                                                                  entry["album"], entry["title"],
                                                                  entry["relpath"]]))))
                if all(any(token.startswith(word) for token in hay) for word in words):
                    filtered.append(entry)
            entries = filtered
        entries.sort(key=lambda e: (e["group_artist"].lower(), e["group_album"].lower(), e["disc_no"] or 0,
                                    e["track_no"] or 0, (e["title"] or "").lower()))
        return [self.public(entry) for entry in entries[:limit]]

    def track(self, track_id):
        with self._lock:
            entry = next((item for item in self.entries if item["id"] == track_id), None)
        if entry is None:
            return None
        result = self.public(entry)
        result["drive"] = next((drive for drive in self.drives() if drive["id"] == entry["volume_id"]), None)
        return result
