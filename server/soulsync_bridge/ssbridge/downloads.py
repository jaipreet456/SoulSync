"""Download records: queueing through Nicotine+, progress tracking, the disk
space guard, verification and organisation into the SoulSync destination.

Flow of one download
--------------------
1. ``create()`` stores a record and (space permitting) enqueues the file in
   Nicotine+ with a per-download folder ``<dest>/.incoming/<id>/``.  Nicotine+'s
   global download folder is never changed.
2. ``tick()`` (main thread, 1 Hz) mirrors the Nicotine+ transfer status and
   applies timeouts and the free-space guard.
3. When Nicotine+ finishes the file, a worker thread verifies it (ffprobe +
   spectral analysis) and moves it to ``<dest>/<Artist>/<Album>/<Title>.ext``
   (never overwriting), or to ``<dest>/.quarantine/<id>/`` when rejected.

Destination drive: nothing is handed to Nicotine+, and nothing is moved, unless
the destination is on the drive it was configured on (``volumes.py``).  If that
drive disappears, transfers in Nicotine+ are paused and resume when it is back.
"""

import os
import queue
import string
import threading
import time

from . import audio
from . import verify
from .library import _read_tags
from .paths import INCOMING_DIR, QUARANTINE_DIR, SafeRoot, free_bytes, sanitize_component, \
    validate_destination_root
from .textmatch import clean_album, clean_title
from .util import guard, log, log_exception

# Our statuses
WAITING_SPACE = "waiting_space"
WAITING_DRIVE = "waiting_drive"
QUEUED = "queued"
DOWNLOADING = "downloading"
PAUSED = "paused"
RETRYING = "retrying"
PROCESSING = "processing"
COMPLETED = "completed"
REJECTED = "rejected"
FAILED = "failed"
CANCELLED = "cancelled"

ACTIVE = {WAITING_SPACE, WAITING_DRIVE, QUEUED, DOWNLOADING, PAUSED, RETRYING, PROCESSING}
IN_NICOTINE = {QUEUED, DOWNLOADING, PAUSED, RETRYING}
TERMINAL = {COMPLETED, REJECTED, FAILED, CANCELLED}
GB = 1024 ** 3


