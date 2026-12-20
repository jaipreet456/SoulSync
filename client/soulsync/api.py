"""HTTP client for the SoulSync Bridge API (stdlib only)."""

import json
import urllib.error
import urllib.parse
import urllib.request

# The bridge API this app was written for (server: ssbridge.api.API_VERSION)
API_VERSION = 4


class ApiError(Exception):

    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message

    def __str__(self):
        return self.message


class BridgeApi:

    def __init__(self, base_url, token, timeout=20):
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.timeout = timeout

    # Transport #

    def request(self, method, path, body=None, query=None, timeout=None, auth=True):
        url = self.base_url + path
        if query:
            url += "?" + urllib.parse.urlencode({key: value for key, value in query.items() if value is not None})
        data = json.dumps(body).encode("utf-8") if body is not None else None
        request = urllib.request.Request(url, data=data, method=method)
        request.add_header("Accept", "application/json")
        if data is not None:
            request.add_header("Content-Type", "application/json")
        if auth and self.token:
            request.add_header("Authorization", f"Bearer {self.token}")
        try:
            with urllib.request.urlopen(request, timeout=timeout or self.timeout) as response:
                payload = response.read()
                return json.loads(payload) if payload else {}
        except urllib.error.HTTPError as error:
            try:
                message = json.loads(error.read()).get("error") or error.reason
            except ValueError:
                message = str(error.reason)
            raise ApiError(error.code, message) from None
        except urllib.error.URLError as error:
            raise ApiError(0, f"Cannot reach SoulSync Bridge: {error.reason}") from None
        except (TimeoutError, OSError) as error:
            raise ApiError(0, f"Connection problem: {error}") from None

    def get(self, path, **query):
        return self.request("GET", path, query=query or None)

    def post(self, path, body=None):
        return self.request("POST", path, body=body if body is not None else {})

    def put(self, path, body):
        return self.request("PUT", path, body=body)

    def delete(self, path):
        return self.request("DELETE", path)

    # Endpoints #

    def ping(self):
        return self.request("GET", "/api/ping", auth=False, timeout=5)

    def status(self):
        return self.get("/api/status")

    def settings(self):
        return self.get("/api/settings")

    def update_settings(self, changes):
        return self.put("/api/settings", {"settings": changes})

    def start_search(self, query):
        return self.post("/api/search", {"query": query})

    def search_results(self, search_id, since=0):
        return self.get(f"/api/search/{search_id}", since=since)

    def stop_search(self, search_id):
        return self.delete(f"/api/search/{search_id}")

    def downloads(self, statuses=None, limit=1000):
        return self.get("/api/downloads", status=",".join(statuses) if statuses else None, limit=limit)

    def create_downloads(self, items):
        return self.post("/api/downloads", {"items": items})

    def download_action(self, action, ids):
        return self.post("/api/downloads/action", {"action": action, "ids": list(ids)})

    def nicotine_downloads(self):
        return self.get("/api/nicotine/downloads")

    def library_stats(self):
        return self.get("/api/library/stats")

    def library_artists(self, location=None):
        return self.get("/api/library/artists", location=location)

    def library_albums(self, artist=None, location=None):
        return self.get("/api/library/albums", artist=artist, location=location)

    def library_tracks(self, artist=None, album=None, query=None, location=None, limit=5000):
        return self.get("/api/library/tracks", artist=artist, album=album, q=query, location=location, limit=limit)

    def library_track(self, track_id):
        return self.get(f"/api/library/track/{int(track_id)}")

    def library_rescan(self, root=None, accept=False):
        return self.post("/api/library/rescan", {"root": root, "accept": bool(accept)})

    def library_match(self, tracks):
        return self.post("/api/library/match", {"tracks": tracks})

    def jobs(self):
        return self.get("/api/jobs")

    def create_job(self, name, source_url, tracks, meta=None, review=False):
        """With *review* the server only analyses the playlist; nothing is downloaded until job_confirm()."""
        return self.post("/api/jobs", {"name": name, "source_url": source_url, "tracks": tracks,
                                       "meta": meta or {}, "review": bool(review)})

    def job(self, job_id):
        return self.get(f"/api/jobs/{job_id}")

    def job_action(self, job_id, action):
        return self.post(f"/api/jobs/{job_id}/action", {"action": action})

    def job_track_action(self, job_id, track_id, action, candidate=None):
        body = {"action": action}
        if candidate is not None:
            body["candidate"] = candidate
        return self.post(f"/api/jobs/{job_id}/tracks/{track_id}/action", body)

    def job_review(self, job_id):
        return self.get(f"/api/jobs/{job_id}/review")

    def job_quality(self, job_id, ceiling):
        return self.post(f"/api/jobs/{job_id}/quality", {"ceiling": ceiling})

    def job_confirm(self, job_id, accept_incomplete=False):
        """*accept_incomplete*: the user explicitly accepted downloading from an incompletely imported playlist."""
        return self.post(f"/api/jobs/{job_id}/confirm", {"accept_incomplete": bool(accept_incomplete)})

    def job_add_tracks(self, job_id, tracks, import_report=None):
        return self.request("POST", f"/api/jobs/{job_id}/tracks", body={"tracks": tracks, "import": import_report},
                            timeout=60)

    def job_track_candidates(self, job_id, track_id):
        return self.get(f"/api/jobs/{job_id}/tracks/{track_id}/candidates")

    def logs(self, lines=200):
        return self.get("/api/logs", lines=lines)

    def reload_bridge(self):
        return self.post("/api/admin/reload")
