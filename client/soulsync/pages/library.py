"""One combined, read-only browser for the music on every library drive."""

from gi.repository import Adw, Gdk, GLib, Gtk, Pango

from .. import formatting as fmt
from ..widgets import Column, DataTable, empty_state
from .base import Page


def _quality(data):
    ext = (data.get("ext") or "").upper()
    if data.get("ext") in ("dsf", "dff"):
        return "DSD"
    if data.get("bit_depth") and data.get("sample_rate"):
        return f"{ext} {data['bit_depth']}/{data['sample_rate'] / 1000:g}"
    if data.get("bitrate"):
        return f"{ext} {data['bitrate']} kbps"
    return ext


def _quality_css(data):
    if data.get("ext") in ("dsf", "dff"):
        return ["q-dsd"]
    if (data.get("bit_depth") or 0) >= 24 or (data.get("sample_rate") or 0) > 48000:
        return ["q-hires"]
    if data.get("ext") in ("flac", "wav", "aiff", "aif", "ape", "wv", "alac"):
        return ["q-lossless"]
    return ["q-lossy"]


def _location(data):
    location = data.get("location") or ""
    return location if data.get("online", True) else f"{location} (offline)"


def _location_css(data):
    if not data.get("online", True):
        return ["st-muted"]
    return {"SSD": ["loc-ssd"], "HDD": ["loc-hdd"]}.get(data.get("location"), ["st-active"])


def _locations(data):
    return " + ".join(data.get("locations") or [])


