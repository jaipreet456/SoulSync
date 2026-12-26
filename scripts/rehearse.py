#!/usr/bin/env python3
"""Rehearse a release on the machine it will run on, without touching anything there.

Starts the real bridge with a simulated Soulseek network (dev_bridge.py) in a
new temporary folder and on a port of its own, and drives it through its API:
outage, checking the remaining songs, approved sources, fallbacks, follow-up
reviews, cancelling one song and a playlist, the free-space reserve and a manual download.

    python3 scripts/rehearse.py [--dir PARENT_FOLDER] [--port 47899]

It never connects to Soulseek and doesn't use the installed bridge, its
settings, its port or a music folder.  Run it as your own user, not as the one
Nicotine+ runs as.  Needs pynicotine and ffmpeg.  The temporary folder is
removed at the end.  Takes about two minutes; exits with 1 if a check fails.
"""

import argparse
import os
import signal
import socket
import subprocess
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "client"))

from soulsync.api import API_VERSION, ApiError, BridgeApi  # noqa: E402

LIMIT_S = 90
failures = []


def check(text, passed, detail=""):
    print(f"  {'ok  ' if passed else 'FAIL'} {text}" + (f"  [{detail}]" if detail and not passed else ""), flush=True)
    if not passed:
        failures.append(text)


def wait(predicate, what, limit=LIMIT_S):
    end = time.monotonic() + limit
    while time.monotonic() < end:
        value = predicate()
        if value:
            return value
        time.sleep(0.3)
    raise RuntimeError(f"Timed out waiting for: {what}")


def songs(prefix, count):
    return [{"title": f"{prefix} Melody {word}", "artists": ["Test Artist"]}
            for word in ("Amber", "Birch", "Cedar", "Dahlia", "Elder", "Fern", "Ginkgo", "Hazel")[:count]]


class Rehearsal:

    def __init__(self, api, process):
        self.api, self.process = api, process

    def toggle_outage(self):
        self.process.send_signal(signal.SIGUSR2)

    def review(self, job_id):
        return self.api.job_review(job_id)

    def analysed(self, job_id):
        return wait(lambda: self.review(job_id)["job"]["status"] == "review" and self.review(job_id), "analysis")

    def downloads(self, job_id=None):
        return [record for record in self.api.downloads()["downloads"] if job_id in (None, record["job_id"])]

    def only_approved(self, job_id):
        approved = {track["id"]: track["meta"].get("approved") or [] for track in self.api.job(job_id)["tracks"]}
        return all([record["user"], record["path"]] in approved.get(record["track_id"], [])
                   for record in self.downloads(job_id))

    # Scenarios #

    def manual_download(self):
        print("Manual search and download")
        search = self.api.start_search("test artist manual melody")["id"]
        results = wait(lambda: self.api.search_results(search)["results"], "search results")
        self.api.stop_search(search)
        check("nothing is downloaded without a selection", not self.downloads())
        pick = next(item for item in results if item["quality"]["kind"] in ("lossless", "hires", "dsd")
                    and not item["locked"])
        self.api.create_downloads([{key: pick[key] for key in ("user", "path", "size", "attrs")}])
        check("the selected file is the only download", [r["path"] for r in self.downloads()] == [pick["path"]])

    def outage(self):
        print("Soulseek outage during an analysis")
        job = self.api.create_job("Rehearsal", None, songs("Outage", 7))["id"]
        wait(lambda: self.review(job)["counts"]["download"] >= 2, "two songs found")
        self.toggle_outage()
        message = wait(lambda: self.review(job)["progress"]["message"], "the outage to be noticed")
        check("the review explains the outage", "may not be delivering" in message, message)
        found = {t["id"]: t["chosen"] for t in self.review(job)["tracks"] if t["category"] == "download"}
        plan = self.analysed(job)
        counts = plan["counts"]
        check("the analysis stops by itself", True)
        check("unanswered songs are not checked, none is not found",
              counts["not_checked"] >= 3 and counts["not_found"] == 0, str(counts))
        check("found songs are kept", all(t["chosen"] == found[t["id"]] for t in plan["tracks"] if t["id"] in found))
        return job

    def approved_sources(self, job):
        print("Approved sources, fallbacks, follow-up review")
        self.api.update_settings({"min_free_gb": 1000})
        fills_up = self.review(job)["space"]["free"] < 1000 * 1024 ** 3      # the highest reserve that can be set
        refused = False
        try:
            if fills_up:
                self.api.job_confirm(job)
        except ApiError as error:
            refused = error.status == 409
        self.api.update_settings({"min_free_gb": 5})
        if fills_up:
            check("a download that breaks the reserve is refused", refused and not self.downloads(job))
        self.api.job_confirm(job)
        wait(lambda: self.downloads(job), "the first download")
        follow_up = self.api.job_action(job, "check_remaining")["follow_up"]
        self.toggle_outage()
        plan = self.analysed(follow_up)
        check("remaining songs are found in a follow-up review", plan["counts"]["download"] >= 1, str(plan["counts"]))
        time.sleep(3)
        check("nothing of the follow-up review is downloaded before its confirmation", not self.downloads(follow_up))
        self.api.job_confirm(follow_up)
        wait(lambda: self.downloads(follow_up), "a download of the follow-up review")
        check("every download is from an approved source", self.only_approved(job) and self.only_approved(follow_up))

    def attempts(self, job_id, track_id):
        return sorted((r for r in self.downloads(job_id) if r["track_id"] == track_id), key=lambda r: r["id"])

    def confirmed(self, prefix, count):
        """A confirmed playlist, and its songs that have at least one approved fallback."""
        job = self.api.create_job(prefix, None, songs(prefix, count))["id"]
        self.analysed(job)
        self.api.job_confirm(job)
        tracks = [t for t in self.api.job(job)["tracks"] if len(t["meta"].get("approved") or []) > 1]
        if not tracks:
            raise RuntimeError(f"No song of {prefix} has a fallback")
        return job, tracks

    def fallback(self):
        print("The chosen source fails")
        job, tracks = self.confirmed("Broken", 3)
        for track in tracks:
            tried = wait(lambda t=track: len(self.attempts(job, t["id"])) > 1 and self.attempts(job, t["id"]), "the fallback")
            sources = [[r["user"], r["path"]] for r in tried[:2]]
            check("the approved fallback is used after the chosen source failed",
                  sources == track["meta"]["approved"][:2] and tried[0]["status"] == "failed", str(sources))
        check("every download is from an approved source", self.only_approved(job))
        self.api.job_action(job, "cancel")

    def cancel_one_song(self):
        print("Cancel one song that has an approved fallback")
        job, tracks = self.confirmed("Single", 3)
        track = tracks[0]
        first = wait(lambda: self.attempts(job, track["id"]), "its download")[0]
        cancelled = self.api.download_action("cancel", [first["id"]])["results"]
        check("the bridge confirms the cancel", cancelled[str(first["id"])] is True, str(cancelled))
        time.sleep(8)
        now = next(t for t in self.api.job(job)["tracks"] if t["id"] == track["id"])
        check("no other source is tried", len(self.attempts(job, track["id"])) == 1 and now["state"] == "cancelled",
              now["state"])
        self.api.job_action(job, "cancel")
        wait(lambda: self.api.job_action(job, "cancel")["cancel"]["complete"], "the end of all transfers")
        check("no transfer of the playlist is active after cancelling it", not [
            r for r in self.downloads(job) if r["status"] not in ("completed", "rejected", "failed", "cancelled")])

    def cancel(self):
        print("Cancel")
        job = self.api.create_job("Cancelled", None, songs("Cancel", 6))["id"]
        wait(lambda: self.review(job)["progress"]["searching"], "a running search")
        began = time.monotonic()
        report = self.api.job_action(job, "cancel")["cancel"]
        check(f"confirmed by the server ({(time.monotonic() - began) * 1000:.0f} ms)", report["complete"])
        before = self.review(job)["counts"]
        time.sleep(5)
        check("late results change nothing", self.review(job)["counts"] == before and not self.downloads(job))
        check("no song is being searched for", not [t for t in self.api.job(job)["tracks"] if t["state"] == "searching"])


