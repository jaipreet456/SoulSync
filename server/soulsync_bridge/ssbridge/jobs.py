"""Playlist synchronisation engine (runs on the server, survives client disconnects).

Track state machine
-------------------
new ──match──▶ existing (already on one of the library drives; skipped)
   ├────────▶ possible (maybe the same recording: waits for the user's decision)
   └────────▶ missing ──search──▶ searching ──rank──▶ ready ──▶ downloading ──▶ done
                 ▲                      │                ▲            │
                 └── next query ◀───────┘ (no results)   └─ next candidate (failed / rejected)
Terminal: existing, possible, skipped, done, failed, not_found, not_checked, cancelled
*not_found*: Soulseek works, nobody shares the song.  *not_checked*: Soulseek delivered nothing, so nobody knows.
A "possible" track is downloaded only if the user chooses "Download anyway".

Pre-download review (jobs created with ``review=True``)
-------------------------------------------------------
Job status: analyzing ──▶ review ──confirm──▶ running ──▶ completed
                    └──────────┴──cancel──▶ cancelled (nothing was downloaded)
While *analyzing*, tracks go through exactly the same matching, searching and
ranking as above, but a *ready* track is never started.  In *review* the user
sees what would be downloaded and how much space it needs (``plan()``), can
pick another candidate, set a quality ceiling, skip tracks and decide
possible matches; ``confirm()`` re-checks the library and the free space and
only then switches the job to *running*, where the normal download path
(candidate fallback, per-file space guard) takes over.  Everything is stored
in SQLite, so analysis continues while the app is closed.

The library check covers every drive, whatever the download destination is.
A track that is already being searched for or downloaded (by another playlist
or a manual download) is not started twice; it is checked against the library
again once the other copy has arrived.
"""

import json
import time

from . import audio
from . import downloads as dl
from . import followup
from . import textmatch
from .searchhealth import PAUSE, STOP, SearchHealth
from .util import guard, log

TERMINAL = {"existing", "possible", "skipped", "done", "failed", "not_found", "not_checked", "cancelled"}
IN_FLIGHT = {"searching", "ready", "downloading"}
ANALYZING, REVIEW = "analyzing", "review"
PRE_DOWNLOAD = {ANALYZING, REVIEW}
UNANALYZED = {"new", "missing", "searching"}
MATCH_BUDGET_S = 0.05  # library checks per engine tick (Nicotine+'s main thread); the rest wait for the next tick
TIER_KEEP = 2        # best candidates kept per quality level beyond max_candidates (quality ceiling)
TRACK_META = ("apple_id", "isrc", "artwork", "track_number", "disc_number", "explicit", "position", "duplicate_of",
              "duplicate_kind")
IMPORT_FIELDS = {"source": str, "complete": bool, "reported_total": int, "at_least": int, "retrieved": int,
                 "duplicates": int, "unavailable": int, "not_returned": int, "next_offset": int, "message": str,
                 "note": str}


def clean_import(report):
    """The app's playlist-import report, reduced to known fields (stored with the job)."""
    report = report if isinstance(report, dict) else {}
    clean = {}
    for key, kind in IMPORT_FIELDS.items():
        value = report.get(key)
        if value is None:
            continue
        try:
            clean[key] = bool(value) if kind is bool else int(value) if kind is int else str(value)[:500]
        except (TypeError, ValueError):
            continue
    clean["failed_pages"] = len(report.get("failed_pages") or []) if isinstance(report.get("failed_pages"), list) \
        else int(report.get("failed_pages") or 0)
    clean.setdefault("complete", False)       # a report that does not say "complete" is not trusted as complete
    return clean


def _entry_key(title, artists, apple_id):
    if apple_id:
        return ("id", str(apple_id))
    return ("text", str(title).casefold(), tuple(str(artist).casefold() for artist in artists or []))


def track_identity(title, artists):
    """Key for "the same recording" used to avoid downloading it twice at once."""
    base, strong, soft = textmatch.parse_title(title or "")
    primary = (artists or [""])[0] if artists else ""
    return textmatch.norm(base), strong, soft, textmatch.norm(primary)
MAX_PER_USER = 2


def arrange_candidates(pool, ceiling=None, pick=None, limit=5):
    """The candidates a track will be downloaded from, in order (the download engine tries them in turn).

    *pool* is in ranking order.  Only candidates at or below the quality
    *ceiling* are used; the user's *pick* goes first and the rest keep their
    ranking order as fallbacks.
    """
    allowed = [cand for cand in pool if audio.within_ceiling(cand.get("quality"), ceiling)]
    if pick:
        chosen = [cand for cand in allowed if cand["user"] == pick.get("user") and cand["path"] == pick.get("path")]
        allowed = chosen + [cand for cand in allowed if cand not in chosen]
    return allowed[:max(1, int(limit))]


def _candidate_view(cand, index, duration_ms, ceiling):
    size, exact = audio.candidate_size(cand, duration_ms)
    quality = cand.get("quality") or {}
    return {"index": index, "user": cand["user"], "path": cand["path"], "label": cand.get("label"),
            "kind": quality.get("kind"), "flags": quality.get("flags") or [], "score": cand.get("score"),
            "reasons": cand.get("reasons") or [], "free_slot": cand.get("free_slot"), "queue": cand.get("queue"),
            "size": size, "exact": exact, "allowed": audio.within_ceiling(quality, ceiling)}