class LibraryPage(Page):
    title = "Library"
    subtitle = "All your music, on every drive (read-only)"

    def __init__(self, window):
        super().__init__(window)
        self.mode = "artists"
        self.artist = None
        self.album = None
        self._search_timer = None
        self._stats = {}
        self._detail_id = None

        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.widget = root

        self.banner = Adw.Banner(revealed=False, button_label="Rescan")
        self.banner.connect("button-clicked", lambda *_: self._on_banner_button())
        self._suspect_root = None
        root.append(self.banner)

        bar = Gtk.Box(spacing=10)
        bar.add_css_class("toolbar-row")
        self.toggles = Adw.ToggleGroup()
        self.toggles.add(Adw.Toggle(name="artists", label="Artists"))
        self.toggles.add(Adw.Toggle(name="albums", label="Albums"))
        self.toggles.set_active_name("artists")
        self.toggles.connect("notify::active-name", self._on_mode)
        bar.append(self.toggles)
        self.search = Gtk.SearchEntry(placeholder_text="Search title, artist, album…", hexpand=True,
                                      width_chars=14)
        self.search.connect("search-changed", self._on_search_changed)
        bar.append(self.search)
        self.stats_label = Gtk.Label(xalign=1, ellipsize=Pango.EllipsizeMode.END, max_width_chars=60,
                                     width_chars=12)
        self.stats_label.add_css_class("dim-label")
        bar.append(self.stats_label)
        root.append(bar)

        paned = Gtk.Paned(orientation=Gtk.Orientation.HORIZONTAL, position=290, vexpand=True)
        self.artists_table = DataTable([
            Column("Artist", lambda d: d["name"], sort=lambda d: d["name"].lower(), expand=True),
            Column("Tracks", lambda d: str(d["tracks"]), sort=lambda d: d["tracks"], width=60, xalign=1,
                   monospace=True),
            Column("Drive", _locations, sort=_locations, width=80),
        ], multi=False, on_selection_changed=self._on_side_selected)
        self.albums_table = DataTable([
            Column("Album", lambda d: d["name"], sort=lambda d: d["name"].lower(), expand=True,
                   tooltip=lambda d: f"{d['artist']} – {d['name']}" + (f" ({d['year']})" if d.get("year") else "")),
            Column("Artist", lambda d: d["artist"], sort=lambda d: d["artist"].lower(), width=110),
            Column("Drive", _locations, sort=_locations, width=80),
        ], multi=False, on_selection_changed=self._on_side_selected)
        self.side_stack = Gtk.Stack()
        self.side_stack.add_named(self.artists_table, "artists")
        self.side_stack.add_named(self.albums_table, "albums")
        paned.set_start_child(self.side_stack)

        self.tracks_table = DataTable([
            Column("Title", lambda d: d.get("title") or "", sort=lambda d: (d.get("title") or "").lower(),
                   expand=True, width=200, tooltip=lambda d: d["path"]),
            Column("Artist", lambda d: d.get("artist") or "", sort=lambda d: (d.get("artist") or "").lower(),
                   width=160),
            Column("Album", lambda d: d.get("album") or "", sort=lambda d: (d.get("album") or "").lower(), width=180),
            Column("#", lambda d: str(d.get("track") or ""), sort=lambda d: ((d.get("disc") or 0), d.get("track") or 0),
                   width=40, xalign=1, monospace=True),
            Column("Quality", _quality, sort=lambda d: ((d.get("bit_depth") or 0), d.get("sample_rate") or 0),
                   kind="badge", width=120, css=_quality_css),
            Column("Length", lambda d: fmt.duration(d.get("duration")), sort=lambda d: d.get("duration"), width=70,
                   xalign=1, monospace=True),
            Column("Size", lambda d: fmt.size(d.get("size")), sort=lambda d: d.get("size"), width=85, xalign=1,
                   monospace=True),
            Column("Storage", _location, sort=_location, kind="badge", width=95, css=_location_css,
                   tooltip=lambda d: d["path"]),
            Column("Path", lambda d: d["path"], sort=lambda d: d["path"].lower(), width=260,
                   tooltip=lambda d: d["path"]),
        ], multi=True, on_selection_changed=self._on_track_selected)
        self.tracks_stack = Gtk.Stack()
        self.tracks_stack.add_named(self.tracks_table, "tracks")
        self.tracks_stack.add_named(empty_state("folder-music-symbolic", "No tracks",
                                                "Nothing matches, or the library is still being scanned."), "empty")

        self.details = self._build_details()
        right = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        right.append(self.tracks_stack)
        self.tracks_stack.set_vexpand(True)
        right.append(self.details)
        paned.set_end_child(right)
        root.append(paned)

        note = Gtk.Label(xalign=0, wrap=True,
                         label="SoulSync never modifies, moves or deletes anything in your music folders. "
                               "Tracks on every drive are shown together; Storage shows where each file really is.")
        note.add_css_class("caption")
        note.add_css_class("dim-label")
        note.set_margin_start(14)
        note.set_margin_end(14)
        note.set_margin_top(6)
        note.set_margin_bottom(8)
        root.append(note)

    def _build_details(self):
        """Details of the selected track, below the list (fits narrow windows too)."""
        revealer = Gtk.Revealer(transition_type=Gtk.RevealerTransitionType.SLIDE_UP, reveal_child=False)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        box.add_css_class("page-pad")
        box.add_css_class("track-details")
        grid = Gtk.Grid(column_spacing=14, row_spacing=4)
        self.detail_values = {}
        keys = ("Title", "Artist", "Album", "Track", "Year", "ISRC", "Format", "Quality", "Bitrate", "Length",
                "Size", "Storage", "Drive status", "Downloaded by SoulSync")
        half = (len(keys) + 1) // 2
        for index, key in enumerate(keys):
            column, row = (0, index) if index < half else (2, index - half)
            name = Gtk.Label(label=key, xalign=0)
            name.add_css_class("dim-label")
            value = Gtk.Label(xalign=0, hexpand=True, selectable=True, ellipsize=Pango.EllipsizeMode.END,
                              max_width_chars=40, width_chars=8)
            grid.attach(name, column, row, 1, 1)
            grid.attach(value, column + 1, row, 1, 1)
            self.detail_values[key] = value
        box.append(grid)
        path_row = Gtk.Box(spacing=10)
        path_title = Gtk.Label(label="Full path", xalign=0, valign=Gtk.Align.START)
        path_title.add_css_class("dim-label")
        self.detail_path = Gtk.Label(xalign=0, hexpand=True, wrap=True, selectable=True, width_chars=10)
        self.detail_path.set_wrap_mode(Pango.WrapMode.CHAR)   # long paths without spaces
        self.detail_path.add_css_class("monospace")
        copy = Gtk.Button(icon_name="edit-copy-symbolic", tooltip_text="Copy path", valign=Gtk.Align.START)
        copy.add_css_class("flat")
        copy.connect("clicked", lambda *_: self._copy_path())
        path_row.append(path_title)
        path_row.append(self.detail_path)
        path_row.append(copy)
        box.append(path_row)
        revealer.set_child(box)
        return revealer

    def header_widgets(self):
        rescan = Gtk.Button(icon_name="view-refresh-symbolic", tooltip_text="Rescan all library drives on the server")
        rescan.connect("clicked", lambda *_: self._rescan())
        return [rescan]

    # Loading #

    def on_show(self):
        self._load_side()
        self._load_stats()

    def on_connection_changed(self, connected):
        if connected and self.window.current == "library":
            self.on_show()

    def on_tick(self):
        if self._stats.get("state") == "scanning":
            self._load_stats()

    def _load_stats(self):
        def done(stats):
            previous = self._stats.get("state")
            self._stats = stats
            per_drive = " · ".join(f"{drive['label']} {drive['files']}" for drive in stats.get("drives") or [])
            text = (f"{stats.get('files', 0)} tracks · {stats.get('artists', 0)} artists · "
                    f"{stats.get('albums', 0)} albums · {fmt.size(stats.get('bytes'))}")
            if per_drive:
                text += f"   ({per_drive})"
            if stats.get("state") == "scanning":
                text = f"Scanning… {stats.get('scan_progress', 0)} files"
            self.stats_label.set_text(text)
            self._update_banner(stats)
            if previous == "scanning" and stats.get("state") == "ready":
                self._load_side()

        self.call(lambda api: api.library_stats(), done, quiet=True)

    def _update_banner(self, stats):
        problems = []
        self._suspect_root = None
        for drive in stats.get("drives") or []:
            if drive.get("state") == "offline":
                problems.append(f"The {drive['label']} is unavailable — its {drive['files']} tracks are shown "
                                "from the last scan and still count as “already in library”.")
            elif drive.get("state") == "suspect":
                root = next((r for r in drive.get("roots") or [] if r.get("state") == "suspect"), {})
                problems.append(f"{drive['label']}: {root.get('message') or 'folder looks incomplete'}")
                self._suspect_root = self._suspect_root or root.get("path")
            elif drive.get("state") == "error":
                problems.append(f"{drive['label']}: could not be scanned")
        self.banner.set_title(" ".join(problems))
        self.banner.set_button_label("Accept…" if self._suspect_root else "Check again")
        self.banner.set_revealed(bool(problems))

    def _on_banner_button(self):
        if not self._suspect_root:
            self._rescan()
            return
        path = self._suspect_root
        dialog = Adw.AlertDialog(
            heading="Accept the folder as it is now?",
            body=f"{path}\n\nA scan found far fewer files here than before, so no track has been marked "
                 "as removed yet. If the drive is mounted correctly and the files were removed on purpose, "
                 "accept to update the library. Nothing on the drive is changed either way.")
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("accept", "Accept and rescan")
        dialog.set_response_appearance("accept", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response("cancel")
        dialog.set_close_response("cancel")

        def on_response(_dialog, response):
            if response == "accept":
                self._rescan(root=path, accept=True)

        dialog.connect("response", on_response)
        dialog.present(self.widget.get_root())

    def _load_side(self):
        if self.mode == "artists":
            self.call(lambda api: api.library_artists(),
                      lambda payload: self._fill_side(self.artists_table, payload.get("artists") or []), quiet=True)
        else:
            self.call(lambda api: api.library_albums(),
                      lambda payload: self._fill_side(self.albums_table, payload.get("albums") or []), quiet=True)

    def _fill_side(self, table, items):
        if table is self.artists_table:
            table.set_rows((item["key"], item) for item in items)
        else:
            table.set_rows((f"{item['artist_key']}\t{item['key']}", item) for item in items)
        self._load_tracks()

    def _load_tracks(self):
        artist, album = self.artist, self.album
        query = self.search.get_text().strip() or None

        def done(payload):
            if (artist, album) != (self.artist, self.album):
                return
            tracks = payload.get("tracks") or []
            self.tracks_table.set_rows((str(track["id"]), track) for track in tracks)
            self.tracks_stack.set_visible_child_name("tracks" if tracks else "empty")
            self._on_track_selected()

        self.call(lambda api: api.library_tracks(artist=artist, album=album, query=query, limit=5000), done,
                  quiet=True)

    # Events #

    def _on_mode(self, *_args):
        self.mode = self.toggles.get_active_name() or "artists"
        self.side_stack.set_visible_child_name(self.mode)
        self.artist = self.album = None
        self.artists_table.unselect_all()
        self.albums_table.unselect_all()
        self._load_side()

    def _on_side_selected(self):
        table = self.artists_table if self.mode == "artists" else self.albums_table
        selected = table.selected()
        if not selected:
            self.artist = self.album = None
        elif self.mode == "artists":
            self.artist, self.album = selected[0]["key"], None
        else:
            self.artist, self.album = selected[0]["artist_key"], selected[0]["key"]
        self._load_tracks()

    def _on_track_selected(self):
        selected = self.tracks_table.selected()
        if len(selected) != 1:
            self.details.set_reveal_child(False)
            self._detail_id = None
            return
        data = selected[0]
        self._show_details(data)
        if data["id"] != self._detail_id:
            self._detail_id = data["id"]

            def done(track):
                if track.get("id") == self._detail_id:
                    self._show_details(track)

            self.call(lambda api: api.library_track(data["id"]), done, quiet=True)

    def _show_details(self, data):
        drive = data.get("drive") or {}
        values = {
            "Title": data.get("title"), "Artist": data.get("artist"), "Album": data.get("album"),
            "Track": "/".join(str(v) for v in (data.get("disc"), data.get("track")) if v) or "",
            "Year": data.get("year"), "Format": (data.get("ext") or "").upper(), "Quality": _quality(data),
            "Bitrate": f"{data['bitrate']} kbps" if data.get("bitrate") else "",
            "Length": fmt.duration(data.get("duration")), "Size": fmt.size(data.get("size")),
            "ISRC": data.get("isrc"), "Storage": data.get("location"),
            "Drive status": ("Available" if data.get("online", True) else "Unavailable (shown from last scan)")
            + (f" · {fmt.size(drive['free'])} free" if drive.get("free") else ""),
            "Downloaded by SoulSync": "Yes" if data.get("managed") else "No",
        }
        for key, value in values.items():
            self.detail_values[key].set_text(str(value or "—"))
            self.detail_values[key].set_tooltip_text(str(value) if value else None)
        self.detail_path.set_text(data.get("path") or "")
        self.details.set_reveal_child(True)

    def _copy_path(self):
        path = self.detail_path.get_text()
        if path:
            Gdk.Display.get_default().get_clipboard().set(path)
            self.toast("Path copied")

    def _on_search_changed(self, *_args):
        if self._search_timer:
            GLib.source_remove(self._search_timer)
        self._search_timer = GLib.timeout_add(300, self._run_search)

    def _run_search(self):
        self._search_timer = None
        if self.search.get_text().strip():
            self.artist = self.album = None
            self.artists_table.unselect_all()
            self.albums_table.unselect_all()
        self._load_tracks()
        return False

    def _rescan(self, root=None, accept=False):
        def done(result):
            self.toast("Library rescan started" if result.get("started") else "A rescan is already running; "
                       "another one will follow")
            self._stats["state"] = "scanning"

        self.call(lambda api: api.library_rescan(root=root, accept=accept), done)
