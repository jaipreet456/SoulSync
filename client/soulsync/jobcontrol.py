"""Cancelling a playlist job reliably (no GTK; used by the pages in a worker thread).

A cancel only counts as done when the server confirms it: the job is
cancelled and none of its tracks is still searching or transferring.  Cancel
is idempotent on the server, so when a reply is lost (a timeout, a dropped
connection, a reconnect) the app simply asks again until the confirmation
arrives or the time limit passes.  It never reports success on its own.
"""

import time

from .api import ApiError

CANCEL_TIMEOUT = 120      # seconds to keep trying (also across a reconnect)


class CancelNotConfirmed(Exception):
    """The server did not confirm the cancel in time; the job may still be running."""


def confirm_cancel(get_api, job_id, timeout=CANCEL_TIMEOUT, on_progress=None, sleep=time.sleep,
                   clock=time.monotonic):
    """Cancel job *job_id* and wait for the server's confirmation.

    *get_api* returns the current API client, or None while not connected
    (the app is reconnecting).  *on_progress(text)* is told what is happening.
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
                if error.status == 404:
                    return {"id": job_id, "deleted": True, "cancel": {"complete": True}}
                if error.kind == "http" and error.status not in (502, 503, 504):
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
