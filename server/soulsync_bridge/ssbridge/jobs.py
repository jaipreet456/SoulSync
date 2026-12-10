"""Playlist synchronisation engine (runs on the server, survives client disconnects).

Track state machine
-------------------
new ──match──▶ existing (already in library or SoulSync-Test; skipped)
   └────────▶ missing ──search──▶ searching ──rank──▶ ready ──▶ downloading ──▶ done
                 ▲                      │                ▲            │
                 └── next query ◀───────┘ (no results)   └─ next candidate (failed / rejected)
Terminal: existing, skipped, done, failed, not_found, cancelled
"""

import time

from . import audio
from . import downloads as dl
from . import textmatch
from .util import guard, log

TERMINAL = {"existing", "skipped", "done", "failed", "not_found", "cancelled"}
MAX_PER_USER = 2


def track_queries(track):
    artists = track.get("artists") or []
    primary = artists[0] if artists else ""
    title = track.get("title", "")
    queries = []
    first = textmatch.search_query(primary, title)
    if first:
        queries.append(first)
    title_only = textmatch.search_query(None, title, include_artist=False)
    significant = [word for word in title_only.split() if len(word) >= 3]
    if title_only and title_only not in queries and (len(significant) >= 2 or len(title_only) >= 10):
        queries.append(title_only)
    return queries


