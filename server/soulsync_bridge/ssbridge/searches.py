"""Search sessions: collects Soulseek search results for manual and automated searches."""

import threading
import time

from . import audio
from . import textmatch

MAX_RESULTS = {"manual": 5000, "auto": 1500}
SESSION_TTL = {"manual": 30 * 60, "auto": 5 * 60}


class SearchSession:

    def __init__(self, token, query, purpose, included, excluded):
        self.token = token
        self.query = query
        self.purpose = purpose
        self.included = [word.lower() for word in included]
        self.excluded = [word.lower() for word in excluded]
        self.created = time.time()
        self.last_access = self.created
        self.results = []
        self.users = set()
        self.dropped = {"video": 0, "non_audio": 0, "filtered": 0}
        self.stopped = False
        self.responses = 0          # everything that arrived, also what is filtered out below

    def summary(self):
        return {
            "id": self.token,
            "query": self.query,
            "purpose": self.purpose,
            "created": self.created,
            "age": round(time.time() - self.created, 1),
            "total": len(self.results),
            "users": len(self.users),
            "dropped": dict(self.dropped),
            "stopped": self.stopped,
        }


class SearchManager:

    def __init__(self, adapter, call_main, get_settings):
        self.adapter = adapter
        self._call_main = call_main
        self._get_settings = get_settings
        self._lock = threading.Lock()
        self.sessions = {}
        self.on_response = lambda _query: None      # told about every response from Soulseek (main thread)

    # Starting / stopping #

    def start(self, query, purpose="manual"):
        query = " ".join(str(query or "").split())
        if len(query) < 2:
            raise ValueError("Search term is too short")

        token, included, excluded = self._call_main(self.adapter.start_search, query)
        session = SearchSession(token, query, purpose, included, excluded)
        with self._lock:
            self.sessions[token] = session
        return session

    def stop(self, token):
        with self._lock:
            session = self.sessions.pop(token, None)
        if session is not None:
            session.stopped = True
            self._call_main(self.adapter.stop_search, token)
        return session is not None

    def stop_main_thread(self, token):
        """Variant for callers already on the main thread."""
        with self._lock:
            session = self.sessions.pop(token, None)
        if session is not None:
            session.stopped = True
            self.adapter.stop_search(token)

    def get(self, token):
        with self._lock:
            session = self.sessions.get(token)
        if session is not None:
            session.last_access = time.time()
        return session

    def cleanup(self):
        """Drop stale sessions (main thread)."""
        now = time.time()
        with self._lock:
            stale = [token for token, session in self.sessions.items()
                     if now - session.last_access > SESSION_TTL.get(session.purpose, 600)]
        for token in stale:
            self.stop_main_thread(token)

    # Results (main thread) #

    def on_result(self, msg):
        with self._lock:
            session = self.sessions.get(msg.token)
        self.on_response(session.query if session is not None else None)
        if session is None:
            return
        session.responses += 1

        username = msg.username
        if self.adapter.is_user_ignored(username, getattr(msg, "addr", None)):
            return

        limit = MAX_RESULTS.get(session.purpose, 2000)
        if len(session.results) >= limit:
            return

        settings = self._get_settings()
        common = {
            "user": username,
            "free_slot": bool(msg.freeulslots),
            "speed": int(msg.ulspeed or 0),
            "queue": int(msg.inqueue or 0),
        }
        new_results = []

        for locked, file_list in ((False, msg.list or []), (True, getattr(msg, "privatelist", None) or [])):
            for fileinfo in file_list:
                try:
                    _code, vpath, size, _ext, attrs = fileinfo[:5]
                except ValueError:
                    continue
                result = self._make_result(session, vpath, size, attrs, locked, common, settings)
                if result is not None:
                    new_results.append(result)

        if new_results:
            with self._lock:
                start = len(session.results)
                for offset, result in enumerate(new_results[: max(0, limit - start)]):
                    result["n"] = start + offset
                    session.results.append(result)
                session.users.add(username)

    @staticmethod
    def _make_result(session, vpath, size, attrs, locked, common, settings):
        if audio.is_video(vpath):
            session.dropped["video"] += 1
            return None
        if not audio.is_audio(vpath):
            session.dropped["non_audio"] += 1
            return None

        lower = vpath.lower()
        if any(word in lower for word in session.excluded) or not all(word in lower for word in session.included):
            session.dropped["filtered"] += 1
            return None

        size = int(size or 0)
        quality = audio.classify(vpath, size, attrs, settings)
        parts = vpath.replace("/", "\\").split("\\")
        guess = textmatch.parse_remote_path(vpath)

        return {
            "user": common["user"],
            "path": vpath,
            "filename": parts[-1],
            "folder": "\\".join(parts[:-1]),
            "size": size,
            "attrs": {str(key): value for key, value in (attrs or {}).items()},
            "quality": quality,
            "locked": locked,
            "free_slot": common["free_slot"],
            "speed": common["speed"],
            "queue": common["queue"],
            "artist": guess["artist"],
            "album": guess["album"],
            "title": guess["title"],
            "track": guess["track"],
        }

    def results(self, token, since=0, limit=2000):
        session = self.get(token)
        if session is None:
            return None
        with self._lock:
            chunk = session.results[since: since + limit]
        return {"search": session.summary(), "results": chunk, "next": since + len(chunk)}

    def list_sessions(self, purpose=None):
        with self._lock:
            sessions = list(self.sessions.values())
        return [session.summary() for session in sessions if purpose is None or session.purpose == purpose]
