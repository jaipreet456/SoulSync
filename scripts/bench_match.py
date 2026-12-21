#!/usr/bin/env python3
"""Benchmark library matching (what "Check library" and playlist analysis do on the server).

Synthetic data by default (tests/server/realistic.py: two drives, ~1,500 tracks).
Optionally against your own data, which stays local:

  --library FILE   JSON from GET /api/library/tracks?limit=5000 (an export of your index)
  --playlist FILE  a saved Apple Music playlist page (HTML), matched in addition

Examples:
  python3 scripts/bench_match.py
  python3 scripts/bench_match.py --tracks 300,1455 --library ~/private/library.json
  python3 scripts/bench_match.py --responsiveness

Read-only: builds a throw-away index in a temporary folder.  Nothing is sent anywhere.
"""

import argparse
import collections
import json
import os
import sys
import tempfile
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "server", "soulsync_bridge"))
sys.path.insert(0, os.path.join(ROOT, "client"))
sys.path.insert(0, os.path.join(ROOT, "tests", "server"))

import realistic  # noqa: E402
from ssbridge.library import FUZZY_TITLE  # noqa: E402


def rows_from_export(path):
    data = json.load(open(path, encoding="utf-8"))
    rows = []
    for item in data.get("tracks", data):
        rows.append({
            "root": "hdd" if item.get("location") == "HDD" else "ssd",
            "relpath": item.get("relpath") or f"{item['id']}.flac",
            "title": item.get("title"), "artist": item.get("artist"), "albumartist": item.get("albumartist"),
            "album": item.get("album"), "folder_artist": item.get("artist_group"),
            "folder_album": item.get("album_group"), "track_no": item.get("track"),
            "duration": item.get("duration"), "isrc": item.get("isrc"),
        })
    return rows


def run(index, tracks, label):
    start = time.perf_counter()
    statuses = collections.Counter()
    slowest = 0.0
    for track in tracks:
        began = time.perf_counter()
        statuses[index.match(realistic.wanted(track), 4.0)["status"]] += 1
        slowest = max(slowest, time.perf_counter() - began)
    elapsed = time.perf_counter() - start
    print(f"  {label:<34} {elapsed:8.3f} s total  {elapsed / max(len(tracks), 1) * 1000:7.2f} ms/track  "
          f"slowest {slowest * 1000:6.1f} ms  {dict(statuses)}")
    return elapsed


def responsiveness(index, tracks, seconds=4.0):
    """How long another thread (in Nicotine+: the main thread) waits for the CPU while tracks are matched.

    Python hands over between busy threads every 5 ms by itself.  This compares that with yielding explicitly.
    """
    wanted = [realistic.wanted(track) for track in tracks]
    print(f"  delay of another thread while matching (Python {sys.version.split()[0]}):")
    for label, pause in (("no yield", None), ("sleep(0) every 25 tracks", 0), ("sleep(1 ms) every 25 tracks", 0.001)):
        stop = threading.Event()

        def work(pause=pause, stop=stop):
            count = 0
            while not stop.is_set():
                index.match(wanted[count % len(wanted)], 4.0)
                count += 1
                if pause is not None and count % 25 == 0:
                    time.sleep(pause)
        thread = threading.Thread(target=work)
        thread.start()
        delays, end = [], time.monotonic() + seconds
        while time.monotonic() < end:
            began = time.perf_counter()
            time.sleep(0.002)
            delays.append((time.perf_counter() - began - 0.002) * 1000)
        stop.set()
        thread.join()
        delays.sort()
        print(f"    {label:<30} median {delays[len(delays) // 2]:6.1f} ms   p99 {delays[len(delays) * 99 // 100]:6.1f} ms"
              f"   max {delays[-1]:6.1f} ms   ({len(delays)} samples)")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--tracks", default="300,1455", help="playlist sizes (comma-separated)")
    parser.add_argument("--library", help="JSON export of a library index (stays local)")
    parser.add_argument("--playlist", help="saved Apple Music playlist page (HTML)")
    parser.add_argument("--seed", type=int, default=1455)
    parser.add_argument("--responsiveness", action="store_true",
                        help="also measure how long another thread waits while tracks are matched")
    parser.add_argument("--reference", action="store_true",
                        help="compare every title with every library title (the pre-index algorithm)")
    args = parser.parse_args()

    generator = realistic.Generator(args.seed)
    rows = rows_from_export(args.library) if args.library else generator.library()
    with tempfile.TemporaryDirectory() as tmp:
        build = time.perf_counter()
        index, db, _roots = realistic.build_index(tmp, rows)
        reload_start = time.perf_counter()
        index._reload()
        done = time.perf_counter()
        if args.reference:
            from ssbridge import textmatch

            def scan_all(view, base, _key):
                return [entry for entry in view[0] if textmatch.similarity(base, entry["base"]) >= FUZZY_TITLE]
            index._fuzzy_candidates = scan_all
        drives = collections.Counter(row["root"] for row in rows)
        print(f"library: {len(index.entries)} tracks ({dict(drives)}), "
              f"{'your export' if args.library else 'synthetic'}; "
              f"setup {reload_start - build:.2f} s, index build {(done - reload_start) * 1000:.0f} ms"
              f"{'  [reference: every title vs every title]' if args.reference else ''}")
        for size in (int(value) for value in args.tracks.split(",") if value):
            run(index, generator.playlist(rows, size), f"{size}-track playlist")
        if args.responsiveness:
            responsiveness(index, generator.playlist(rows, 1455))
        if args.playlist:
            from soulsync import applemusic
            html = open(args.playlist, encoding="utf-8").read()
            tracks = applemusic.parse_page(html)["tracks"]
            run(index, tracks, f"saved playlist ({len(tracks)} tracks)")
        db.close()


if __name__ == "__main__":
    main()