class DownloadManager:

    def __init__(self, db, adapter, get_settings, library, call_main):
        self.db = db
        self.adapter = adapter
        self._get_settings = get_settings
        self.library = library
        self._call_main = call_main
        self._lock = threading.RLock()
        self.active = {}  # id -> record (in-memory mirror of active rows)
        self._last_persist = {}
        self._guard_paused = set()
        self._drive_paused = set()
        self._deferred = set()       # finished downloads waiting for the destination drive
        self.drive = {"online": True, "message": None, "label": None}
        self.space = {"free": None, "reserved": 0, "min_free": None, "low": False}
        self._work = queue.Queue()
        self._worker = threading.Thread(target=self._worker_loop, name="SoulSyncPostProcess", daemon=True)
        self._stopping = False

        for record in self.db.downloads(statuses=sorted(ACTIVE), limit=100000):
            self.active[record["id"]] = record

    def start(self):
        self._worker.start()
        # Re-run post-processing interrupted by a restart
        for record in list(self.active.values()):
            if record["status"] == PROCESSING:
                self._work.put((record["id"], None))

    def stop(self):
        self._stopping = True
        self._work.put(None)

    # Helpers #

    def dest_root(self):
        return SafeRoot(self._get_settings()["dest_root"])

    def dest_status(self):
        """{"online", "message", "label"} for the destination drive."""
        if self.library is None or not hasattr(self.library, "destination_status"):
            return {"online": True, "message": None, "label": None}
        return self.library.destination_status()

    def _drive_message(self, status):
        label = status.get("label") or "destination"
        return f"Waiting for the {label} drive: {status.get('message') or 'unavailable'}"

    def _min_free(self):
        return float(self._get_settings()["min_free_gb"]) * GB

    def _reserved(self):
        with self._lock:
            return sum(max(0, (record["size"] or 0) - (record["bytes_done"] or 0))
                       for record in self.active.values() if record["status"] in IN_NICOTINE)

    def _free(self):
        settings = self._get_settings()
        free = free_bytes(settings["dest_root"])
        incomplete = self.adapter.incomplete_folder() if hasattr(self.adapter, "incomplete_folder") else None
        if incomplete:
            try:
                free = min(free, free_bytes(incomplete))
            except OSError:
                pass
        return free

    def space_ok(self, extra):
        return self._free() - self._reserved() - extra >= self._min_free()

    def plan_space(self, total_bytes, in_flight_bytes=0, promised_bytes=0):
        """Would downloading *total_bytes* more keep the reserve? (whole-playlist check, read-only)

        The whole amount must fit on the destination drive.  Nicotine+'s
        incomplete folder only holds the files that are downloading at the same
        time (*in_flight_bytes*), so when it is on another filesystem it is
        checked for that amount only.  Space still owed to downloads that are
        already running is counted on both.  *promised_bytes*: songs of other
        confirmed playlists that have not started yet.
        """
        settings = self._get_settings()
        min_free = self._min_free()
        running = self._reserved()
        reserved = running + int(promised_bytes)
        drive = self.dest_status()
        result = {"min_free": min_free, "reserved": reserved, "total": int(total_bytes),
                  "drive": drive.get("label"), "drive_online": bool(drive.get("online")),
                  "free": None, "after": None, "ok": False, "incomplete": None, "problems": []}
        if not drive.get("online"):
            result["problems"].append(self._drive_message(drive))
            return result
        try:
            free = free_bytes(settings["dest_root"])
        except OSError as error:
            result["problems"].append(f"Free space unknown: {error}")
            return result
        after = free - reserved - int(total_bytes)
        result.update(free=free, after=after)
        if after < min_free:
            result["problems"].append(
                f"Needs {_gb(total_bytes)}; the {drive.get('label') or 'download'} drive has {_gb(free)} free"
                + (f" ({_gb(reserved)} still owed to other downloads)" if reserved else "")
                + f", so {_gb(max(0, after))} would remain — below the {_gb(min_free)} reserve. "
                f"Deselect tracks or choose a lower quality (about {_gb(min_free - after)} less needed).")

        incomplete = self.adapter.incomplete_folder() if hasattr(self.adapter, "incomplete_folder") else None
        if incomplete:
            try:
                if not same_filesystem(incomplete, settings["dest_root"]):
                    incomplete_free = free_bytes(incomplete)
                    incomplete_after = incomplete_free - running - int(in_flight_bytes)
                    result["incomplete"] = {"free": incomplete_free, "needed": int(in_flight_bytes),
                                            "after": incomplete_after}
                    if incomplete_after < min_free:
                        result["problems"].append(
                            f"Nicotine+'s incomplete-downloads folder is on another drive with {_gb(incomplete_free)} "
                            f"free; the largest files downloading at the same time need {_gb(in_flight_bytes)}, "
                            f"which would leave less than the {_gb(min_free)} reserve there.")
            except OSError:
                pass
        result["ok"] = not result["problems"]
        return result

    def _set(self, record, persist=True, **values):
        with self._lock:
            record.update(values)
            record["updated"] = time.time()
            if record["status"] in TERMINAL:
                self.active.pop(record["id"], None)
        if persist:
            values = dict(values)
            self.db.update("downloads", record["id"], values)
            self._last_persist[record["id"]] = time.time()

    # Creation #

    def create(self, user, vpath, size, attrs, origin, meta=None, quality=None, job_id=None, track_id=None):
        """Create a download record and try to start it. Must run on the main thread."""
        settings = self._get_settings()
        if audio.is_video(vpath) or not audio.is_audio(vpath):
            raise ValueError("Only audio files can be downloaded")

        if self.dest_status()["online"]:
            # (While the drive is away the record simply waits for it; see _try_start)
            problems = validate_destination_root(settings["dest_root"], settings["library_roots"])
            if problems:
                raise ValueError(" ".join(problems))

        if quality is None:
            quality = audio.classify(vpath, size, attrs, settings)

        now = time.time()
        record_id = self.db.insert("downloads", {
            "user": user, "vpath": vpath, "size": int(size or 0), "attrs": attrs or {}, "origin": origin,
            "job_id": job_id, "track_id": track_id, "meta": meta or {}, "quality": quality,
            "status": WAITING_SPACE, "created": now, "updated": now, "bytes_done": 0,
        })
        record = self.db.get_download(record_id)
        with self._lock:
            self.active[record_id] = record
        self._try_start(record)
        return record

    def _staging_dir(self, record):
        return self.dest_root().internal_dir(INCOMING_DIR, str(record["id"]))

    def _try_start(self, record):
        drive = self.dest_status()
        if not drive["online"]:
            if record["status"] != WAITING_DRIVE:
                self._set(record, status=WAITING_DRIVE, error=self._drive_message(drive))
            return False

        if not self.space_ok(record["size"] or 0):
            if record["status"] != WAITING_SPACE or not record.get("error"):
                self._set(record, status=WAITING_SPACE,
                          error=f"Waiting: less than {self._get_settings()['min_free_gb']:g} GB would remain free")
            return False

        root = self.dest_root()
        root.ensure_root()
        staging = self._staging_dir(record)

        existing = self.adapter.get_transfer(record["user"], record["vpath"])
        if existing is not None and os.path.realpath(existing.folder_path or "") != os.path.realpath(staging) \
                and not self.adapter.is_finished(existing.status):
            self._set(record, status=FAILED, error="This file is already in Nicotine+'s download list "
                                                   "(started outside SoulSync); not touching it.")
            return False

        if existing is not None and os.path.realpath(existing.folder_path or "") == os.path.realpath(staging) \
                and self.adapter.is_paused(existing.status):
            self.adapter.retry(existing)   # ours, paused earlier (e.g. while the drive was away)
            transfer = existing
        else:
            transfer = self.adapter.enqueue(record["user"], record["vpath"], staging, record["size"],
                                            record["attrs"])
        now = time.time()
        self._set(record, status=QUEUED, error=None, staging=staging, queued_since=now, started=None,
                  nstatus=transfer.status if transfer is not None else None)
        log("Queued download %s: %s from %s", record["id"], record["vpath"], record["user"])
        return True

    # Periodic sync (main thread) #

    def tick(self):
        settings = self._get_settings()
        min_free = self._min_free()
        try:
            free = self._free()
        except OSError:
            free = None
        reserved = self._reserved()
        low = free is not None and free < min_free
        self.space = {"free": free, "reserved": reserved, "min_free": min_free, "low": low}
        drive = self.dest_status()
        self.drive = drive

        now = time.time()
        queue_timeout = float(settings["queue_timeout_min"]) * 60
        stall_timeout = float(settings["stall_timeout_min"]) * 60

        with self._lock:
            records = list(self.active.values())

        if not drive["online"]:
            self._hold_for_drive(records, drive)
            return
        if self._drive_paused or self._deferred:
            self._release_drive_hold(now)

        for record in records:
            guard(self._sync_record, "download sync")(record, now, low, queue_timeout, stall_timeout)

        # Resume downloads paused by the guard once there is room again
        if not low and self._guard_paused and free is not None and free - reserved >= min_free:
            for record_id in list(self._guard_paused):
                record = self.active.get(record_id)
                self._guard_paused.discard(record_id)
                if record is None:
                    continue
                transfer = self.adapter.get_transfer(record["user"], record["vpath"])
                if transfer is not None:
                    self.adapter.retry(transfer)
                    self._set(record, status=QUEUED, error=None, queued_since=now)

    def _hold_for_drive(self, records, drive):
        """Destination drive unavailable: pause transfers so nothing lands on the wrong disk."""
        for record in records:
            if record["status"] not in IN_NICOTINE or record["id"] in self._drive_paused:
                continue
            transfer = self.adapter.get_transfer(record["user"], record["vpath"])
            if transfer is not None and not self.adapter.is_finished(transfer.status):
                self.adapter.abort(transfer, cancel=False)
                self._drive_paused.add(record["id"])
                self._set(record, status=WAITING_DRIVE, speed=0, error=self._drive_message(drive))
                log("Paused download %s: destination drive unavailable", record["id"], to_nicotine=True)

    def _release_drive_hold(self, now):
        for record_id in list(self._drive_paused):
            self._drive_paused.discard(record_id)
            record = self.active.get(record_id)
            if record is None or record["status"] != WAITING_DRIVE:
                continue
            transfer = self.adapter.get_transfer(record["user"], record["vpath"])
            if transfer is not None:
                self.adapter.retry(transfer)
                self._set(record, status=QUEUED, error=None, queued_since=now)
        for record_id in list(self._deferred):
            self._deferred.discard(record_id)
            self._work.put((record_id, None))

    def _sync_record(self, record, now, low, queue_timeout, stall_timeout):
        status = record["status"]

        if status == WAITING_DRIVE:
            if record["id"] not in self._drive_paused:
                self._try_start(record)
            return

        if status == WAITING_SPACE:
            if not low:
                self._try_start(record)
            return

        if status not in IN_NICOTINE:
            return

        transfer = self.adapter.get_transfer(record["user"], record["vpath"])
        if transfer is None:
            self._set(record, status=CANCELLED, error="Removed from Nicotine+'s download list")
            return

        snap = self.adapter.snapshot(transfer)
        nstatus = snap["status"]
        changes = {"nstatus": nstatus}
        is_playlist = record["origin"] == "playlist"

        if low and status in (QUEUED, DOWNLOADING, RETRYING) and record["id"] not in self._guard_paused \
                and not self.adapter.is_finished(nstatus):
            self.adapter.abort(transfer, cancel=False)
            self._guard_paused.add(record["id"])
            self._set(record, status=PAUSED, nstatus=nstatus,
                      error="Paused: free space below the safety minimum")
            log("Paused download %s: low disk space", record["id"], to_nicotine=True)
            return

        if self.adapter.is_finished(nstatus):
            self._begin_processing(record, None)
            return

        if self.adapter.is_hard_failed(nstatus):
            self._set(record, status=CANCELLED if nstatus == "Cancelled" else FAILED, nstatus=nstatus,
                      error=record.get("error") or nstatus)
            return

        if self.adapter.is_transferring(nstatus):
            if snap["bytes_done"] > (record["bytes_done"] or 0):
                changes["last_progress"] = now
            changes.update(status=DOWNLOADING, bytes_done=snap["bytes_done"], speed=snap["speed"],
                           eta=snap["eta"], queue_pos=0, error=None)
            if not record.get("started"):
                changes["started"] = now
                changes["last_progress"] = now
            last = _first(changes.get("last_progress"), record.get("last_progress"), now)
            if is_playlist and now - last > stall_timeout:
                self._fail_and_remove(record, transfer, "Stalled: no progress for "
                                      f"{stall_timeout / 60:g} min")
                return

        elif self.adapter.is_paused(nstatus):
            if record["id"] not in self._guard_paused:
                changes.update(status=PAUSED, speed=0)

        elif self.adapter.is_soft_failed(nstatus):
            changes.update(status=RETRYING, speed=0, error=f"{nstatus} (Nicotine+ will retry)")
            if is_playlist and now - _first(record.get("queued_since"), now) > queue_timeout:
                self._fail_and_remove(record, transfer, f"Gave up: {nstatus}")
                return

        else:  # queued / getting status
            if record["status"] == DOWNLOADING:
                changes["queued_since"] = now
            changes.update(status=QUEUED, speed=0, queue_pos=snap["queue_pos"])
            since = _first(changes.get("queued_since"), record.get("queued_since"), now)
            if is_playlist and now - since > queue_timeout:
                self._fail_and_remove(record, transfer, f"Queued for more than {queue_timeout / 60:g} min")
                return

        status_changed = changes.get("status") != record["status"] or changes.get("error") != record.get("error")
        persist = status_changed or now - self._last_persist.get(record["id"], 0) > 5
        self._set(record, persist=persist, **changes)

    def _fail_and_remove(self, record, transfer, reason):
        try:
            self.adapter.abort(transfer, cancel=True)
            self.adapter.clear(transfer)
        except Exception:  # pylint: disable=broad-except
            log_exception("abort transfer")
        self.db.block(record["user"], record["vpath"], reason)
        self._set(record, status=FAILED, error=reason, speed=0)
        log("Download %s failed: %s", record["id"], reason)

    # Completion #

    def on_download_finished(self, user, vpath, real_path):
        """Nicotine+ plugin hook (main thread)."""
        with self._lock:
            match = next((record for record in self.active.values()
                          if record["user"] == user and record["vpath"] == vpath
                          and record["status"] in IN_NICOTINE), None)
        if match is not None:
            self._begin_processing(match, real_path)

    def _begin_processing(self, record, real_path):
        if record["status"] == PROCESSING:
            return
        self._set(record, status=PROCESSING, speed=0, eta=0, bytes_done=record["size"], finished=time.time(),
                  error=None)
        self._work.put((record["id"], real_path))

    def _worker_loop(self):
        while not self._stopping:
            item = self._work.get()
            if item is None:
                break
            record_id, real_path = item
            try:
                self._process(record_id, real_path)
            except Exception as error:  # pylint: disable=broad-except
                log_exception("post-processing")
                record = self.active.get(record_id) or self.db.get_download(record_id)
                if record is not None:
                    self._set(record, status=FAILED, error=f"Post-processing failed: {error}")

    def _locate_file(self, record, real_path):
        root = self.dest_root()
        staging = record.get("staging") or self._staging_dir(record)
        if real_path and os.path.isfile(real_path):
            try:
                root.check(real_path)
                return real_path
            except Exception:  # pylint: disable=broad-except
                pass
        if staging and os.path.isdir(staging):
            files = [os.path.join(staging, name) for name in sorted(os.listdir(staging))
                     if os.path.isfile(os.path.join(staging, name))]
            wanted = record["vpath"].replace("/", "\\").split("\\")[-1]
            for path in files:
                if os.path.basename(path) == wanted:
                    return path
            audio_files = [path for path in files if audio.is_audio(path)]
            if audio_files:
                return audio_files[0]
        return None

    def _process(self, record_id, real_path):
        record = self.active.get(record_id) or self.db.get_download(record_id)
        if record is None:
            return
        settings = self._get_settings()
        drive = self.dest_status()
        if not drive["online"]:
            # Finish later, when the drive is back (the file stays where Nicotine+ put it)
            self._deferred.add(record_id)
            self._set(record, error=self._drive_message(drive))
            return
        root = self.dest_root()
        path = self._locate_file(record, real_path)

        if path is None:
            if record.get("final_path") and os.path.isfile(record["final_path"]):
                self._set(record, status=COMPLETED)
            else:
                self._set(record, status=FAILED, error="Finished file not found in staging folder")
            return

        # 1. Verify
        verdict = None
        if settings["verify_downloads"] and verify.available():
            verdict = verify.analyse(path)
        elif settings["verify_downloads"]:
            verdict = {"verdict": "unknown", "notes": ["ffmpeg/ffprobe not installed"], "probe": {}}

        reject_reason = None
        if verdict and record["origin"] == "playlist":
            probe = verdict.get("probe") or {}
            if verdict["verdict"] == "suspect" and settings["reject_suspect_lossless"]:
                reject_reason = "; ".join(verdict["notes"]) or "Suspected fake lossless"
            wanted_ms = (record.get("meta") or {}).get("duration_ms")
            if not reject_reason and wanted_ms and probe.get("duration"):
                diff = abs(probe["duration"] - wanted_ms / 1000)
                tolerance = float(settings["duration_tolerance_s"])
                if diff > max(tolerance * 2, 8):
                    reject_reason = f"Duration differs from playlist by {diff:.0f}s"
            if not reject_reason and probe.get("error"):
                reject_reason = f"Unreadable audio file: {probe['error']}"

        if reject_reason:
            quarantine = root.internal_dir(QUARANTINE_DIR, str(record["id"]))
            final = root.move_file(path, quarantine, os.path.basename(path))
            root.remove_empty_dirs(os.path.dirname(path))
            self.db.block(record["user"], record["vpath"], reject_reason)
            self._set(record, status=REJECTED, error=reject_reason, verify=verdict or {}, final_path=final)
            log("Rejected download %s: %s", record["id"], reject_reason, to_nicotine=True)
            return

        # 2. Organise
        directory, filename = self._target_for(record, path, settings)
        final = root.move_file(path, directory, filename)
        root.remove_empty_dirs(os.path.dirname(path))
        self.library.add_file(final)
        notes = (verdict or {}).get("notes") or []
        self._set(record, status=COMPLETED, final_path=final, verify=verdict or {},
                  error=("; ".join(notes) if verdict and verdict.get("verdict") == "suspect" else None))
        log("Completed download %s -> %s", record["id"], final)

    def _target_for(self, record, path, settings):
        meta = dict(record.get("meta") or {})
        ext = os.path.splitext(path)[1].lower()

        if record["origin"] != "playlist":
            tags = _read_tags(path)
            meta = {
                "artist": tags.get("albumartist") or tags.get("artist") or meta.get("artist"),
                "album": tags.get("album") or meta.get("album"),
                "title": tags.get("title") or meta.get("title"),
                "track": tags.get("track") or meta.get("track"),
                "year": tags.get("year") or meta.get("year"),
            }

        values = {
            "artist": (meta.get("album_artist") or meta.get("artist") or "Unknown Artist"),
            "album": clean_album(meta.get("album") or "") or "Unknown Album",
            "title": meta.get("title") or os.path.splitext(os.path.basename(path))[0],
            "track": f"{int(meta['track']):02d}" if str(meta.get("track") or "").isdigit() else "",
            "year": str(meta.get("year") or ""),
            "ext_upper": ext.lstrip(".").upper(),
        }
        if record["origin"] == "playlist":
            values["title"] = meta.get("title") or values["title"]

        folder = _render(settings["folder_template"], values)
        components = [sanitize_component(part, "Unknown") for part in folder.split("/") if part.strip()]
        name = sanitize_component(_render(settings["file_template"], values), "Track").strip(" -")
        root = self.dest_root()
        directory = root.check(os.path.join(root.root, *components)) if components else root.root
        return directory, (name or "Track") + ext

    # User actions (main thread) #

    def cancel(self, record_id):
        record = self.active.get(record_id)
        if record is None:
            return False
        if record["status"] in IN_NICOTINE:
            transfer = self.adapter.get_transfer(record["user"], record["vpath"])
            if transfer is not None:
                self.adapter.abort(transfer, cancel=True)
                self.adapter.clear(transfer)
        if record["status"] == PROCESSING:
            return False
        self._guard_paused.discard(record_id)
        self._drive_paused.discard(record_id)
        self._set(record, status=CANCELLED, error="Cancelled", speed=0)
        return True

    def pause(self, record_id):
        record = self.active.get(record_id)
        if record is None or record["status"] not in (QUEUED, DOWNLOADING, RETRYING):
            return False
        transfer = self.adapter.get_transfer(record["user"], record["vpath"])
        if transfer is not None:
            self.adapter.abort(transfer, cancel=False)
        self._set(record, status=PAUSED, speed=0, error="Paused")
        return True

    def resume(self, record_id):
        record = self.active.get(record_id)
        if record is None or record["status"] != PAUSED:
            return False
        if self.space.get("low"):
            raise ValueError("Free space is below the safety minimum")
        transfer = self.adapter.get_transfer(record["user"], record["vpath"])
        self._guard_paused.discard(record_id)
        if transfer is not None:
            self.adapter.retry(transfer)
            self._set(record, status=QUEUED, error=None, queued_since=time.time())
            return True
        return self._try_start(record)

    def retry(self, record_id):
        record = self.db.get_download(record_id)
        if record is None or record["status"] not in (FAILED, CANCELLED):
            return False
        self.db.execute("DELETE FROM blocklist WHERE user = ? AND vpath = ?", (record["user"], record["vpath"]))
        transfer = self.adapter.get_transfer(record["user"], record["vpath"])
        if transfer is not None:
            self.adapter.clear(transfer)
        record.update(status=WAITING_SPACE, error=None, bytes_done=0, speed=0)
        with self._lock:
            self.active[record_id] = record
        self.db.update("downloads", record_id, {"status": WAITING_SPACE, "error": None, "bytes_done": 0})
        return self._try_start(record)

    def remove(self, record_id):
        """Forget a finished record (history only; never touches files)."""
        record = self.db.get_download(record_id)
        if record is None or record["status"] not in TERMINAL:
            return False
        self.db.execute("DELETE FROM downloads WHERE id = ?", (record_id,))
        return True

    # Queries #

    def get(self, record_id):
        with self._lock:
            record = self.active.get(record_id)
        return dict(record) if record else self.db.get_download(record_id)

    def public(self, record):
        size = record.get("size") or 0
        done = record.get("bytes_done") or 0
        dest = self._get_settings()["dest_root"]
        final = record.get("final_path")
        verdict = record.get("verify") or {}
        return {
            "id": record["id"],
            "user": record["user"],
            "path": record["vpath"],
            "filename": record["vpath"].replace("/", "\\").split("\\")[-1],
            "size": size,
            "origin": record["origin"],
            "job_id": record.get("job_id"),
            "track_id": record.get("track_id"),
            "status": record["status"],
            "nstatus": record.get("nstatus"),
            "error": record.get("error"),
            "progress": (done / size) if size else (1.0 if record["status"] == COMPLETED else 0.0),
            "bytes_done": done,
            "speed": record.get("speed") or 0,
            "eta": record.get("eta") or 0,
            "queue_pos": record.get("queue_pos") or 0,
            "created": record.get("created"),
            "started": record.get("started"),
            "finished": record.get("finished"),
            "final_path": os.path.relpath(final, dest) if final and final.startswith(dest) else final,
            "quality": record.get("quality") or {},
            "verify": {"verdict": verdict.get("verdict"), "notes": verdict.get("notes"),
                       "probe": verdict.get("probe"), "cutoff_hz": verdict.get("cutoff_hz"),
                       "fake_hires": verdict.get("fake_hires", False)} if verdict else None,
            "meta": record.get("meta") or {},
        }

    def list(self, statuses=None, limit=1000):
        with self._lock:
            active = [dict(record) for record in self.active.values()]
        active_ids = {record["id"] for record in active}
        history = [record for record in self.db.downloads(limit=limit) if record["id"] not in active_ids]
        records = active + history
        if statuses:
            records = [record for record in records if record["status"] in statuses]
        records.sort(key=lambda record: record["id"], reverse=True)
        return [self.public(record) for record in records[:limit]]

    def counts(self):
        rows = self.db.query("SELECT status, COUNT(*) AS n FROM downloads GROUP BY status")
        return {row["status"]: row["n"] for row in rows}


def _gb(value):
    value = max(0, value)
    return f"{value / GB:.1f} GB" if value >= GB else f"{value / 1024 ** 2:.0f} MB"


def _existing(path):
    """Nearest existing folder of *path* (the destination may not exist yet)."""
    probe = os.path.abspath(path)
    while not os.path.exists(probe) and os.path.dirname(probe) != probe:
        probe = os.path.dirname(probe)
    return probe


def same_filesystem(first, second):
    return os.stat(_existing(first)).st_dev == os.stat(_existing(second)).st_dev


def _first(*values):
    return next((value for value in values if value is not None), None)


class _SafeDict(dict):
    def __missing__(self, key):
        return ""


def _render(template, values):
    try:
        return string.Formatter().vformat(template, (), _SafeDict(values))
    except (ValueError, IndexError, KeyError):
        return values.get("title", "Track")