def memory_mb(pid):
    with open(f"/proc/{pid}/status", encoding="utf-8") as handle:
        return next((int(line.split()[1]) / 1024 for line in handle if line.startswith("VmHWM")), 0)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dir", help="where to create the temporary folder (default: the system's)")
    parser.add_argument("--port", type=int, default=47899)
    args = parser.parse_args()
    with socket.socket() as probe:
        if probe.connect_ex(("127.0.0.1", args.port)) == 0:
            sys.exit(f"Port {args.port} is in use; choose another one with --port.")

    with tempfile.TemporaryDirectory(prefix="soulsync-rehearsal-", dir=args.dir) as folder, \
            open(os.path.join(folder, "output.txt"), "w+", encoding="utf-8") as output:
        process = subprocess.Popen([sys.executable, os.path.join(ROOT, "scripts", "dev_bridge.py"), "--dir", folder,
                                    "--port", str(args.port), "--fast"], stdout=output, stderr=subprocess.STDOUT)
        try:
            def token():
                if process.poll() is not None:
                    raise RuntimeError("The simulated bridge ended")
                output.seek(0)
                return next((line[6:].strip() for line in output if line.startswith("TOKEN=")), None)
            api = BridgeApi(f"http://127.0.0.1:{args.port}", wait(token, "the bridge to start"))
            check(f"API version {API_VERSION}", api.ping()["api"] == API_VERSION)
            wait(lambda: api.status()["library"]["state"] == "ready", "the library index")
            rehearsal = Rehearsal(api, process)
            rehearsal.manual_download()
            rehearsal.approved_sources(rehearsal.outage())
            rehearsal.fallback()
            rehearsal.cancel_one_song()
            rehearsal.cancel()
            print(f"Peak memory of the simulated bridge: {memory_mb(process.pid):.0f} MB")
        except (RuntimeError, ApiError, StopIteration, KeyError) as error:
            check(f"rehearsal completed ({type(error).__name__}: {error})", False)
        finally:
            process.terminate()
            try:
                process.wait(15)
            except subprocess.TimeoutExpired:
                process.kill()
            output.seek(0)
            lines = output.read().splitlines()
            print("\n".join(line for line in lines if line.startswith("MAIN THREAD")))
            if failures or "Traceback (most recent call last):" in lines:
                check("no error in the bridge's output", "Traceback (most recent call last):" not in lines)
                print("Last output of the bridge:", *[line for line in lines if not line.startswith("TOKEN=")][-25:], sep="\n    ")
    print(f"{len(failures)} check(s) failed" if failures else "All checks passed")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
