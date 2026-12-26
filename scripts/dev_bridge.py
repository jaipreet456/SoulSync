#!/usr/bin/env python3
"""Developer tool: run the real SoulSync Bridge against a *simulated* Nicotine+.

Nothing touches the Soulseek network. Searches return generated results from
fake peers; downloads progress over a few seconds and "complete" by copying a
generated audio file. Useful for working on the desktop client.

    .venv/bin/python scripts/dev_bridge.py --dir /tmp/soulsync-dev --port 47811

Simulates two drives: an "SSD" collection and an "HDD" music folder holding the
download folder. Send SIGUSR1 to unplug / plug in the simulated HDD, SIGUSR2 to
stop / resume the delivery of search results (a Soulseek outage). --fast shortens
the waiting times (searches, the pauses of an outage) for scripts/rehearse.py.

Prints the API token; start the client with:
    SOULSYNC_TOKEN=<token> SOULSYNC_DIRECT_URL=http://127.0.0.1:47811 python -m soulsync
"""

import argparse
import os
import queue
import random
import signal
import subprocess
import sys
import threading
import time
from collections import defaultdict

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "server", "soulsync_bridge"))
sys.path.insert(0, os.path.join(ROOT, "tests", "server"))

from drives import FakeProbe  # noqa: E402  pylint: disable=wrong-import-position
from fakes import FakeCore, search_response  # noqa: E402  pylint: disable=wrong-import-position
from pynicotine.slskmessages import FileSearch  # noqa: E402
from pynicotine.transfers import TransferStatus  # noqa: E402
from ssbridge import searchhealth  # noqa: E402
from ssbridge.service import Service  # noqa: E402

MB = 1024 * 1024


class DevEvents:
    """Queue-based stand-in for pynicotine.events (main-thread semantics preserved)."""

    def __init__(self):
        self._callbacks = defaultdict(list)
        self.queue = queue.Queue()
        self.scheduled = {}
        self._next = 0

    def connect(self, name, func):
        self._callbacks[name].append(func)

    def disconnect(self, name, func):
        self._callbacks[name].remove(func)

    def emit(self, name, *args):
        for func in list(self._callbacks[name]):
            func(*args)

    def invoke_main_thread(self, callback, *args, **kwargs):
        self.queue.put((callback, args, kwargs))

    def schedule(self, delay, callback, callback_args=None, repeat=False):
        self._next += 1
        self.scheduled[self._next] = [time.time() + delay, delay, callback, callback_args or (), repeat]
        return self._next

    def cancel_scheduled(self, event_id):
        self.scheduled.pop(event_id, None)

    def run_pending(self):
        while True:
            try:
                callback, args, kwargs = self.queue.get_nowait()
            except queue.Empty:
                break
            callback(*args, **kwargs)
        now = time.time()
        for event_id, item in list(self.scheduled.items()):
            if item[0] <= now:
                item[2](*item[3])
                if item[4]:
                    item[0] = now + item[1]
                else:
                    self.scheduled.pop(event_id, None)


FORMATS = [
    # ext, size_per_sec, attrs(sr, depth, bitrate), user_kind
    ("flac", 110_000, (44100, 16, None), "good"),
    ("flac", 420_000, (96000, 24, None), "good"),
    ("dsf", 700_000, (2822400, 1, None), "good"),
    ("mp3", 40_000, (None, None, 320), "good"),
    ("mp3", 16_000, (None, None, 128), "good"),
    ("flac", 30_000, (44100, 16, None), "fake"),
    ("m4a", 32_000, (None, None, 256), "good"),
    ("mp4", 600_000, (None, None, None), "good"),
    ("wav", 176_400, (44100, 16, None), "good"),
]
USERS = ["vinylhunter", "flacpacker", "dsd_den", "nightowl", "bassline", "audiophile42", "slowqueue", "lazypeer",
         "cratedigger", "hiresclub", "mp3mike", "transcoder"]