class PlaylistEngine:

    def __init__(self, db, searches, downloads, library, get_settings):
        self.db = db
        self.searches = searches
        self.downloads = downloads
        self.library = library
        self._get_settings = get_settings
        self._last_auto_search = 0.0
        self.message = None

    # Job management (any thread; DB is thread-safe) #

    def create_job(self, name, source_url, tracks, meta=None):
        if not tracks:
            raise ValueError("Playlist has no tracks")
        now = time.time()
        job_id = self.db.insert("jobs", {"name": name or "Playlist", "source_url": source_url, "status": "running",
                                         "meta": meta or {}, "created": now, "updated": now})
        for index, track in enumerate(tracks):
            title = str(track.get("title") or "").strip()
            if not title:
                continue
            artists = [str(artist) for artist in (track.get("artists") or []) if str(artist).strip()]
            if not artists and track.get("artist"):
                artists = [str(track["artist"])]
            selected = track.get("selected", True)
            self.db.insert("job_tracks", {
                "job_id": job_id, "idx": index, "title": title, "artists": artists,
                "album": track.get("album") or "", "duration_ms": int(track.get("duration_ms") or 0) or None,
                "meta": {key: track.get(key) for key in ("apple_id", "isrc", "artwork", "track_number", "explicit")
                         if track.get(key) is not None},
                "state": "new" if selected else "skipped",
                "detail": None if selected else "Deselected",
                "updated": now,
            })
        log("Created playlist job %s (%s) with %d tracks", job_id, name, len(tracks), to_nicotine=True)
        return job_id

    def action(self, job_id, action):
        job = self.db.get_job(job_id)
        if job is None:
            raise KeyError("No such job")

        if action == "pause" and job["status"] == "running":
            self.db.update("jobs", job_id, {"status": "paused"})
        elif action == "resume" and job["status"] in ("paused", "completed"):
            self.db.update("jobs", job_id, {"status": "running"})
        elif action == "cancel" and job["status"] not in ("cancelled",):
            for track in self.db.job_tracks(job_id):
                if track["state"] in TERMINAL:
                    continue
                if track["state"] == "searching" and track.get("search_token"):
                    self.searches.stop_main_thread(track["search_token"])
                if track["state"] == "downloading" and track.get("download_id"):
                    self.downloads.cancel(track["download_id"])
                self.db.update("job_tracks", track["id"], {"state": "cancelled", "detail": "Job cancelled"})
            self.db.update("jobs", job_id, {"status": "cancelled"})
        elif action == "retry_failed":
            for track in self.db.job_tracks(job_id):
                if track["state"] in ("failed", "not_found", "cancelled"):
                    self.db.update("job_tracks", track["id"], {
                        "state": "missing", "detail": "Retrying", "query_index": 0, "candidates": [],
                        "cand_index": 0, "attempts": 0, "download_id": None})
            self.db.update("jobs", job_id, {"status": "running"})
        elif action == "delete":
            if job["status"] not in ("cancelled", "completed"):
                raise ValueError("Cancel the job before removing it")
            self.db.execute("DELETE FROM job_tracks WHERE job_id = ?", (job_id,))
            self.db.execute("DELETE FROM jobs WHERE id = ?", (job_id,))
        else:
            raise ValueError(f"Action '{action}' not possible for a {job['status']} job")
        return True

    # Engine (main thread) #

    def tick(self):
        running = [job for job in self.db.jobs() if job["status"] == "running"]
        if not running:
            return

        if self.library.state not in ("ready", "error"):
            if self.library.state == "idle":
                self.library.scan_async()
            self.message = "Waiting for library index"
            return
        self.message = None

        settings = self._get_settings()
        all_tracks = {job["id"]: self.db.job_tracks(job["id"]) for job in running}
        downloading = sum(1 for tracks in all_tracks.values() for track in tracks if track["state"] == "downloading")
        searching = sum(1 for tracks in all_tracks.values() for track in tracks if track["state"] == "searching")

        for job in running:
            tracks = all_tracks[job["id"]]
            for track in tracks:
                state = track["state"]
                if state == "new":
                    guard(self._match, "match track")(track, settings)
                elif state == "searching":
                    if guard(self._check_search, "check search")(track, settings):
                        searching -= 1
                elif state == "downloading":
                    if guard(self._check_download, "check download")(track, settings):
                        downloading -= 1

            for track in self.db.job_tracks(job["id"]):
                if track["state"] == "ready" and downloading < settings["max_parallel_downloads"]:
                    if guard(self._start_download, "start download")(track, settings):
                        downloading += 1

            now = time.time()
            if searching == 0 and now - self._last_auto_search >= settings["search_interval_s"]:
                pending = next((t for t in self.db.job_tracks(job["id"]) if t["state"] == "missing"), None)
                if pending is not None and guard(self._start_search, "start search")(pending):
                    searching += 1
                    self._last_auto_search = now

            if all(track["state"] in TERMINAL for track in self.db.job_tracks(job["id"])):
                self.db.update("jobs", job["id"], {"status": "completed"})
                log("Playlist job %s completed", job["id"], to_nicotine=True)

    def _wanted(self, track):
        return {"title": track["title"], "artists": track["artists"] or [], "album": track.get("album"),
                "duration_ms": track.get("duration_ms")}

    def _match(self, track, settings):
        entry, confidence = self.library.match(self._wanted(track), settings["duration_tolerance_s"])
        if entry is not None:
            where = "SoulSync-Test" if entry["source"] == "soulsync" else "library"
            self.db.update("job_tracks", track["id"], {
                "state": "existing", "match_path": entry["path"],
                "detail": f"Already in {where} ({confidence:.0%} match)"})
        else:
            self.db.update("job_tracks", track["id"], {"state": "missing", "detail": "Not in library"})

    def _start_search(self, track):
        queries = track_queries(self._wanted(track))
        index = track.get("query_index") or 0
        if index >= len(queries):
            self.db.update("job_tracks", track["id"], {"state": "not_found", "detail": "No usable search terms"})
            return False
        session = self.searches.start(queries[index], purpose="auto")
        self.db.update("job_tracks", track["id"], {
            "state": "searching", "search_token": session.token, "search_started": time.time(),
            "detail": f"Searching: {queries[index]}"})
        return True

    def _check_search(self, track, settings):
        """Returns True when the search finished (state left 'searching')."""
        token = track.get("search_token")
        session = self.searches.get(token) if token else None
        elapsed = time.time() - (track.get("search_started") or 0)

        if session is None:
            self.db.update("job_tracks", track["id"], {"state": "missing", "detail": "Search lost; retrying"})
            return True
        if elapsed < settings["search_wait_s"]:
            return False

        candidates = self._rank(track, session.results, settings)
        self.searches.stop_main_thread(token)
        queries = track_queries(self._wanted(track))
        next_query = (track.get("query_index") or 0) + 1

        if candidates:
            self.db.update("job_tracks", track["id"], {
                "state": "ready", "candidates": candidates, "cand_index": 0, "search_token": None,
                "detail": f"{len(candidates)} candidate(s); best: {candidates[0]['label']}"})
        elif next_query < len(queries):
            self.db.update("job_tracks", track["id"], {
                "state": "missing", "query_index": next_query, "search_token": None,
                "detail": f"No suitable results ({len(session.results)} total); trying another search"})
        else:
            self.db.update("job_tracks", track["id"], {
                "state": "not_found", "search_token": None,
                "detail": f"No suitable results ({len(session.results)} total)"})
        return True

    def _rank(self, track, results, settings):
        wanted = self._wanted(track)
        bad_users = self.db.blocked_users()
        scored = []
        seen = set()
        for result in results:
            key = (result["user"], result["path"])
            if key in seen or self.db.is_blocked(*key):
                continue
            seen.add(key)
            score, reasons = audio.match_candidate(wanted, result, settings)
            if score is None:
                continue
            if result["user"] in bad_users:
                score -= 40 * bad_users[result["user"]]
            scored.append((score, result, reasons))

        scored.sort(key=lambda item: item[0], reverse=True)
        per_user = {}
        candidates = []
        limit = int(settings["max_candidates"])
        for score, result, reasons in scored:
            if per_user.get(result["user"], 0) >= MAX_PER_USER:
                continue
            per_user[result["user"]] = per_user.get(result["user"], 0) + 1
            candidates.append({
                "user": result["user"], "path": result["path"], "size": result["size"], "attrs": result["attrs"],
                "quality": result["quality"], "label": result["quality"]["label"], "score": round(score, 1),
                "reasons": reasons, "free_slot": result["free_slot"], "queue": result["queue"],
            })
            if len(candidates) >= limit:
                break
        return candidates

    def _start_download(self, track, settings):
        candidates = track.get("candidates") or []
        index = track.get("cand_index") or 0
        while index < len(candidates) and self.db.is_blocked(candidates[index]["user"], candidates[index]["path"]):
            index += 1
        if index >= len(candidates):
            self._next_or_fail(track, "All candidates failed")
            return False

        cand = candidates[index]
        artists = track["artists"] or []
        meta = {"artist": artists[0] if artists else None, "artists": artists,
                "album": textmatch.clean_album(track.get("album") or "") or None, "title": track["title"],
                "duration_ms": track.get("duration_ms")}
        try:
            record = self.downloads.create(cand["user"], cand["path"], cand["size"], cand["attrs"], "playlist",
                                           meta=meta, quality=cand["quality"], job_id=track["job_id"],
                                           track_id=track["id"])
        except ValueError as error:
            self.db.update("jobs", track["job_id"], {"status": "paused"})
            self.db.update("job_tracks", track["id"], {"detail": f"Paused: {error}"})
            return False

        self.db.update("job_tracks", track["id"], {
            "state": "downloading", "cand_index": index, "download_id": record["id"],
            "attempts": (track.get("attempts") or 0) + 1,
            "detail": f"Downloading {cand['label']} from {cand['user']} (candidate {index + 1}/{len(candidates)})"})
        return True

    def _check_download(self, track, settings):
        """Returns True when the track left the 'downloading' state."""
        record = self.downloads.get(track.get("download_id")) if track.get("download_id") else None
        if record is None:
            self._advance(track, "Download record missing", settings)
            return True

        status = record["status"]
        if status == dl.COMPLETED:
            self.db.update("job_tracks", track["id"], {
                "state": "done", "match_path": record.get("final_path"),
                "detail": "Downloaded" + (f" ({record['error']})" if record.get("error") else "")})
            return True
        if status in (dl.FAILED, dl.REJECTED, dl.CANCELLED):
            self.db.block(record["user"], record["vpath"], record.get("error") or status)
            self._advance(track, record.get("error") or status, settings)
            return True
        return False

    def _advance(self, track, reason, settings):
        next_index = (track.get("cand_index") or 0) + 1
        candidates = track.get("candidates") or []
        if next_index < len(candidates) and (track.get("attempts") or 0) < int(settings["max_candidates"]):
            self.db.update("job_tracks", track["id"], {
                "state": "ready", "cand_index": next_index, "download_id": None,
                "detail": f"Previous source failed ({reason}); trying next"})
        else:
            self._next_or_fail(track, reason)

    def _next_or_fail(self, track, reason):
        queries = track_queries(self._wanted(track))
        next_query = (track.get("query_index") or 0) + 1
        if next_query < len(queries):
            self.db.update("job_tracks", track["id"], {
                "state": "missing", "query_index": next_query, "candidates": [], "cand_index": 0,
                "download_id": None, "detail": f"{reason}; trying another search"})
        else:
            self.db.update("job_tracks", track["id"], {"state": "failed", "download_id": None,
                                                       "detail": f"Failed: {reason}"})

    # Queries #

    @staticmethod
    def summarize(tracks):
        counts = {"total": len(tracks), "existing": 0, "skipped": 0, "missing": 0, "searching": 0,
                  "downloading": 0, "completed": 0, "failed": 0, "pending": 0, "cancelled": 0}
        for track in tracks:
            state = track["state"]
            if state == "existing":
                counts["existing"] += 1
            elif state == "skipped":
                counts["skipped"] += 1
            elif state == "done":
                counts["completed"] += 1
            elif state in ("failed", "not_found"):
                counts["failed"] += 1
            elif state == "cancelled":
                counts["cancelled"] += 1
            elif state == "searching":
                counts["searching"] += 1
            elif state == "downloading":
                counts["downloading"] += 1
            else:
                counts["pending"] += 1
        counts["missing"] = counts["total"] - counts["existing"] - counts["skipped"]
        return counts

    def public_job(self, job, include_tracks=False):
        tracks = self.db.job_tracks(job["id"])
        result = {key: job[key] for key in ("id", "name", "source_url", "status", "created", "updated", "meta")}
        result["counts"] = self.summarize(tracks)
        if include_tracks:
            items = []
            for track in tracks:
                item = {key: track.get(key) for key in ("id", "idx", "title", "artists", "album", "duration_ms",
                                                         "state", "detail", "match_path", "attempts", "meta")}
                item["candidates"] = [{key: cand.get(key) for key in ("user", "path", "label", "score", "size")}
                                      for cand in (track.get("candidates") or [])]
                item["cand_index"] = track.get("cand_index")
                if track.get("download_id"):
                    record = self.downloads.get(track["download_id"])
                    if record:
                        size = record.get("size") or 0
                        item["download"] = {"id": record["id"], "status": record["status"],
                                            "progress": (record.get("bytes_done") or 0) / size if size else 0,
                                            "speed": record.get("speed") or 0, "user": record["user"],
                                            "label": (record.get("quality") or {}).get("label")}
                items.append(item)
            result["tracks"] = items
        return result
