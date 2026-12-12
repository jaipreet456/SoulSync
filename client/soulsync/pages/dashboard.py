"""Dashboard: quick actions and an overview of server, storage, downloads and library."""

from gi.repository import Gtk

from .. import formatting as fmt
from ..widgets import InfoCard, StatCard, kv_row
from .base import Page


class DashboardPage(Page):
    title = "Dashboard"
    subtitle = "Overview"

    def __init__(self, window):
        super().__init__(window)
        self._status = None
        self._ticks = 0

        outer = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18)
        box.add_css_class("page-pad")
        clamp = _clamp(box, 1100)
        outer.set_child(clamp)
        self.widget = outer

        # Hero with the two primary actions
        hero = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)
        hero.add_css_class("hero")
        hero_title = Gtk.Label(label="What do you want to listen to?", xalign=0)
        hero_title.add_css_class("hero-title")
        hero.append(hero_title)

        actions = Gtk.Box(spacing=12, homogeneous=True)
        search_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        search_box.append(_caption("Search Soulseek through your server"))
        self.search_entry = Gtk.SearchEntry(placeholder_text="Artist, album or track…", hexpand=True)
        self.search_entry.add_css_class("search-big")
        self.search_entry.connect("activate", self._on_search)
        search_box.append(self.search_entry)

        playlist_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        playlist_box.append(_caption("Sync a public Apple Music playlist"))
        row = Gtk.Box(spacing=6)
        self.playlist_entry = Gtk.Entry(placeholder_text="https://music.apple.com/…/playlist/…", hexpand=True)
        self.playlist_entry.connect("activate", self._on_playlist)
        go = Gtk.Button(icon_name="go-next-symbolic", tooltip_text="Load playlist")
        go.add_css_class("suggested-action")
        go.connect("clicked", self._on_playlist)
        row.append(self.playlist_entry)
        row.append(go)
        playlist_box.append(row)

        actions.append(search_box)
        actions.append(playlist_box)
        hero.append(actions)
        box.append(hero)

        # Stat strip
        stats = Gtk.Box(spacing=10, homogeneous=True)
        self.stat_active = StatCard("Downloading", css="accent")
        self.stat_queued = StatCard("Queued")
        self.stat_done = StatCard("Completed", css="good")
        self.stat_failed = StatCard("Failed / rejected", css="bad")
        self.stat_jobs = StatCard("Playlist jobs running")
        for card in (self.stat_active, self.stat_queued, self.stat_done, self.stat_failed, self.stat_jobs):
            stats.append(card)
        box.append(stats)

        # Cards
        flow = Gtk.FlowBox(selection_mode=Gtk.SelectionMode.NONE, column_spacing=14, row_spacing=14,
                           min_children_per_line=1, max_children_per_line=3, homogeneous=True)
        box.append(flow)

        self.server_card = InfoCard("Server", "network-server-symbolic")
        self.kv_conn = kv_row("Connection", "—")
        self.kv_soulseek = kv_row("Soulseek", "—")
        self.kv_nicotine = kv_row("Nicotine+", "—")
        self.kv_bridge = kv_row("SoulSync Bridge", "—")
        for row_ in (self.kv_conn, self.kv_soulseek, self.kv_nicotine, self.kv_bridge):
            self.server_card.body.append(row_)
        flow.append(self.server_card)

        self.storage_card = InfoCard("Storage", "drive-harddisk-symbolic")
        self.space_bar = Gtk.LevelBar(min_value=0, max_value=1)
        self.space_bar.add_css_class("space-bar")
        self.kv_free = kv_row("Free space", "—")
        self.kv_min = kv_row("Safety minimum", "—")
        self.kv_dest = kv_row("Download folder", "—")
        self.kv_dest_drive = kv_row("Download drive", "—")
        self.space_note = Gtk.Label(xalign=0, wrap=True)
        self.space_note.add_css_class("caption")
        for widget in (self.space_bar, self.kv_free, self.kv_min, self.kv_dest, self.kv_dest_drive, self.space_note):
            self.storage_card.body.append(widget)
        flow.append(self.storage_card)

        self.library_card = InfoCard("Library", "folder-music-symbolic")
        self.kv_lib_files = kv_row("All drives", "—")
        self.kv_lib_size = kv_row("Size", "—")
        self.kv_test_files = kv_row("Downloaded by SoulSync", "—")
        self.kv_lib_state = kv_row("Index", "—")
        for row_ in (self.kv_lib_files, self.kv_lib_size, self.kv_test_files, self.kv_lib_state):
            self.library_card.body.append(row_)
        self.drive_rows = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self.library_card.body.append(self.drive_rows)
        open_lib = Gtk.Button(label="Browse library", halign=Gtk.Align.START)
        open_lib.add_css_class("flat")
        open_lib.connect("clicked", lambda *_: self.window.navigate("library"))
        self.library_card.body.append(open_lib)
        flow.append(self.library_card)

    # Actions #

    def _on_search(self, entry):
        text = entry.get_text().strip()
        if text:
            page = self.window.navigate("search")
            page.run_search(text)
            entry.set_text("")

    def _on_playlist(self, *_args):
        url = self.playlist_entry.get_text().strip()
        if url:
            page = self.window.navigate("playlist")
            page.load_url(url)
            self.playlist_entry.set_text("")

    # Refresh #

    def on_show(self):
        self._refresh()

    def on_tick(self):
        self._ticks += 1
        if self._ticks % 3 == 0:
            self._refresh()

    def on_connection_changed(self, connected):
        self.kv_conn.value.set_text(self.window.connection.message)
        if connected and self.window.current == "dashboard":
            self._refresh()

    def _refresh(self):
        self.call(lambda api: api.status(), self._apply, quiet=True)

    def _apply(self, status):
        self._status = status
        nicotine = status.get("nicotine") or {}
        self.kv_conn.value.set_text(self.window.connection.message)
        if nicotine.get("logged_in"):
            self.kv_soulseek.value.set_text(f"Online as {nicotine.get('username')}")
        elif nicotine.get("logged_in") is False:
            self.kv_soulseek.value.set_text("Offline (Nicotine+ is not logged in)")
        else:
            self.kv_soulseek.value.set_text(nicotine.get("error") or "Unknown")
        self.kv_nicotine.value.set_text(status.get("nicotine_version") or "—")
        self.kv_bridge.value.set_text(f"v{status.get('version')} · up {fmt.eta(status.get('uptime'))}")

        space = status.get("space") or {}
        free, minimum = space.get("free"), space.get("min_free") or 0
        if free is not None:
            # Show how far above the minimum we are (10x the minimum = full bar)
            self.space_bar.set_value(max(0.0, min(1.0, (free - minimum) / max(minimum * 3, 1))))
            self.kv_free.value.set_text(fmt.size(free))
            usable = max(0, free - minimum - (space.get("reserved") or 0))
            note = f"About {fmt.size(usable)} can still be downloaded before the safety minimum."
            if space.get("low"):
                note = "Free space is below the safety minimum: new downloads are on hold."
            self.space_note.set_text(note)
        self.kv_min.value.set_text(fmt.size(minimum))
        self.kv_dest.value.set_text(status.get("dest_root") or "—")
        self.kv_dest.value.set_tooltip_text(status.get("dest_root"))
        destination = status.get("destination") or {}
        if destination.get("online"):
            self.kv_dest_drive.value.set_text(f"{destination.get('label') or 'Drive'} · available")
        else:
            self.kv_dest_drive.value.set_text(f"{destination.get('label') or 'Drive'} · unavailable")
            self.space_note.set_text("Downloads are waiting: " + (destination.get("message") or "drive unavailable"))
        if status.get("dest_problems"):
            self.space_note.set_text("Destination problem: " + " ".join(status["dest_problems"]))

        library = status.get("library") or {}
        self.kv_lib_files.value.set_text(f"{library.get('files', 0)} tracks · {library.get('artists', 0)} artists · "
                                         f"{library.get('albums', 0)} albums")
        self.kv_lib_size.value.set_text(fmt.size(library.get("bytes")))
        self.kv_test_files.value.set_text(f"{library.get('soulsync_files', 0)} tracks")
        child = self.drive_rows.get_first_child()
        while child is not None:
            self.drive_rows.remove(child)
            child = self.drive_rows.get_first_child()
        for drive in library.get("drives") or []:
            state_text = {"online": "available", "offline": "unavailable", "suspect": "check needed",
                          "error": "scan error"}.get(drive.get("state"), drive.get("state") or "")
            text = f"{drive['files']} tracks · {fmt.size(drive['bytes'])} · {state_text}"
            if drive.get("free") is not None:
                text += f" · {fmt.size(drive['free'])} free"
            row_ = kv_row(drive.get("label") or "Drive", text)
            row_.set_tooltip_text("\n".join(root["path"] for root in drive.get("roots") or []))
            self.drive_rows.append(row_)
        state = library.get("state")
        self.kv_lib_state.value.set_text(
            f"Scanning… {library.get('scan_progress', 0)} files" if state == "scanning"
            else f"Updated {fmt.ago(library.get('last_scan'))}" if state == "ready" else state or "—")

        counts = status.get("downloads") or {}
        self.stat_active.set_value(counts.get("downloading", 0) + counts.get("processing", 0))
        self.stat_queued.set_value(counts.get("queued", 0) + counts.get("waiting_space", 0) +
                                   counts.get("waiting_drive", 0) +
                                   counts.get("retrying", 0) + counts.get("paused", 0))
        self.stat_done.set_value(counts.get("completed", 0))
        self.stat_failed.set_value(counts.get("failed", 0) + counts.get("rejected", 0))
        self.stat_jobs.set_value((status.get("jobs") or {}).get("running", 0))


def _caption(text):
    label = Gtk.Label(label=text, xalign=0)
    label.add_css_class("dim-label")
    return label


def _clamp(child, width):
    from gi.repository import Adw  # pylint: disable=import-outside-toplevel
    return Adw.Clamp(maximum_size=width, tightening_threshold=width - 100, child=child)