class Simulator:

    def __init__(self, core, events, service, samples):
        self.core = core
        self.events = events
        self.service = service
        self.samples = samples
        self.pending = []
        self.seen = 0
        self.started = {}
        self.outage = False
        self.unreachable = {}       # title -> its first source, for songs named "Broken ..."

    def tick(self):
        now = time.time()
        # New searches
        while self.seen < len(self.core.sent):
            msg = self.core.sent[self.seen]
            self.seen += 1
            if isinstance(msg, FileSearch):
                for delay in (0.8, 1.6, 2.5, 4.0):
                    self.pending.append((now + delay, msg.token, msg.searchterm))
        due = [item for item in self.pending if item[0] <= now]
        self.pending = [item for item in self.pending if item[0] > now]
        for _when, token, term in due:
            if not self.outage:
                self._respond(token, term)

        # Downloads
        for transfer in list(self.core.downloads.transfers.values()):
            key = transfer.username + transfer.virtual_path
            if transfer.status == TransferStatus.QUEUED:
                title = transfer.virtual_path.rsplit(" - ", 1)[-1].split(" (")[0].rsplit(".", 1)[0]
                if "Broken" in title and self.unreachable.setdefault(title, key) == key:
                    transfer.status = TransferStatus.CONNECTION_TIMEOUT     # the chosen source fails
                    continue
                if transfer.username in ("slowqueue",):
                    continue  # never starts: exercises queue timeouts
                start = self.started.setdefault(key, now)
                if now - start > 2:
                    transfer.status = TransferStatus.TRANSFERRING
                    transfer.current_byte_offset = 0
            elif transfer.status == TransferStatus.TRANSFERRING:
                if transfer.username == "lazypeer":
                    transfer.speed = 0
                    continue  # stalls
                step = max(transfer.size // 8, 1)
                transfer.current_byte_offset = min(transfer.size, (transfer.current_byte_offset or 0) + step)
                transfer.speed = step
                transfer.time_left = (transfer.size - transfer.current_byte_offset) / step
                if transfer.current_byte_offset >= transfer.size:
                    sample = self.samples["fake" if transfer.username == "transcoder" else "good"]
                    self.core.downloads.finish(transfer.username, transfer.virtual_path, sample,
                                               self.service.on_download_finished)

    def _respond(self, token, term):
        words = [word.capitalize() for word in term.split()] or ["Song"]
        artist = " ".join(words[:2]) if len(words) > 2 else words[0]
        title = " ".join(words[2:]) if len(words) > 2 else " ".join(words)
        rng = random.Random(f"{token}{time.time()}")
        for _ in range(3):
            user = rng.choice(USERS)
            files = []
            for ext, rate, (sample_rate, depth, bitrate), kind in rng.sample(FORMATS, 4):
                if user == "transcoder":
                    ext, rate, sample_rate, depth, bitrate = "flac", 30_000, 44100, 16, None
                duration = rng.choice([12, 12, 12, 200, 241])
                attrs = {1: duration}
                if sample_rate:
                    attrs[4] = sample_rate
                if depth:
                    attrs[5] = depth
                if bitrate:
                    attrs[0] = bitrate
                album = rng.choice(["Greatest Hits", f"{title} - Single", "Live at Somewhere", "Deluxe Edition"])
                suffix = " (Live)" if album.startswith("Live") else ""
                path = f"Music\\{artist}\\{album}\\{rng.randint(1, 12):02d} - {title}{suffix}.{ext}"
                files.append((path, rate * duration, attrs))
            locked = [(f"Private\\{artist}\\{title}.flac", 30 * MB, {1: 200})] if rng.random() < 0.3 else []
            msg = search_response(token, user, files, free=rng.random() < 0.6, speed=rng.randint(50_000, 8_000_000),
                                  queue=rng.randint(0, 40), locked_files=locked)
            self.events.emit("file-search-response", msg)


def make_samples(directory):
    os.makedirs(directory, exist_ok=True)
    good = os.path.join(directory, "good.flac")
    fake = os.path.join(directory, "fake.flac")
    if not os.path.exists(good):
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                        "anoisesrc=color=pink:sample_rate=44100:amplitude=0.3:duration=12", "-ac", "2",
                        "-sample_fmt", "s16", "-metadata", "title=Dev Sample", good], check=True)
    if not os.path.exists(fake):
        mp3 = fake + ".mp3"
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", good, "-b:a", "128k", mp3], check=True)
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", mp3, "-sample_fmt", "s16", fake], check=True)
        os.unlink(mp3)
    return {"good": good, "fake": fake}