def _largest(track):
    """Size of the largest source a track may be downloaded from (0 if unknown)."""
    sizes = [audio.candidate_size(cand, track.get("duration_ms"))[0] for cand in track.get("candidates") or []]
    return max((size for size in sizes if size), default=0)


def _identity(row):
    """track_identity() of a light row from ``db.job_track_states``."""
    try:
        artists = json.loads(row.get("artists_json") or "[]")
    except ValueError:
        artists = []
    return track_identity(row["title"], artists if isinstance(artists, list) else [])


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
        self.health = SearchHealth()
        self._probe = None            # token of the search that checks whether an outage is over
        searches.on_response = self._soulseek_answered
        # What an interrupted analysis had not decided yet is searched again
        for job in db.jobs():
            if job["status"] == ANALYZING:
                self._search_again([track for track in db.job_tracks(job["id"]) if track["state"] == "not_checked"],
                                   "Searching again after a restart")

    # Job management (any thread; DB is thread-safe) #

    def create_job(self, name, source_url, tracks, meta=None, review=False):
        """New playlist job.  With *review* nothing is downloaded until ``confirm()``."""
        if not tracks:
            raise ValueError("Playlist has no tracks")
        now = time.time()
        meta = dict(meta or {})
        if review:
            meta.update(review=True, ceiling="best", analysis_started=now)
        if "import" in meta:
            meta["import"] = clean_import(meta["import"])
        job_id = self.db.insert("jobs", {"name": name or "Playlist", "source_url": source_url,
                                         "status": ANALYZING if review else "running",
                                         "meta": meta, "created": now, "updated": now})
        added, without_title = self._insert_tracks(job_id, tracks, 0, now)
        if without_title:
            meta.setdefault("import", {})["without_title"] = without_title
            self.db.update("jobs", job_id, {"meta": meta})
        log("Created playlist job %s (%s) with %d tracks", job_id, name, added, to_nicotine=True)
        return job_id

    def _insert_tracks(self, job_id, tracks, first_idx, now):
        """Insert playlist entries; returns (inserted, skipped for having no title)."""
        added = without_title = 0
        for offset, track in enumerate(tracks):
            title = str(track.get("title") or "").strip()
            if not title:
                without_title += 1
                continue
            artists = [str(artist) for artist in (track.get("artists") or []) if str(artist).strip()]
            if not artists and track.get("artist"):
                artists = [str(track["artist"])]
            selected = track.get("selected", True)
            duplicate = track.get("duplicate_of")
            self.db.insert("job_tracks", {
                "job_id": job_id, "idx": first_idx + offset, "title": title, "artists": artists,
                "album": track.get("album") or "", "duration_ms": int(track.get("duration_ms") or 0) or None,
                "meta": {key: track.get(key) for key in TRACK_META if track.get(key) is not None},
                "state": "new" if selected else "skipped",
                "detail": None if selected else (f"Duplicate of #{duplicate} in the playlist" if duplicate
                                                 else "Deselected"),
                "updated": now,
            })
            added += 1
        return added, without_title

    def add_tracks(self, job_id, tracks, import_report=None):
        """Add tracks retrieved later (the rest of an incomplete playlist) to a job under review.

        Entries the job already has are recognised by Apple ID (or title and
        artists), counting repeats, so the whole re-imported playlist can be
        sent.  The job goes back to analysing; nothing is downloaded.
        """
        job = self.db.get_job(job_id)
        if job is None:
            raise KeyError("No such job")
        if job["status"] not in PRE_DOWNLOAD:
            raise ValueError("Tracks can only be added before downloading starts")
        existing = {}
        rows = self.db.job_tracks(job_id)
        for row in rows:
            key = _entry_key(row["title"], row["artists"], (row.get("meta") or {}).get("apple_id"))
            existing[key] = existing.get(key, 0) + 1
        new = []
        for track in tracks:
            artists = track.get("artists") or ([track["artist"]] if track.get("artist") else [])
            key = _entry_key(str(track.get("title") or "").strip(), artists, track.get("apple_id"))
            if existing.get(key):
                existing[key] -= 1
            else:
                new.append(track)
        now = time.time()
        added, without_title = self._insert_tracks(job_id, new, max([row["idx"] for row in rows] or [-1]) + 1, now)
        meta = dict(job.get("meta") or {})
        if import_report is not None:
            meta["import"] = clean_import(import_report)
            if without_title:
                meta["import"]["without_title"] = without_title
        values = {"meta": meta}
        if added:
            values["status"] = ANALYZING
        self.db.update("jobs", job_id, values)
        log("Playlist job %s: %d track(s) added after re-importing", job_id, added, to_nicotine=True)
        return added

    def action(self, job_id, action):
        """Returns what the app's reply needs beyond the job: the report of a cancel, the id of a follow-up review."""
        job = self.db.get_job(job_id)
        if job is None:
            raise KeyError("No such job")

        if action == "pause" and job["status"] == "running":
            self.db.update("jobs", job_id, {"status": "paused"})
        elif action == "resume" and job["status"] in ("paused", "completed"):
            self.db.update("jobs", job_id, {"status": "running"})
        elif action == "cancel":
            return {"cancel": self._cancel(job)}
        elif action == "check_remaining" and job["status"] in ("running", "paused", "completed"):
            songs = [track for track in self.db.job_tracks(job_id) if track["state"] == "not_checked"]
            if not songs:
                raise ValueError("Every song of this playlist was checked")
            return {"follow_up": self._to_follow_up(job, songs, "Checking again")}
        elif action == "check_remaining" and job["status"] == REVIEW:
            # Only the songs Soulseek gave no answer for, each with a fresh start; everything else in the review
            # (found songs, chosen sources, decisions) stays as it is
            self._search_again([track for track in self.db.job_tracks(job_id) if track["state"] == "not_checked"],
                               "Checking again")
            self.db.update("jobs", job_id, {"status": ANALYZING})
        elif action == "retry_failed":
            for track in self.db.job_tracks(job_id):
                if track["state"] in ("failed", "not_found", "cancelled"):
                    self.db.update("job_tracks", track["id"], {
                        "state": "missing", "detail": "Retrying", "query_index": 0, "candidates": [],
                        "cand_index": 0, "attempts": 0, "download_id": None})
            # During review, searching again is part of the analysis: still nothing is downloaded.  A cancelled
            # review job is restarted as a new analysis, so it is reviewed and confirmed again before downloading.
            again = job["status"] in PRE_DOWNLOAD or (job["status"] == "cancelled" and (job.get("meta") or {}).get("review"))
            self.db.update("jobs", job_id, {"status": ANALYZING if again else "running"})
        elif action == "delete":
            if job["status"] not in ("cancelled", "completed"):
                raise ValueError("Cancel the job before removing it")
            self.db.execute("DELETE FROM job_tracks WHERE job_id = ?", (job_id,))
            self.db.execute("DELETE FROM jobs WHERE id = ?", (job_id,))
        else:
            raise ValueError(f"Action '{action}' not possible for a {job['status']} job")
        return {}

    def _to_follow_up(self, job, tracks, detail):
        review_id = followup.move_songs(self.db, job, tracks, detail)
        log("Playlist job %s: %d song(s) moved to the follow-up review %s", job["id"], len(tracks), review_id,
            to_nicotine=True)
        return review_id

    def _cancel(self, job):
        """Stop everything of a job.  Returns what is still active: the app reports a cancel only when it is complete.

        Idempotent: the app asks again after a lost reply, or until nothing is active any more.  All of the job's
        searches and transfers end here; only a file that is just being checked or moved can't be interrupted.
        """
        for track in self.db.job_tracks(job["id"]):
            if track["state"] in TERMINAL:
                continue
            if track.get("search_token"):
                self.searches.stop_main_thread(track["search_token"])      # late results are dropped from now on
            self.db.update("job_tracks", track["id"], {"state": "cancelled", "detail": "Job cancelled",
                                                       "search_token": None})
        for record in self.db.job_downloads(job["id"], dl.ACTIVE):
            self.downloads.cancel(record["id"])
        if job["status"] != "cancelled":
            self.db.update("jobs", job["id"], {"status": "cancelled"})
            log("Playlist job %s cancelled", job["id"])
        self._stop_probe()          # another playlist that still waits starts its own
        downloading = len(self.db.job_downloads(job["id"], dl.ACTIVE))
        return {"downloading": downloading, "complete": downloading == 0}

    def track_action(self, job_id, track_id, action, candidate=None):
        """The user's decision on one track.

        "download" (anyway) and "have" (mark as in library) work in every job.
        In a job under review also: "choose" (*candidate*: index into the
        track's candidate pool), "skip" (leave it out) and "include" (take it
        back).  Nothing here starts a download in a job under review.
        """
        job = self.db.get_job(job_id)
        track = self.db.get_track(track_id)
        if job is None or track is None or track["job_id"] != job_id:
            raise KeyError("No such track")
        meta = dict(track.get("meta") or {})
        in_review = job["status"] in PRE_DOWNLOAD
        if action == "download" and track["state"] in ("possible", "existing", "skipped", "not_found", "not_checked",
                                                          "failed"):
            meta["force"] = True
            meta.pop("pick", None)
            meta.pop("review_skipped", None)
            self.db.update("job_tracks", track_id, {
                "state": "missing", "meta": meta, "detail": "Download requested", "query_index": 0,
                "candidates": [], "cand_index": 0, "attempts": 0, "download_id": None})
            if in_review:
                self.db.update("jobs", job_id, {"status": ANALYZING})   # search for it, then review again
            elif job["status"] in ("completed", "paused"):
                self.db.update("jobs", job_id, {"status": "running"})
        elif action == "have" and track["state"] in ("new", "possible", "missing", "not_found", "not_checked", "failed",
                                                          "ready"):
            meta["force"] = False
            self.db.update("job_tracks", track_id, {"state": "existing", "meta": meta,
                                                    "detail": "Marked as in library"})
        elif action == "choose" and in_review and track["state"] == "ready":
            pool = meta.get("pool") or []
            try:
                chosen = pool[int(candidate)]
            except (TypeError, ValueError, IndexError):
                raise ValueError("No such candidate") from None
            if not audio.within_ceiling(chosen.get("quality"), (job.get("meta") or {}).get("ceiling")):
                raise ValueError("That candidate is above the quality limit chosen for this playlist")
            meta["pick"] = {"user": chosen["user"], "path": chosen["path"]}
            self._update_candidates(track, meta, job)
        elif action == "skip" and in_review and track["state"] in ("ready", "not_found", "not_checked", "failed",
                                                                      "missing", "new"):
            meta["review_skipped"] = {"state": track["state"] if track["state"] != "new" else "missing"}
            self.db.update("job_tracks", track_id, {"state": "skipped", "meta": meta,
                                                    "detail": "Left out in review"})
        elif action == "include" and in_review and track["state"] == "skipped":
            previous = (meta.pop("review_skipped", None) or {}).get("state")
            if previous == "ready" and meta.get("pool"):
                self._update_candidates(track, meta, job, state="ready")
            elif previous in ("not_found", "not_checked", "failed"):
                self.db.update("job_tracks", track_id, {
                    "state": previous, "meta": meta, "detail": "Not checked" if previous == "not_checked" else "Not found"})
            else:
                # Deselected when the playlist was loaded, or skipped before it was analysed
                self.db.update("job_tracks", track_id, {"state": "new", "meta": meta, "detail": None,
                                                        "query_index": 0, "candidates": [], "cand_index": 0})
                self.db.update("jobs", job_id, {"status": ANALYZING})
        else:
            raise ValueError(f"Action '{action}' not possible for a {track['state']} track"
                             + ("" if in_review or action in ("download", "have") else " outside review"))
        return True

    def set_quality(self, job_id, ceiling):
        """Quality ceiling for a job under review: the best candidate at or below it is chosen per track."""
        if ceiling not in audio.QUALITY_CEILINGS:
            raise ValueError("Unknown quality level")
        job = self.db.get_job(job_id)
        if job is None:
            raise KeyError("No such job")
        if job["status"] not in PRE_DOWNLOAD:
            raise ValueError("The quality can only be changed before downloading starts")
        meta = dict(job.get("meta") or {})
        meta["ceiling"] = ceiling
        self.db.update("jobs", job_id, {"meta": meta})
        job["meta"] = meta
        for track in self.db.job_tracks(job_id):
            if track["state"] == "ready":
                track_meta = dict(track.get("meta") or {})
                pick = track_meta.get("pick")
                if pick and not any(c["user"] == pick["user"] and c["path"] == pick["path"]
                                    and audio.within_ceiling(c.get("quality"), ceiling)
                                    for c in track_meta.get("pool") or []):
                    track_meta.pop("pick")          # the user's pick is above the new ceiling
                self._update_candidates(track, track_meta, job)
        return True

    def _update_candidates(self, track, meta, job, state=None):
        settings = self._get_settings()
        candidates = arrange_candidates(meta.get("pool") or [], (job.get("meta") or {}).get("ceiling"),
                                        meta.get("pick"), int(settings["max_candidates"]))
        values = {"meta": meta, "candidates": candidates, "cand_index": 0,
                  "detail": (f"{len(candidates)} candidate(s); chosen: {candidates[0]['label']}" if candidates
                             else "No source at or below the chosen quality")}
        if state:
            values["state"] = state
        self.db.update("job_tracks", track["id"], values)

    def arrived_since_analysis(self, job_id):
        """Ids of tracks to download that are now in the library (e.g. via another playlist).

        Read-only and safe on any thread: the API runs it before ``confirm()`` so
        that Nicotine+'s main thread doesn't spend time on library checks.
        """
        settings = self._get_settings()
        return {row["id"] for row in self.db.job_track_states(job_id) if row["state"] == "ready"
                for track in [self.db.get_track(row["id"])]
                if not (track.get("meta") or {}).get("force")
                and self.library.match(self._wanted(track), settings["duration_tolerance_s"])["status"] != "missing"}

    def confirm(self, job_id, accept_incomplete=False, arrived=None):
        """The user's "Download": re-check library and space, then let the job download.

        Raises ValueError (nothing changes except tracks that arrived in the
        library meanwhile) if the downloads would break the free-space reserve,
        or if the playlist import was incomplete and the user has not explicitly
        accepted that (*accept_incomplete*).
        """
        job = self.db.get_job(job_id)
        if job is None:
            raise KeyError("No such job")
        if job["status"] != REVIEW:
            raise ValueError("Analysis is still running" if job["status"] == ANALYZING
                             else f"This playlist is {job['status']}, not waiting for confirmation")
        report = (job.get("meta") or {}).get("import")
        if report is not None and not report.get("complete") and not accept_incomplete:
            raise ValueError(incomplete_message(report) + " Retrieve the missing tracks first, or confirm that you "
                             "want to download from the incomplete playlist.")
        settings = self._get_settings()
        if arrived is None:
            arrived = self.arrived_since_analysis(job_id)
        for track in self.db.job_tracks(job_id):
            if track["state"] != "ready":
                continue
            if track["id"] in arrived and not (track.get("meta") or {}).get("force"):
                # Arrived in the library since the analysis (e.g. via another playlist)?  Checked again here, so
                # a track is only taken out of the downloads while it really is in the library.
                if self.library.match(self._wanted(track), settings["duration_tolerance_s"])["status"] != "missing":
                    self._match(track, settings)
                    continue
            if not track.get("candidates"):
                self.db.update("job_tracks", track["id"], {"state": "not_found",
                                                           "detail": "No source at or below the chosen quality"})
        plan = self.plan(job_id, include_tracks=False)
        if not plan["space"]["ok"]:
            raise ValueError(" ".join(plan["space"]["problems"]))
        meta = dict(job.get("meta") or {})
        meta.update(confirmed=time.time(), confirmed_bytes=plan["size"]["total"],
                    confirmed_max_bytes=plan["size"]["max_total"])
        if report is not None and not report.get("complete"):
            meta["accepted_incomplete_import"] = {"at": time.time(), "message": incomplete_message(report)}
        self.db.update("jobs", job_id, {"status": "running", "meta": meta})
        log("Playlist job %s confirmed: %d track(s), about %.1f GB", job_id, plan["counts"]["download"],
            plan["size"]["total"] / 1024 ** 3, to_nicotine=True)
        return plan

    # Engine (main thread) #

    def tick(self):
        running = [job for job in self.db.jobs() if job["status"] in ("running", ANALYZING)]
        if not running:
            self._stop_probe()
            if self.health.outage:
                self.health.reset()     # nothing waits for the end of the outage; the next playlist finds out itself
            self.message = None
            return

        if self.library.state not in ("ready", "error"):
            if self.library.state == "idle":
                self.library.scan_async()
            self.message = "Waiting for library index"
            return
        self.message = self.health.message()

        settings = self._get_settings()
        # Light rows only (states): loading every track's candidates each second would keep Nicotine+'s main
        # thread busy during a long analysis.  Full rows are read for the few tracks that need work.
        all_states = {job["id"]: self.db.job_track_states(job["id"]) for job in running}
        downloading = sum(1 for rows in all_states.values() for row in rows if row["state"] == "downloading")
        searching = sum(1 for rows in all_states.values() for row in rows if row["state"] == "searching")
        if self._probe is not None and not self._check_probe(settings):
            searching += 1

        match_until = time.monotonic() + MATCH_BUDGET_S
        for job in running:
            for row in all_states[job["id"]]:
                state = row["state"]
                if state == "new":
                    # In small batches, so Nicotine+ stays responsive while a long playlist is checked
                    if time.monotonic() < match_until:
                        guard(self._match, "match track")(self.db.get_track(row["id"]), settings)
                elif state == "searching":
                    if guard(self._check_search, "check search")(self.db.get_track(row["id"]), settings):
                        searching -= 1
                elif state == "downloading":
                    if guard(self._check_download, "check download")(self.db.get_track(row["id"]), settings):
                        downloading -= 1

            # States after the work above.  Starting a download or search below only moves a track between
            # unfinished states, so these stay valid for the completion check.
            rows = self.db.job_track_states(job["id"])

            # A job that is being analysed never downloads: it waits for the user's confirmation
            for row in rows if job["status"] == "running" else ():
                if row["state"] == "ready" and downloading < settings["max_parallel_downloads"]:
                    if guard(self._start_download, "start download")(self.db.get_track(row["id"]), settings):
                        downloading += 1

            now = time.time()
            undecided = [row for row in rows if row["state"] == "not_checked" and row["id"] in self.health.songs]
            if searching == 0 and now - self._last_auto_search >= settings["search_interval_s"] \
                    and not self.health.paused:
                if guard(self._search_next, "start search")(rows, undecided):
                    searching += 1
                    self._last_auto_search = now

            states = [row["state"] for row in rows]
            if undecided:
                if self.health.outage or any(state in UNANALYZED for state in states):
                    continue            # not finished: whether these songs are missing depends on the next searches
                self._mark_not_found([self.db.get_track(row["id"]) for row in undecided])
            if job["status"] == ANALYZING:
                if not any(state in UNANALYZED for state in states):
                    meta = dict(job.get("meta") or {})
                    meta["analysis_finished"] = time.time()
                    self.db.update("jobs", job["id"], {"status": REVIEW, "meta": meta})
                    log("Playlist job %s analysed; waiting for confirmation", job["id"], to_nicotine=True)
            elif all(state in TERMINAL for state in states):
                self.db.update("jobs", job["id"], {"status": "completed"})
                log("Playlist job %s completed", job["id"], to_nicotine=True)

    def _wanted(self, track):
        meta = track.get("meta") or {}
        return {"title": track["title"], "artists": track["artists"] or [], "album": track.get("album"),
                "duration_ms": track.get("duration_ms"), "isrc": meta.get("isrc"),
                "track_number": meta.get("track_number")}

    def _in_flight(self):
        """Identities of recordings currently being searched for or downloaded."""
        busy = set()
        for job in self.db.jobs():
            if job["status"] in ("running", "paused"):
                states = IN_FLIGHT
            elif job["status"] in PRE_DOWNLOAD:
                states = {"searching"}      # a track waiting for review doesn't hold up other playlists
            else:
                continue
            for row in self.db.job_track_states(job["id"]):
                if row["state"] in states:
                    busy.add(_identity(row))
        for record in list(getattr(self.downloads, "active", {}).values()):
            meta = record.get("meta") or {}
            if record.get("origin") == "manual" and meta.get("title"):
                busy.add(track_identity(meta["title"], [meta["artist"]] if meta.get("artist") else []))
        return busy

    def _match(self, track, settings):
        """Check the library (all drives). Returns the new state."""
        result = self.library.match(self._wanted(track), settings["duration_tolerance_s"])
        entry = result["entry"]
        meta = dict(track.get("meta") or {})
        if entry is not None:
            meta["match"] = {"status": result["status"], "location": entry["location"], "path": entry["path"],
                             "title": entry["title"], "artist": entry["artist"], "album": entry["album"],
                             "confidence": result["confidence"], "reasons": result["reasons"],
                             "online": entry["online"]}
        else:
            meta.pop("match", None)

        if result["status"] == "existing":
            self.db.update("job_tracks", track["id"], {
                "state": "existing", "match_path": entry["path"], "meta": meta,
                "detail": f"Already in library · {entry['location']}"})
        elif result["status"] == "possible":
            self.db.update("job_tracks", track["id"], {
                "state": "possible", "match_path": entry["path"], "meta": meta,
                "detail": f"Possible match · {entry['location']}: {'; '.join(result['reasons'])}"})
        else:
            self.db.update("job_tracks", track["id"], {"state": "missing", "meta": meta, "match_path": None,
                                                       "detail": track.get("detail") if track["state"] == "missing"
                                                       else "Not in library"})
        return result["status"]

    # Searching #

    def _search_next(self, rows, undecided):
        """Start the next search a job needs.  Returns whether one was started."""
        busy = self._in_flight()
        pending = [row for row in rows if row["state"] == "missing" and _identity(row) not in busy]
        if self.health.outage and (pending or undecided):
            if self.health.known_good:
                self._probe = self.searches.start(self.health.known_good, purpose="auto").token
                self._probe_started = time.time()
                return True
            pending = pending or undecided        # no search ever worked: any song has to do as the probe
        return bool(pending) and self._start_search(self.db.get_track(pending[0]["id"]))

    def _check_probe(self, settings):
        """Returns True when the probe has ended."""
        session = self.searches.get(self._probe)
        if session is not None and not session.responses \
                and time.time() - self._probe_started < settings["search_wait_s"]:
            return False
        self._stop_probe()
        if session is not None and not session.responses:
            self._nothing_received()
        return True

    def _stop_probe(self):
        if self._probe is not None:
            self.searches.stop_main_thread(self._probe)
            self._probe = None

    def _start_search(self, track):
        if not (track.get("meta") or {}).get("force"):
            # Another playlist or download may have brought it in meanwhile
            if self._match(track, self._get_settings()) != "missing":
                return False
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
            self.db.update("job_tracks", track["id"], {"state": "missing", "search_token": None,
                                                       "detail": "Search lost; retrying"})
            return True
        if elapsed < settings["search_wait_s"]:
            return False

        pool = self._rank(track, session.results, settings)
        self.searches.stop_main_thread(token)
        queries = track_queries(self._wanted(track))
        next_query = (track.get("query_index") or 0) + 1
        job = self.db.get_job(track["job_id"]) or {}
        meta = dict(track.get("meta") or {})
        meta.pop("pick", None)
        meta["pool"] = pool
        candidates = arrange_candidates(pool, (job.get("meta") or {}).get("ceiling"), None,
                                        int(settings["max_candidates"]))

        if candidates:
            self.db.update("job_tracks", track["id"], {
                "state": "ready", "candidates": candidates, "cand_index": 0, "search_token": None, "meta": meta,
                "detail": f"{len(candidates)} candidate(s); best: {candidates[0]['label']}"})
        elif pool:
            # Found, but only above the quality limit chosen for this playlist
            self.db.update("job_tracks", track["id"], {
                "state": "ready", "candidates": [], "cand_index": 0, "search_token": None, "meta": meta,
                "detail": "No source at or below the chosen quality"})
        elif next_query < len(queries):
            self.db.update("job_tracks", track["id"], {
                "state": "missing", "query_index": next_query, "search_token": None,
                "detail": f"No suitable results ({len(session.results)} total); trying another search"})
        elif session.responses:
            self.db.update("job_tracks", track["id"], {
                "state": "not_found", "search_token": None,
                "detail": f"No suitable results ({len(session.results)} total)"})
        else:
            # Decided by the next searches: see _soulseek_answered() and _nothing_received()
            self.db.update("job_tracks", track["id"], {
                "state": "not_checked", "search_token": None, "detail": "No results at all so far"})
        if not session.responses:
            self._nothing_received(track["id"])
        return True

    def _soulseek_answered(self, query):
        """Any response from Soulseek (called for each one): the songs searched just before can be decided."""
        songs, outage = self.health.answered(query)
        if not songs and not outage:
            return
        tracks = [track for track in self._tracks_in(songs, ("running", ANALYZING)) if track["state"] == "not_checked"]
        if outage:
            # Their searches said nothing.  One more each: a song nobody shares must not start this over for ever.
            again = [track for track in tracks if not (track.get("meta") or {}).get("searched_again")]
            self._search_again(again, "Searching again: Soulseek delivered no results before", searched_again=True)
            tracks = [track for track in tracks if track not in again]
            log("Soulseek search results are arriving again; searching resumed", to_nicotine=True)
            self.message = None
        self._mark_not_found(tracks)

    def _nothing_received(self, track_id=None):
        """A search ended without any response at all, not even a filtered one."""
        verdict = self.health.nothing(track_id)
        if verdict is None:
            return
        # Nothing of this run says anything about the songs, also not about those of a finished analysis
        for track in self._tracks_in(self.health.songs, ("running", ANALYZING, REVIEW)):
            if track["state"] in ("missing", "not_found", "not_checked"):
                self._not_checked(track)
        if verdict == PAUSE:
            log("%s", self.health.message(), to_nicotine=True)
        elif verdict == STOP:
            stopped = 0
            for job in self.db.jobs():
                if job["status"] in ("running", ANALYZING):
                    for row in self.db.job_track_states(job["id"]):
                        if row["state"] == "missing":
                            self._not_checked(row)
                            stopped += 1
            log("Soulseek still delivers no search results after %d searches and the last pause; searching stopped. "
                "%d more song(s) were not checked", self.health.empty, stopped, to_nicotine=True)
            self.health.reset()
        self.message = self.health.message()

    def _tracks_in(self, track_ids, job_states):
        tracks = [track for track in map(self.db.get_track, track_ids) if track is not None]
        jobs = {job_id: self.db.get_job(job_id) or {} for job_id in {track["job_id"] for track in tracks}}
        return [track for track in tracks if jobs[track["job_id"]].get("status") in job_states]

    def _not_checked(self, track):
        self.db.update("job_tracks", track["id"], {"state": "not_checked", "query_index": 0, "search_token": None,
                                                   "detail": "Not checked: Soulseek delivered no search results"})

    def _mark_not_found(self, tracks):
        for track in tracks:
            self.db.update("job_tracks", track["id"], {
                "state": "not_found", "detail": "No results" + (
                    " (also on a second search)" if (track.get("meta") or {}).get("searched_again") else "")})

    def _search_again(self, tracks, detail, searched_again=False):
        for track in tracks:
            meta = dict(track.get("meta") or {}, searched_again=searched_again)
            self.db.update("job_tracks", track["id"], {"state": "missing", "query_index": 0, "meta": meta,
                                                       "detail": detail})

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
        per_kind = {}
        candidates = []
        limit = int(settings["max_candidates"])
        for score, result, reasons in scored:
            if per_user.get(result["user"], 0) >= MAX_PER_USER:
                continue
            kind = result["quality"].get("kind")
            # The best `limit` overall (as always), plus the best few of every other quality level, so a
            # quality ceiling chosen in review has candidates without searching again
            if len(candidates) >= limit and per_kind.get(kind, 0) >= TIER_KEEP:
                continue
            per_user[result["user"]] = per_user.get(result["user"], 0) + 1
            per_kind[kind] = per_kind.get(kind, 0) + 1
            candidates.append({
                "user": result["user"], "path": result["path"], "size": result["size"], "attrs": result["attrs"],
                "quality": result["quality"], "label": result["quality"]["label"], "score": round(score, 1),
                "reasons": reasons, "free_slot": result["free_slot"], "queue": result["queue"],
            })
            if len(candidates) >= limit + TIER_KEEP * len(audio.QUALITY_RANK):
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

    # Pre-download review #

    def track_candidates(self, job_id, track_id):
        """Every candidate source of one track under review (the review screen asks per selected track)."""
        job = self.db.get_job(job_id)
        track = self.db.get_track(track_id)
        if job is None or track is None or track["job_id"] != job_id:
            raise KeyError("No such track")
        ceiling = (job.get("meta") or {}).get("ceiling") or "best"
        pool = (track.get("meta") or {}).get("pool") or [] if track["state"] == "ready" else []
        candidates = track.get("candidates") or []
        chosen = None
        if candidates:
            chosen = next((i for i, cand in enumerate(pool) if cand["user"] == candidates[0]["user"]
                           and cand["path"] == candidates[0]["path"]), None)
        return {"track_id": track_id, "chosen": chosen,
                "pool": [_candidate_view(cand, index, track.get("duration_ms"), ceiling)
                         for index, cand in enumerate(pool)]}

    def plan(self, job_id, include_tracks=True):
        """Everything the review screen shows: progress, track breakdown, download size and free space.

        Read-only.  Sizes are *exact* when the source reported the file size,
        otherwise estimated from length and format.  ``max_total`` assumes the
        largest of each track's fallback sources; the space check uses it, so
        a fallback can never break the reserve.
        """
        job = self.db.get_job(job_id)
        if job is None:
            raise KeyError("No such job")
        settings = self._get_settings()
        ceiling = (job.get("meta") or {}).get("ceiling") or "best"
        tracks = self.db.job_tracks(job_id)
        counts = {"total": len(tracks), "available": 0, "download": 0, "not_found": 0, "not_checked": 0, "possible": 0,
                  "skipped": 0, "pending": 0, "downloading": 0, "downloaded": 0, "other": 0}
        size = {"exact": 0, "estimated": 0, "total": 0, "max_total": 0, "exact_tracks": 0, "estimated_tracks": 0,
                "unknown_tracks": 0}
        per_track_max = []
        items = []
        searching = None
        for track in tracks:
            state = track["state"]
            meta = track.get("meta") or {}
            chosen = None
            if state == "existing":
                category = "available"
            elif state == "possible":
                category = "possible"
            elif state == "ready" and track.get("candidates"):
                category = "download"
            elif state in ("not_found", "failed") or state == "ready":
                category = "not_found"
            elif state == "not_checked":
                category = "not_checked"
            elif state == "skipped":
                category = "skipped"
            elif state in UNANALYZED:
                category = "pending"
                if state == "searching":
                    searching = track.get("detail")
            else:                            # after the confirmation
                category = {"downloading": "downloading", "done": "downloaded"}.get(state, "other")
            counts[category] += 1

            if category == "download":
                candidates = track["candidates"]
                chosen = _candidate_view(candidates[0], None, track.get("duration_ms"), ceiling)
                if chosen["size"] is None:
                    size["unknown_tracks"] += 1
                else:
                    size["exact" if chosen["exact"] else "estimated"] += chosen["size"]
                    size["exact_tracks" if chosen["exact"] else "estimated_tracks"] += 1
                largest = _largest(track)
                size["max_total"] += largest
                per_track_max.append(largest)

            if include_tracks:
                pool = meta.get("pool") or []
                item = {key: track.get(key) for key in ("id", "idx", "title", "artists", "album", "duration_ms",
                                                         "state", "detail", "match_path")}
                item.update(category=category, match=meta.get("match"), chosen=chosen, forced=bool(meta.get("force")))
                if chosen is not None:
                    first = track["candidates"][0]
                    chosen["index"] = next((i for i, cand in enumerate(pool) if cand["user"] == first["user"]
                                            and cand["path"] == first["path"]), None)
                    item["max_size"] = per_track_max[-1]
                # The candidate list itself comes from track_candidates() (it would make this reply megabytes
                # long for big playlists); here only how many there are
                item["pool_size"] = len(pool) if state == "ready" else 0
                item["position"] = meta.get("position")
                item["duplicate_of"] = meta.get("duplicate_of")
                items.append(item)

        size["total"] = size["exact"] + size["estimated"]
        # Songs other confirmed playlists still have to download: promised, but not yet known to the space guard
        promised = sum(_largest(track) for track in self.db.waiting_to_download(except_job=job_id))
        parallel = max(1, int(settings["max_parallel_downloads"]))
        in_flight = sum(sorted(per_track_max, reverse=True)[:parallel])
        analysed = counts["total"] - counts["pending"]
        per_search = float(settings["search_wait_s"]) + float(settings["search_interval_s"])
        result = {
            "job": self.public_job(job), "ceiling": ceiling, "counts": counts, "size": size,
            "import": (job.get("meta") or {}).get("import"),
            "space": self.downloads.plan_space(size["max_total"], in_flight, promised),
            "progress": {"analysed": analysed, "total": counts["total"], "searching": searching,
                         "eta_s": round(counts["pending"] * per_search) if job["status"] == ANALYZING else 0,
                         "message": self.message if job["status"] == ANALYZING else None},
        }
        if include_tracks:
            result["tracks"] = items
        return result

    # Queries #

    @staticmethod
    def summarize(tracks):
        counts = {"total": len(tracks), "existing": 0, "possible": 0, "skipped": 0, "missing": 0, "searching": 0,
                  "downloading": 0, "completed": 0, "failed": 0, "pending": 0, "cancelled": 0, "not_checked": 0}
        for track in tracks:
            state = track["state"]
            if state == "existing":
                counts["existing"] += 1
            elif state == "possible":
                counts["possible"] += 1
            elif state == "skipped":
                counts["skipped"] += 1
            elif state == "done":
                counts["completed"] += 1
            elif state in ("failed", "not_found"):
                counts["failed"] += 1
            elif state in ("cancelled", "not_checked"):
                counts[state] += 1
            elif state == "searching":
                counts["searching"] += 1
            elif state == "downloading":
                counts["downloading"] += 1
            else:
                counts["pending"] += 1
        counts["missing"] = counts["total"] - counts["existing"] - counts["possible"] - counts["skipped"]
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


def incomplete_message(report):
    """Why a playlist import is incomplete, in one sentence."""
    retrieved = report.get("retrieved")
    if report.get("reported_total") is not None:
        text = f"Only {retrieved} of the playlist's {report['reported_total']} tracks were imported."
    elif report.get("at_least"):
        text = f"Only {retrieved} tracks were imported; the playlist has at least {report['at_least']}."
    else:
        text = "The playlist import is incomplete."
    return text
