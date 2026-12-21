"""The sources a song can be downloaded from: ranking, order, and which of them the user approved.

A search leaves a *pool* (``meta.pool``, in ranking order).  The download uses
at most ``max_candidates`` of them (``candidates``): the chosen source first,
the rest as fallbacks.  Confirming a review approves exactly this list
(``meta.approved``).  It never grows afterwards: a source found later needs a
review of its own.
"""

from . import audio

MAX_PER_USER = 2
TIER_KEEP = 2        # best candidates kept per quality level beyond max_candidates (quality ceiling)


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


def view(cand, index, duration_ms, ceiling):
    size, exact = audio.candidate_size(cand, duration_ms)
    quality = cand.get("quality") or {}
    return {"index": index, "user": cand["user"], "path": cand["path"], "label": cand.get("label"),
            "kind": quality.get("kind"), "flags": quality.get("flags") or [], "score": cand.get("score"),
            "reasons": cand.get("reasons") or [], "free_slot": cand.get("free_slot"), "queue": cand.get("queue"),
            "size": size, "exact": exact, "allowed": audio.within_ceiling(quality, ceiling)}


def largest(track):
    """Size of the largest source a track may be downloaded from (0 if unknown)."""
    sizes = [audio.candidate_size(cand, track.get("duration_ms"))[0] for cand in track.get("candidates") or []]
    return max((size for size in sizes if size), default=0)


def approval(track):
    """What confirming *track* approves: its listed sources."""
    return [[cand["user"], cand["path"]] for cand in track["candidates"]]


def next_approved(db, track):
    """Index of the next source of *track* that may be downloaded from, or None.

    Every playlist download goes through here.
    """
    approved = (track.get("meta") or {}).get("approved") or []
    candidates = track.get("candidates") or []
    for index in range(track.get("cand_index") or 0, len(candidates)):
        cand = candidates[index]
        if [cand["user"], cand["path"]] in approved and not db.is_blocked(cand["user"], cand["path"]):
            return index
    return None


def rank(db, wanted, results, settings):
    """The usable search *results* for a song, best first, from users and files that didn't fail before."""
    bad_users = db.blocked_users()
    scored = []
    seen = set()
    for result in results:
        key = (result["user"], result["path"])
        if key in seen or db.is_blocked(*key):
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