def make_library(library, hdd_music):
    """A simulated SSD collection (with an old SoulSync-Test inside) and an HDD music folder."""
    samples = os.path.join(os.path.dirname(library), "samples")
    good = make_samples(samples)["good"]
    for root, artist, album, title in (
            (library, "Radiohead", "In Rainbows", "Nude"), (hdd_music, "Radiohead", "OK Computer", "Airbag"),
            (library, "Joji", "BALLADS 1", "SLOW DANCING IN THE DARK"), (library, "Adele", None, "Hello"),
            (os.path.join(library, "SoulSync-Test"), "Ed Sheeran", "Divide", "Supermarket Flowers"),
            (hdd_music, "Slowdive", "Souvlaki", "Alison")):
        folder = os.path.join(root, artist, album) if album else os.path.join(root, artist)
        os.makedirs(folder, exist_ok=True)
        target = os.path.join(folder, f"{title}.flac")
        if not os.path.exists(target):
            subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", good, "-metadata", f"artist={artist}",
                            "-metadata", f"album={album or ''}", "-metadata", f"title={title}", "-c", "copy",
                            target], check=True)
    marker = os.path.join(library, "SoulSync-Test", ".soulsync-root")
    if not os.path.exists(marker):
        with open(marker, "w", encoding="utf-8") as handle:
            handle.write("simulated\n")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dir", required=True, help="Scratch folder for the simulated server")
    parser.add_argument("--port", type=int, default=47811)
    parser.add_argument("--fast", action="store_true", help="short searches and outage pauses")
    args = parser.parse_args()
    if args.fast:
        searchhealth.PAUSES_S = (2, 2, 3, 3)

    base = os.path.abspath(args.dir)
    library = os.path.join(base, "ssd", "soulseek")
    hdd = os.path.join(base, "hdd")
    hdd_music = os.path.join(hdd, "Music")
    make_library(library, hdd_music)
    samples = make_samples(os.path.join(base, "samples"))
    incomplete = os.path.join(base, "incomplete")
    os.makedirs(incomplete, exist_ok=True)

    events = DevEvents()
    core = FakeCore(incomplete)
    probe = FakeProbe({hdd: ("uuid:hdd", "hdd")})
    service = Service(core, events, data_dir=os.path.join(base, "data"), probe=probe)
    service.settings._values["api_port"] = args.port
    service.settings.update({"library_roots": [library, hdd_music],
                             "dest_root": os.path.join(hdd_music, "SoulSync-Test"), "search_wait_s": 6.0,
                             "search_interval_s": 3.0, "queue_timeout_min": 1.0, "stall_timeout_min": 1.0},
                            from_api=False)
    if args.fast:
        service.settings._values.update(search_wait_s=2.0, search_interval_s=1.0, queue_timeout_min=0.1)     # below the allowed minimum
    service.start()
    simulator = Simulator(core, events, service, samples)
    print(f"TOKEN={service.token}", flush=True)
    print(f"URL=http://127.0.0.1:{args.port}", flush=True)

    def toggle_hdd(*_):
        if os.path.realpath(hdd) in probe.mounts:
            probe.unmount(hdd)
            print("simulated HDD unplugged", flush=True)
        else:
            probe.mount(hdd)
            print("simulated HDD plugged in", flush=True)

    def toggle_outage(*_):
        simulator.outage = not simulator.outage
        print("simulated Soulseek " + ("delivers no results" if simulator.outage else "delivers results"), flush=True)

    signal.signal(signal.SIGUSR1, toggle_hdd)
    signal.signal(signal.SIGUSR2, toggle_outage)
    signal.signal(signal.SIGTERM, signal.default_int_handler)      # clean up like after Ctrl+C
    busy = []            # how long each round of the "Nicotine+ main thread" took
    stop = threading.Event()
    try:
        while not stop.is_set():
            began = time.perf_counter()
            events.run_pending()
            busy.append((time.perf_counter() - began) * 1000)
            simulator.tick()
            time.sleep(0.1)
    except KeyboardInterrupt:
        pass
    finally:
        service.stop()
        if busy:
            busy.sort()
            print(f"MAIN THREAD busy per round: median {busy[len(busy) // 2]:.1f} ms, "
                  f"p99 {busy[len(busy) * 99 // 100]:.1f} ms, max {busy[-1]:.1f} ms ({len(busy)} rounds)", flush=True)


if __name__ == "__main__":
    main()
