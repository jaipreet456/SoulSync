#!/usr/bin/env python3
"""Developer tool: drive the client against a dev bridge and save PNG snapshots of each page.

    SOULSYNC_TOKEN=... SOULSYNC_DIRECT_URL=http://127.0.0.1:47811 \\
        python3 scripts/snapshot_ui.py OUTPUT_DIR [PLAYLIST_HTML]
"""

import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "client"))

import gi  # noqa: E402

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Gio, GLib, Graphene, Gtk  # noqa: E402

from soulsync import applemusic  # noqa: E402
from soulsync.app import SoulSyncApp  # noqa: E402


def save_png(window, path):
    widget = window
    width, height = widget.get_width(), widget.get_height()
    paintable = Gtk.WidgetPaintable.new(widget)
    snapshot = Gtk.Snapshot()
    paintable.snapshot(snapshot, width, height)
    node = snapshot.to_node()
    if node is None:
        print("empty node for", path)
        return
    texture = window.get_renderer().render_texture(node, Graphene.Rect().init(0, 0, width, height))
    texture.save_to_png(path)
    print("saved", path, flush=True)
    for name, page in window.pages.items():
        minimum = page.widget.measure(Gtk.Orientation.HORIZONTAL, -1)[0]
        if minimum > 900:
            print(f"  wide page {name}: min width {minimum}", flush=True)


class WaitUntil:
    """A step that waits (polling once a second) until *predicate* is true, then continues."""

    def __init__(self, predicate, timeout=60):
        self.predicate, self.left = predicate, timeout

    def start(self, then):
        def poll():
            if self.predicate() or self.left <= 0:
                if self.left <= 0:
                    print("wait timed out", flush=True)
                then()
                return False
            self.left -= 1
            return True

        GLib.timeout_add(1000, poll)


