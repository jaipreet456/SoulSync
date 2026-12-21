"""HTTP client for the SoulSync Bridge API (stdlib only)."""

import json
import urllib.error
import urllib.parse
import urllib.request

# The bridge API this app was written for (server: ssbridge.api.API_VERSION)
API_VERSION = 4


# Bridge actions run on Nicotine+'s main thread and give up after 30 s there; the app waits a little longer, so
# a slow action is reported by the server (503) instead of the app giving up while the server still works on it.
ACTION_TIMEOUT = 45
MATCH_BATCH = 200          # tracks per library check request


class ApiError(Exception):
    """A failed request.

    ``kind`` tells what went wrong, so the app can react differently:

    * ``"http"``: the server answered with an error (``status`` is the HTTP code);
    * ``"timeout"``: no answer within the time limit.  The connection may be
      fine and the server may still finish the request;
    * ``"connection"``: the connection broke or could not be opened.
    """

    def __init__(self, status, message, kind=None):
        super().__init__(message)
        self.status = status
        self.message = message
        self.kind = kind or ("http" if status else "connection")

    @property
    def is_timeout(self):
        return self.kind == "timeout"

    @property
    def is_connection(self):
        return self.kind == "connection"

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
        limit = timeout or self.timeout
        try:
            with urllib.request.urlopen(request, timeout=limit) as response:
                payload = response.read()
                return json.loads(payload) if payload else {}
        except urllib.error.HTTPError as error:
            try:
                message = json.loads(error.read()).get("error") or error.reason
            except ValueError:
                message = str(error.reason)
            raise ApiError(error.code, message, "http") from None
        except urllib.error.URLError as error:
            if isinstance(error.reason, TimeoutError):
                raise _timeout(limit) from None
            raise ApiError(0, f"Cannot reach SoulSync Bridge: {error.reason}", "connection") from None
        except TimeoutError:
            raise _timeout(limit) from None
        except OSError as error:
            raise ApiError(0, f"The connection to the server was interrupted before it answered ({error})",
                           "connection") from None

    def get(self, path, **query):
        return self.request("GET", path, query=query or None)

    def post(self, path, body=None):
        return self.request("POST", path, body=body if body is not None else {})

    def put(self, path, body):
        return self.request("PUT", path, body=body)

    def delete(self, path):
        return self.request("DELETE", path)

    # Endpoints #

    def ping(self, timeout=5):
        return self.request("GET", "/api/ping", auth=False, timeout=timeout)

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
        return self.request("POST", "/api/downloads", body={"items": items}, timeout=ACTION_TIMEOUT)

    def download_action(self, action, ids):
        return self.request("POST", "/api/downloads/action", body={"action": action, "ids": list(ids)},
                            timeout=ACTION_TIMEOUT)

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

    def library_match(self, tracks, batch=MATCH_BATCH, timeout=60):
        """Which tracks are already in the library?  Sent in batches, so even a very long playlist never
        becomes one long request; ``index`` in the results refers to *tracks*."""
        results, state = [], None
        for start in range(0, len(tracks), batch):
            answer = self.request("POST", "/api/library/match", body={"tracks": tracks[start:start + batch]},
                                  timeout=timeout)
            for item in answer.get("results") or []:
                results.append(dict(item, index=item["index"] + start))
            state = answer.get("library_state")
        return {"results": results, "library_state": state}

    def jobs(self):
        return self.get("/api/jobs")

    def create_job(self, name, source_url, tracks, meta=None, review=False):
        """With *review* the server only analyses the playlist; nothing is downloaded until job_confirm()."""
        return self.post("/api/jobs", {"name": name, "source_url": source_url, "tracks": tracks,
                                       "meta": meta or {}, "review": bool(review)})

    def job(self, job_id):
        return self.get(f"/api/jobs/{job_id}")

    def job_action(self, job_id, action, timeout=ACTION_TIMEOUT):
        return self.request("POST", f"/api/jobs/{job_id}/action", body={"action": action}, timeout=timeout)

    def job_track_action(self, job_id, track_id, action, candidate=None):
        body = {"action": action}
        if candidate is not None:
            body["candidate"] = candidate
        return self.request("POST", f"/api/jobs/{job_id}/tracks/{track_id}/action", body=body,
                            timeout=ACTION_TIMEOUT)

    def job_review(self, job_id):
        return self.get(f"/api/jobs/{job_id}/review")

    def job_quality(self, job_id, ceiling):
        return self.request("POST", f"/api/jobs/{job_id}/quality", body={"ceiling": ceiling}, timeout=ACTION_TIMEOUT)

    def job_confirm(self, job_id, accept_incomplete=False):
        """*accept_incomplete*: the user explicitly accepted downloading from an incompletely imported playlist."""
        return self.request("POST", f"/api/jobs/{job_id}/confirm", body={"accept_incomplete": bool(accept_incomplete)},
                            timeout=ACTION_TIMEOUT)

    def job_add_tracks(self, job_id, tracks, import_report=None):
        return self.request("POST", f"/api/jobs/{job_id}/tracks", body={"tracks": tracks, "import": import_report},
                            timeout=60)

    def job_track_candidates(self, job_id, track_id):
        return self.get(f"/api/jobs/{job_id}/tracks/{track_id}/candidates")

    def logs(self, lines=200):
        return self.get("/api/logs", lines=lines)

    def reload_bridge(self):
        return self.post("/api/admin/reload")


def _timeout(seconds):
    return ApiError(0, f"The server didn't answer within {seconds:g} s. It may still be working on the request.",
                    "timeout")
