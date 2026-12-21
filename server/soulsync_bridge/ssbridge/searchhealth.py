"""Is Soulseek delivering search results at all?

A search that receives nothing can mean two things: nobody shares the song, or
Soulseek isn't delivering results (docs/TROUBLESHOOTING.md).  One search can't
tell, a run of them can.  There is one answer for the whole Soulseek
connection, so one ``SearchHealth`` is shared by all playlists.

* Anything received from Soulseek ends the run, also a response SoulSync
  filters out or one to a manual search.
* ``LIMIT`` searches in a row without any response are an outage: searching
  pauses, then one search probes the connection.  Each empty probe makes the
  next pause longer.
* An empty probe after the last pause means giving up: ``STOP``.

This class only counts and keeps time.  What happens to the songs is decided
by the playlist engine.  Main thread only; the state is not stored, so a
restarted bridge starts with a fresh count.
"""

import time

LIMIT = 3
PAUSES_S = (60, 120, 300, 600)
PAUSE, STOP = "pause", "stop"


class SearchHealth:

    def __init__(self, clock=time.time):
        self._clock = clock
        self.known_good = None        # a query that got a response: after a pause it tells an outage from a rare song
        self.reset()

    def reset(self):
        self.empty = 0                # searches in a row that received nothing
        self.songs = []               # ids of the tracks searched for in this run
        self.pauses = 0
        self.pause_until = 0.0

    @property
    def outage(self):
        return self.pauses > 0

    @property
    def paused(self):
        return self._clock() < self.pause_until

    def answered(self, query=None):
        """Something arrived.  Returns the songs of the run that ends now, and whether it was an outage."""
        if query:
            self.known_good = query
        if not self.empty:
            return [], False
        songs, outage = self.songs, self.outage
        self.reset()
        return songs, outage

    def nothing(self, song=None):
        """A search ended without any response.  Returns PAUSE, STOP or None (too early to tell)."""
        self.empty += 1
        if song is not None and song not in self.songs:
            self.songs.append(song)
        if self.empty < LIMIT:
            return None
        if self.pauses == len(PAUSES_S):
            return STOP
        self.pause_until = self._clock() + PAUSES_S[self.pauses]
        self.pauses += 1
        return PAUSE

    def message(self):
        if not self.outage:
            return None
        text = (f"The last {self.empty} Soulseek searches returned no results at all, so Soulseek may not be "
                "delivering search results right now. The songs searched meanwhile count as not checked, "
                "not as not found.")
        if self.paused:
            minutes = max(1, round((self.pause_until - self._clock()) / 60))
            return f"{text} Searching paused; next try in about {minutes} min."
        return f"{text} Checking whether results arrive again…"
