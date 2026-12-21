"""Follow-up reviews: songs of a confirmed playlist that need another look before anything of them is downloaded.

A confirmed playlist only downloads what the user confirmed.  Songs that need a
new search are moved to a linked review, "<playlist> (remaining songs)", which
is analysed, shown and confirmed like any other.  A playlist has at most one
unconfirmed follow-up review; more songs are added to it.
"""

import time

SUFFIX = " (remaining songs)"
UNCONFIRMED = ("analyzing", "review")
# What an earlier search and confirmation left on a track; the library match and playlist data stay
OLD_RESULTS = ("pool", "pick", "searched_again", "review_skipped")


def move_songs(db, job, tracks, detail):
    """Move *tracks* of the confirmed *job* to its follow-up review, to be searched there.  Returns the review's id.

    All or nothing: a restart in between can't lose a song or leave it in both.
    """
    with db.transaction():
        review_id = _open_review(db, job)
        for track in tracks:
            meta = {key: value for key, value in (track.get("meta") or {}).items() if key not in OLD_RESULTS}
            db.update("job_tracks", track["id"], {
                "job_id": review_id, "state": "missing", "detail": detail, "meta": meta, "query_index": 0,
                "candidates": [], "cand_index": 0, "attempts": 0, "download_id": None, "search_token": None})
        db.update("jobs", review_id, {"status": "analyzing"})
    return review_id


def _open_review(db, job):
    meta = job.get("meta") or {}
    first = meta.get("follow_up_of") or job["id"]        # a follow-up's follow-up belongs to the same playlist
    for other in db.jobs():
        if other["status"] in UNCONFIRMED and (other.get("meta") or {}).get("follow_up_of") == first:
            return other["id"]
    now = time.time()
    name = job["name"] if job["name"].endswith(SUFFIX) else job["name"] + SUFFIX
    return db.insert("jobs", {
        "name": name, "source_url": job.get("source_url"), "status": "analyzing", "created": now, "updated": now,
        "meta": {"review": True, "ceiling": meta.get("ceiling") or "best", "analysis_started": now,
                 "follow_up_of": first}})
