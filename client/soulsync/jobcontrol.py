"""Actions whose real outcome must be known (no GTK; used by the pages in a worker thread).

A lost reply (a timeout, a dropped connection, a reconnect) says nothing about
whether the server did what it was asked:

* A cancel only counts as done when the server confirms it: the job is
  cancelled and none of its tracks is still searching or transferring.  Cancel
  is idempotent on the server, so the app simply asks again until the
  confirmation arrives or the time limit passes.
* Starting downloads is never repeated.  The app asks the server for its
  actual state instead and reports that.

*get_api* returns the current API client, or None while the app is
(re)connecting.  *on_failure(api, error)* is told about every failed request,
so the connection can be checked although the failure isn't shown to the user.
"""

import time

from .api import ApiError

CANCEL_TIMEOUT = 120      # seconds to keep trying (also across a reconnect)
STATE_TIMEOUT = 45        # seconds to look for the outcome of a start; longer than the server's own limit (30 s)
STATE_INTERVAL = 2.0


class CancelNotConfirmed(Exception):
    """The server did not confirm the cancel in time; the job may still be running."""


class StartNotConfirmed(Exception):
    """Downloads were requested, but the server doesn't show them; the text says what is known."""


def _outcome_unknown(error):
    """The request may or may not have been carried out."""
    return error.kind != "http" or error.status >= 500


def _ignore(*_args):
    pass


def _look_until(get_api, look, timeout, sleep, clock, on_failure):
    """Call *look(api)* until it returns something true or *timeout* passes.

    Returns (result, answered); *answered* tells whether the server answered the last time it was asked.
    """
    deadline = clock() + timeout
    while True:
        api, result, answered = get_api(), None, False
        if api is not None:
            try:
                result, answered = look(api), True
            except ApiError as error:
                on_failure(api, error)
                if not _outcome_unknown(error) and error.status != 401:     # 401: the app pairs again
                    raise
        if result or clock() >= deadline:
            return result, answered
        sleep(STATE_INTERVAL)


def _connected(get_api):
    api = get_api()
    if api is None:
        raise ApiError(0, "Not connected to the server, so nothing was sent.", "connection")
    return api


def confirm_download(get_api, job_id, accept_incomplete=False, timeout=STATE_TIMEOUT, sleep=time.sleep,
                     clock=time.monotonic, on_failure=_ignore):
    """The user's "Download" for a reviewed playlist.  Returns the server's plan once the job is confirmed.

    If the reply is lost, the server's state decides.  Raises ``StartNotConfirmed`` when it doesn't show the
    playlist as started, and ``ApiError`` when the server refused.
    """
    api = _connected(get_api)
    try:
        return api.job_confirm(job_id, accept_incomplete=accept_incomplete)
    except ApiError as error:
        on_failure(api, error)
        if not _outcome_unknown(error):
            raise

    def started(api):
        plan = api.job_review(job_id)
        return plan if plan["job"]["status"] in ("running", "paused", "completed") else None

    plan, answered = _look_until(get_api, started, timeout, sleep, clock, on_failure)
    if plan:
        return plan
    raise StartNotConfirmed(
        "The server didn't confirm in time, and it doesn't show this playlist as started, so nothing of it is "
        "downloading. You can press Download again." if answered else
        "The connection was lost before the server confirmed, so the download may have started. Check the playlist "
        "once the app is connected again, before pressing Download again.")


def start_downloads(get_api, items, timeout=STATE_TIMEOUT, sleep=time.sleep, clock=time.monotonic,
                    on_failure=_ignore):
    """Download files the user picked in Search.  Returns {"created", "errors"} like the server does.

    If the reply is lost, the server's download list decides which files were queued; asking again could queue
    them twice.  Raises ``StartNotConfirmed`` when none of them shows up.
    """
    api = _connected(get_api)
    newest = max((record["id"] for record in api.downloads(limit=1)["downloads"]), default=0)
    try:
        return api.create_downloads(items)
    except ApiError as error:
        on_failure(api, error)
        if not _outcome_unknown(error):
            raise
    wanted = {(item["user"], item["path"]) for item in items}
    queued = {}

    def all_queued(api):
        for record in api.downloads(limit=5000)["downloads"]:
            if record["id"] > newest and record["origin"] == "manual" and (record["user"], record["path"]) in wanted:
                queued[record["user"], record["path"]] = record
        return len(queued) == len(wanted)

    _complete, answered = _look_until(get_api, all_queued, timeout, sleep, clock, on_failure)
    if not queued:
        raise StartNotConfirmed(
            "The server didn't confirm in time, and its download list shows none of these files. You can try again."
            if answered else
            "The connection was lost before the server confirmed, so the files may have been queued. Check Downloads "
            "once the app is connected again, before trying again.")
    return {"created": list(queued.values()),
            "errors": [{"path": item["path"], "error": "not in the server's download list"} for item in items
                       if (item["user"], item["path"]) not in queued]}



def confirm_cancel(get_api, job_id, timeout=CANCEL_TIMEOUT, on_progress=None, sleep=time.sleep,
                   clock=time.monotonic, on_failure=_ignore):
    """Cancel job *job_id* and wait for the server's confirmation.

    *on_progress(text)* is told what is happening.
    Returns the server's answer (the job with its ``cancel`` report).  Raises
    ``CancelNotConfirmed`` if no confirmation arrives within *timeout* seconds,
    and ``ApiError`` for answers that retrying cannot change (e.g. the job no
    longer exists is *not* one of them: then nothing of it can run).
    """
    progress = on_progress or (lambda _text: None)
    deadline = clock() + timeout
    last_problem = None
    while True:
        api = get_api()
        if api is None:
            last_problem = "not connected to the server"
            progress("Waiting for the connection to the server…")
        else:
            try:
                answer = api.job_action(job_id, "cancel")
            except ApiError as error:
                on_failure(api, error)
                if error.status == 404:
                    return {"id": job_id, "deleted": True, "cancel": {"complete": True}}
                if error.kind == "http" and error.status not in (401, 503):     # 401: the app pairs again
                    raise
                last_problem = str(error)
                progress("The server hasn't confirmed the cancel yet; asking again…")
            else:
                if answer.get("deleted"):
                    return dict(answer, cancel={"complete": True})
                report = answer.get("cancel")
                if report is None and answer.get("status") == "cancelled":
                    return answer           # an older bridge without the report
                if report and report.get("complete"):
                    return answer
                if report:
                    last_problem = _still_active(report)
                    progress(f"Stopping: {last_problem}…")
        if clock() >= deadline:
            raise CancelNotConfirmed(f"The server didn't confirm the cancel within {timeout:g} s"
                                     + (f" ({last_problem})" if last_problem else "")
                                     + ". The playlist may still be running on the server; try again.")
        sleep(1.0 if api is None else 2.0)


def _still_active(report):
    parts = []
    if report.get("searching"):
        parts.append(f"{report['searching']} search(es)")
    if report.get("downloading"):
        parts.append(f"{report['downloading']} transfer(s)")
    if report.get("unfinished_tracks") and not parts:
        parts.append(f"{report['unfinished_tracks']} track(s)")
    return (", ".join(parts) + " still active") if parts else f"job is {report.get('status')}"


def confirmed_text(answer):
    if answer.get("deleted"):
        return "The playlist no longer exists on the server, so nothing of it is running."
    return "Cancelled. The server confirmed that none of its searches or downloads are running."
