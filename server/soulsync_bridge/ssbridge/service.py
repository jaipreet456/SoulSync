"""Wires the bridge together and defines the API routes."""

import os
import secrets
import threading
import time
from collections import deque

from . import __version__
from . import verify
from .api import API_VERSION, ApiError, ApiServer, Router
from .db import Database
from .downloads import DownloadManager
from .jobs import PlaylistEngine
from .library import SOURCE_LIBRARY, SOURCE_SOULSYNC, LibraryIndex
from .paths import SafeRoot, free_bytes, validate_destination_root
from .searches import SearchManager
from .settings import READ_ONLY_VIA_API, Settings, SettingsError
from .util import MainThreadCaller, guard, log, log_exception, setup_logging


def default_data_dir():
    base = os.environ.get("XDG_DATA_HOME") or os.path.join(os.path.expanduser("~"), ".local", "share")
    return os.path.join(base, "soulsync")


def load_or_create_token(data_dir):
    path = os.path.join(data_dir, "token")
    if os.path.exists(path):
        with open(path, encoding="utf-8") as file_handle:
            token = file_handle.read().strip()
        if len(token) >= 32:
            return token
    token = secrets.token_urlsafe(32)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as file_handle:
        file_handle.write(token + "\n")
    return token


class Service:

    def __init__(self, core, events, plugin_name="soulsync_bridge", nicotine_log=None, data_dir=None,
                 adapter=None, start_api=True):
        self.core = core
        self.events = events
        self.plugin_name = plugin_name
        self.data_dir = data_dir or default_data_dir()
        os.makedirs(self.data_dir, mode=0o700, exist_ok=True)
        setup_logging(self.data_dir, nicotine_log)

        self.settings = Settings(self.data_dir)
        self.token = load_or_create_token(self.data_dir)
        self.main = MainThreadCaller(events.invoke_main_thread if events is not None else None)
        self.db = Database(self.data_dir)

        if adapter is None:
            from .nicotine import NicotineAdapter  # pylint: disable=import-outside-toplevel
            adapter = NicotineAdapter(core, events)
        self.adapter = adapter

        get = self.settings.as_dict
        self.library = LibraryIndex(self.data_dir, get)
        self.searches = SearchManager(adapter, self.main.call, get)
        self.downloads = DownloadManager(self.db, adapter, get, self.library, self.main.call)
        self.engine = PlaylistEngine(self.db, self.searches, self.downloads, self.library, get)
        self._start_api = start_api
        self.api = None
        self._tick_id = None
        self._ticks = 0
        self.started_at = time.time()
        self.startup_problems = []

    # Lifecycle (main thread) #

    def _apply_nicotine_defaults(self):
        """First start: take library and destination folders from Nicotine+'s configuration."""
        settings = self.settings.as_dict()
        changes = {}
        if not settings["library_roots"]:
            roots = self.adapter.library_folders()
            if roots:
                changes["library_roots"] = roots
        if not settings["dest_root"]:
            download = self.adapter.download_folder()
            if download:
                changes["dest_root"] = os.path.join(download, "SoulSync-Test")
        if changes:
            try:
                self.settings.update(changes, from_api=False)
                log("Using folders from Nicotine+: library %s, destination %s",
                    self.settings.get("library_roots"), self.settings.get("dest_root"), to_nicotine=True)
            except SettingsError as error:
                log("Could not use Nicotine+'s folders: %s", error, to_nicotine=True)

    def start(self):
        self._apply_nicotine_defaults()
        settings = self.settings.as_dict()
        self.startup_problems = validate_destination_root(settings["dest_root"], settings["library_roots"])
        if not self.startup_problems:
            try:
                SafeRoot(settings["dest_root"]).ensure_root()
            except OSError as error:
                self.startup_problems.append(f"Cannot create destination folder: {error}")
        for problem in self.startup_problems:
            log("Destination problem: %s", problem, to_nicotine=True)

        self.adapter.connect(self.searches.on_result)
        self.downloads.start()
        self.library.scan_async()

        if self.events is not None:
            self._tick_id = self.events.schedule(1.0, guard(self.tick, "SoulSync tick"), repeat=True)

        if self._start_api:
            self.api = ApiServer(self.build_router(), self.token, port=settings["api_port"])
            self.api.start()

        log("SoulSync Bridge %s started (data: %s)", __version__, self.data_dir, to_nicotine=True)

    def stop(self):
        try:
            if self.api is not None:
                self.api.stop()
            if self._tick_id is not None and self.events is not None:
                self.events.cancel_scheduled(self._tick_id)
            self.adapter.disconnect()
            for summary in self.searches.list_sessions():
                self.searches.stop_main_thread(summary["id"])
            self.downloads.stop()
            self.db.close()
        except Exception:  # pylint: disable=broad-except
            log_exception("stopping SoulSync Bridge")
        log("SoulSync Bridge stopped")

    def tick(self):
        self._ticks += 1
        guard(self.downloads.tick, "downloads tick")()
        guard(self.engine.tick, "engine tick")()
        if self._ticks % 30 == 0:
            guard(self.searches.cleanup, "search cleanup")()

    def on_download_finished(self, user, virtual_path, real_path):
        self.downloads.on_download_finished(user, virtual_path, real_path)

    # Routes #

    def build_router(self):
        router = Router()
        r = router.add
        r("GET", "/api/ping", self.r_ping, auth=False)
        r("GET", "/api/status", self.r_status)
        r("GET", "/api/settings", self.r_settings)
        r("PUT", "/api/settings", self.r_settings_put)
        r("POST", "/api/search", self.r_search_start)
        r("GET", "/api/searches", self.r_search_list)
        r("GET", r"/api/search/(?P<id>\d+)", self.r_search_results)
        r("DELETE", r"/api/search/(?P<id>\d+)", self.r_search_stop)
        r("GET", "/api/downloads", self.r_downloads)
        r("POST", "/api/downloads", self.r_downloads_create)
        r("POST", "/api/downloads/action", self.r_downloads_action)
        r("GET", "/api/nicotine/downloads", self.r_nicotine_downloads)
        r("GET", "/api/library/stats", self.r_library_stats)
        r("GET", "/api/library/artists", self.r_library_artists)
        r("GET", "/api/library/tracks", self.r_library_tracks)
        r("POST", "/api/library/rescan", self.r_library_rescan)
        r("POST", "/api/library/match", self.r_library_match)
        r("GET", "/api/jobs", self.r_jobs)
        r("POST", "/api/jobs", self.r_jobs_create)
        r("GET", r"/api/jobs/(?P<id>\d+)", self.r_job)
        r("POST", r"/api/jobs/(?P<id>\d+)/action", self.r_job_action)
        r("GET", "/api/logs", self.r_logs)
        r("POST", "/api/admin/reload", self.r_reload)
        return router

    def r_ping(self, **_):
        return {"app": "soulsync-bridge", "api": API_VERSION, "version": __version__}

    def r_status(self, **_):
        settings = self.settings.as_dict()
        try:
            nicotine = self.main.call(self.adapter.status, timeout=5)
        except TimeoutError:
            nicotine = {"logged_in": None, "error": "Nicotine+ is busy"}
        try:
            from pynicotine import __version__ as nicotine_version  # pylint: disable=import-outside-toplevel
        except Exception:  # pylint: disable=broad-except
            nicotine_version = None
        try:
            free = free_bytes(settings["dest_root"])
        except OSError:
            free = None
        jobs = self.db.jobs(limit=50)
        return {
            "version": __version__,
            "api": API_VERSION,
            "nicotine_version": nicotine_version,
            "nicotine": nicotine,
            "uptime": round(time.time() - self.started_at),
            "dest_root": settings["dest_root"],
            "dest_problems": validate_destination_root(settings["dest_root"], settings["library_roots"]),
            "library_roots": settings["library_roots"],
            "space": {"free": free, "min_free": settings["min_free_gb"] * 1024 ** 3,
                      "reserved": self.downloads.space.get("reserved", 0),
                      "low": bool(free is not None and free < settings["min_free_gb"] * 1024 ** 3)},
            "downloads": self.downloads.counts(),
            "active_downloads": len(self.downloads.active),
            "library": {key: value for key, value in self.library.stats().items()},
            "jobs": {"running": sum(1 for job in jobs if job["status"] == "running"),
                     "paused": sum(1 for job in jobs if job["status"] == "paused"), "total": len(jobs)},
            "engine_message": self.engine.message,
            "verify_available": verify.available(),
        }

    def r_settings(self, **_):
        return {"settings": self.settings.as_dict(), "read_only": sorted(READ_ONLY_VIA_API)}

    def r_settings_put(self, body, **_):
        return {"settings": self.settings.update(body.get("settings", body))}

    def r_search_start(self, body, **_):
        session = self.searches.start(body.get("query", ""), purpose="manual")
        return session.summary()

    def r_search_list(self, **_):
        return {"searches": self.searches.list_sessions("manual")}

    def r_search_results(self, params, query, **_):
        result = self.searches.results(int(params["id"]), since=int(query.get("since", 0)),
                                       limit=min(5000, int(query.get("limit", 2000))))
        if result is None:
            raise ApiError(404, "Search not found or expired")
        return result

    def r_search_stop(self, params, **_):
        return {"stopped": self.searches.stop(int(params["id"]))}

    def r_downloads(self, query, **_):
        statuses = [s for s in query.get("status", "").split(",") if s] or None
        return {"downloads": self.downloads.list(statuses, limit=min(5000, int(query.get("limit", 1000)))),
                "space": self.downloads.space}

    def r_downloads_create(self, body, **_):
        items = body.get("items") or []
        if not isinstance(items, list) or not items:
            raise ApiError(400, "No files selected")
        if len(items) > 500:
            raise ApiError(400, "Too many files in one request (max 500)")

        def create_all():
            created, errors = [], []
            for item in items:
                try:
                    meta = {key: item.get(key) for key in ("artist", "album", "title", "track") if item.get(key)}
                    record = self.downloads.create(str(item["user"]), str(item["path"]), int(item.get("size") or 0),
                                                   item.get("attrs") or {}, "manual", meta=meta)
                    created.append(self.downloads.public(record))
                except (KeyError, ValueError, OSError) as error:
                    errors.append({"path": item.get("path"), "error": str(error)})
            return created, errors

        created, errors = self.main.call(create_all, timeout=30)
        return {"created": created, "errors": errors}

    def r_downloads_action(self, body, **_):
        action = body.get("action")
        ids = [int(i) for i in body.get("ids") or []]
        handlers = {"cancel": self.downloads.cancel, "pause": self.downloads.pause,
                    "resume": self.downloads.resume, "retry": self.downloads.retry,
                    "remove": self.downloads.remove}
        if action not in handlers:
            raise ApiError(400, f"Unknown action {action}")

        def run():
            results = {}
            for record_id in ids:
                try:
                    results[record_id] = bool(handlers[action](record_id))
                except (ValueError, OSError) as error:
                    results[record_id] = str(error)
            return results

        return {"results": self.main.call(run, timeout=30)}

    def r_nicotine_downloads(self, **_):
        return {"downloads": self.main.call(self.adapter.all_downloads, timeout=10)}

    def r_library_stats(self, **_):
        return self.library.stats()

    def r_library_artists(self, query, **_):
        return {"artists": self.library.artists(query.get("source", SOURCE_LIBRARY))}

    def r_library_tracks(self, query, **_):
        return {"tracks": self.library.tracks(query.get("source", SOURCE_LIBRARY), artist=query.get("artist"),
                                              query=query.get("q"), limit=min(20000, int(query.get("limit", 5000))))}

    def r_library_rescan(self, **_):
        return {"started": self.library.scan_async()}

    def r_library_match(self, body, **_):
        tracks = body.get("tracks") or []
        tolerance = self.settings["duration_tolerance_s"]
        results = []
        for index, track in enumerate(tracks):
            entry, confidence = self.library.match(track, tolerance)
            results.append({
                "index": index,
                "status": "existing" if entry else "missing",
                "source": entry["source"] if entry else None,
                "path": entry["path"] if entry else None,
                "confidence": confidence,
            })
        return {"results": results, "library_state": self.library.state}

    def r_jobs(self, **_):
        return {"jobs": [self.engine.public_job(job) for job in self.db.jobs()],
                "engine_message": self.engine.message}

    def r_jobs_create(self, body, **_):
        job_id = self.engine.create_job(body.get("name"), body.get("source_url"), body.get("tracks") or [],
                                        meta=body.get("meta") or {})
        return self.engine.public_job(self.db.get_job(job_id), include_tracks=True)

    def r_job(self, params, **_):
        job = self.db.get_job(int(params["id"]))
        if job is None:
            raise ApiError(404, "Job not found")
        return self.engine.public_job(job, include_tracks=True)

    def r_job_action(self, params, body, **_):
        try:
            self.main.call(self.engine.action, int(params["id"]), body.get("action"), timeout=30)
        except KeyError as error:
            raise ApiError(404, "Job not found") from error
        job = self.db.get_job(int(params["id"]))
        return self.engine.public_job(job) if job else {"deleted": True}

    def r_logs(self, query, **_):
        lines = min(2000, int(query.get("lines", 200)))
        path = os.path.join(self.data_dir, "bridge.log")
        try:
            with open(path, encoding="utf-8", errors="replace") as file_handle:
                tail = deque(file_handle, maxlen=lines)
        except OSError:
            tail = []
        return {"lines": [line.rstrip("\n") for line in tail]}

    def r_reload(self, **_):
        """Reload the plugin (picks up newly deployed code)."""
        handler = getattr(self.core, "pluginhandler", None)
        if handler is None or self.events is None:
            raise ApiError(400, "Reload not available")

        def do_reload():
            handler.reload_plugin(self.plugin_name)

        threading.Timer(0.5, lambda: self.events.invoke_main_thread(guard(do_reload, "plugin reload"))).start()
        return {"reloading": True}