def main():
    out = sys.argv[1]
    playlist_html = sys.argv[2] if len(sys.argv) > 2 else None
    os.makedirs(out, exist_ok=True)
    app = SoulSyncApp()
    # A separate instance: never hand the run over to a SoulSync window that is already open
    app.set_flags(app.get_flags() | Gio.ApplicationFlags.NON_UNIQUE)
    steps = []

    def step(delay, func):
        steps.append((delay, func))

    def win():
        return app.window

    step(3, lambda: save_png(win(), f"{out}/01-dashboard.png"))
    step(0.5, lambda: win().navigate("search").run_search("radiohead nude"))
    step(7, lambda: save_png(win(), f"{out}/02-search.png"))
    step(0.5, lambda: win().pages["search"]._select_best())
    step(0.5, lambda: win().pages["search"]._download())
    step(1, lambda: win().navigate("downloads"))
    step(4, lambda: save_png(win(), f"{out}/03-downloads.png"))

    def show_playlist():
        page = win().navigate("playlist")
        if playlist_html:
            playlist = applemusic.parse_page(open(playlist_html, encoding="utf-8").read())
            playlist["tracks"] = playlist["tracks"][:12]
        else:
            playlist = {"name": "Snapshot playlist", "curator": "SoulSync", "tracks": []}
        playlist.update({"url": "https://music.apple.com/us/playlist/x/pl.test", "storefront": "us"})
        extra = [("Supermarket Flowers", "Ed Sheeran", "÷ (Deluxe)"), ("Nude", "Radiohead", "In Rainbows"),
                 ("Airbag (Remastered 2017)", "Radiohead", "OK Computer OKNOTOK"),
                 ("Alison - Live", "Slowdive", "Live"), ("Tag Title", "Tag Artist", "Tag Album")]
        for position, (title, artist, album) in enumerate(extra):
            playlist["tracks"].insert(position, {"title": title, "artists": [artist], "artist": artist,
                                                 "album": album, "duration_ms": 12000, "position": position})
        repeat = dict(playlist["tracks"][1])
        playlist["tracks"].append(repeat)
        for position, track in enumerate(playlist["tracks"]):
            track["position"] = position + 1
            track.setdefault("apple_id", str(5000 + position))
        repeat["apple_id"] = playlist["tracks"][1]["apple_id"]
        applemusic._mark_duplicates(playlist["tracks"])
        # As if Apple's public page had cut the playlist short (no developer token)
        tracks = playlist["tracks"]
        playlist["import"] = applemusic._report(
            "page", tracks, at_least=len(tracks) + 1, next_offset=len(tracks),
            note=f"Apple's public page only lists the first {len(tracks)} tracks of this playlist and does not say "
                 f"how many there are in total. {applemusic.TOKEN_HINT}")
        playlist["artwork"] = None
        page._show_playlist(playlist)

    step(0.5, show_playlist)
    step(4, lambda: save_png(win(), f"{out}/04-playlist.png"))
    step(0.5, lambda: win().pages["playlist"]._start_sync())          # incomplete import: asks first
    step(1.5, lambda: save_png(win(), f"{out}/04b-incomplete-warning.png"))

    def analyze_anyway():
        page = win().pages["playlist"]
        dialog = win().get_visible_dialog()
        if dialog is not None:
            dialog.force_close()
        page._create_job(page.playlist)

    step(0.5, analyze_anyway)
    step(5, lambda: save_png(win(), f"{out}/05-review-analyzing.png"))

    def select_category(category):
        review = win().pages["playlist"].review
        model = review.table.sort_model
        for index in range(model.get_n_items()):
            if model.get_item(index).data["category"] == category:
                review.table.selection.select_item(index, True)
                return

    def set_reserve(gb):
        win().call(lambda api: api.update_settings({"min_free_gb": gb}), lambda _r: win().pages["playlist"].review
                   .refresh())

    def review_ready():
        review = win().pages["playlist"].review
        return bool(review.plan) and review.plan["job"]["status"] == "review"

    step(1, WaitUntil(review_ready, timeout=90))
    step(1, lambda: select_category("download"))
    step(2, lambda: save_png(win(), f"{out}/05b-review-candidates.png"))
    step(0.5, lambda: select_category("possible"))
    step(2, lambda: save_png(win(), f"{out}/05c-review-possible.png"))
    step(0.5, lambda: set_reserve(1000))          # simulate "not enough space" on the dev bridge only
    step(4, lambda: save_png(win(), f"{out}/05d-review-no-space.png"))
    step(0.5, lambda: set_reserve(5))
    step(3, lambda: save_png(win(), f"{out}/05d2-review-incomplete-blocked.png"))
    step(0.2, lambda: print("CHECK download enabled before accepting:",
                            win().pages["playlist"].review.download_button.get_sensitive()))
    step(0.5, lambda: win().pages["playlist"].review.accept_incomplete.set_active(True))
    step(1, lambda: save_png(win(), f"{out}/05d3-review-incomplete-accepted.png"))
    step(0.2, lambda: print("CHECK download enabled after accepting:",
                            win().pages["playlist"].review.download_button.get_sensitive()))
    step(3, lambda: win().pages["playlist"].review._do_confirm())
    step(6, lambda: save_png(win(), f"{out}/05e-after-confirm.png"))

    step(0.5, lambda: win().navigate("library"))
    step(3, lambda: save_png(win(), f"{out}/06-library.png"))
    step(0.5, lambda: win().pages["library"].tracks_table.selection.select_item(0, True))
    step(2, lambda: save_png(win(), f"{out}/06b-library-details.png"))
    step(0.5, lambda: win().pages["library"].toggles.set_active_name("albums"))
    step(2, lambda: save_png(win(), f"{out}/06c-library-albums.png"))
    step(0.5, lambda: win().navigate("settings"))
    step(3, lambda: save_png(win(), f"{out}/07-settings.png"))
    step(0.5, lambda: win().navigate("downloads"))
    step(3, lambda: save_png(win(), f"{out}/08-downloads-later.png"))
    step(1, app.quit)

    def run_steps(index=0):
        if index >= len(steps):
            return False
        delay, func = steps[index]

        def fire():
            try:
                func()
            except Exception as error:  # pylint: disable=broad-except
                import traceback
                traceback.print_exc()
                print("step failed:", error, flush=True)
            run_steps(index + 1)
            return False

        if isinstance(func, WaitUntil):
            func.start(lambda: run_steps(index + 1))
            return False
        GLib.timeout_add(int(delay * 1000), fire)
        return False

    app.connect("activate", lambda *_: run_steps())
    app.run([sys.argv[0]])


if __name__ == "__main__":
    main()
