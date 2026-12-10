"""Read-only browser for the existing collection and SoulSync-Test."""

from gi.repository import Adw, GLib, Gtk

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


class LibraryPage(Page):
    title = "Library"
    subtitle = "Read-only view of the server's music"

    def __init__(self, window):
        super().__init__(window)
        self.source = "library"
        self.artist = None
        self._search_timer = None
        self._stats = {}

        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.widget = root

        bar = Gtk.Box(spacing=10)
        bar.add_css_class("toolbar-row")
        self.toggles = Adw.ToggleGroup()
        self.toggles.add(Adw.Toggle(name="library", label="My collection"))
        self.toggles.add(Adw.Toggle(name="soulsync", label="SoulSync-Test"))
        self.toggles.set_active_name("library")
        self.toggles.connect("notify::active-name", self._on_source)
        bar.append(self.toggles)
        self.search = Gtk.SearchEntry(placeholder_text="Search title, artist, album…", hexpand=True)
        self.search.connect("search-changed", self._on_search_changed)
        bar.append(self.search)
        self.stats_label = Gtk.Label(xalign=1)
        self.stats_label.add_css_class("dim-label")
        bar.append(self.stats_label)
        root.append(bar)

        paned = Gtk.Paned(orientation=Gtk.Orientation.HORIZONTAL, position=270, vexpand=True)
        self.artists_table = DataTable([
            Column("Artist", lambda d: d["name"], sort=lambda d: d["name"].lower(), expand=True),
            Column("Tracks", lambda d: str(d["tracks"]), sort=lambda d: d["tracks"], width=60, xalign=1,
                   monospace=True),
        ], multi=False, on_selection_changed=self._on_artist)
        paned.set_start_child(self.artists_table)

        self.tracks_table = DataTable([
            Column("Title", lambda d: d.get("title") or "", sort=lambda d: (d.get("title") or "").lower(),
                   expand=True, width=200, tooltip=lambda d: d["path"]),
            Column("Artist", lambda d: d.get("artist") or "", sort=lambda d: (d.get("artist") or "").lower(),
                   width=170),
            Column("Album", lambda d: d.get("album") or "", sort=lambda d: (d.get("album") or "").lower(), width=190),
            Column("Quality", _quality, sort=lambda d: ((d.get("bit_depth") or 0), d.get("sample_rate") or 0),
                   kind="badge", width=120, css=_quality_css),
            Column("Length", lambda d: fmt.duration(d.get("duration")), sort=lambda d: d.get("duration"), width=70,
                   xalign=1, monospace=True),
            Column("Size", lambda d: fmt.size(d.get("size")), sort=lambda d: d.get("size"), width=85, xalign=1,
                   monospace=True),
            Column("Path", lambda d: d["path"], sort=lambda d: d["path"].lower(), width=220, tooltip=lambda d: d["path"]),
        ], multi=True)
        self.tracks_stack = Gtk.Stack()
        self.tracks_stack.add_named(self.tracks_table, "tracks")
        self.tracks_stack.add_named(empty_state("folder-music-symbolic", "Nothing here yet",
                                                "SoulSync downloads will appear in SoulSync-Test."), "empty")
        paned.set_end_child(self.tracks_stack)
        root.append(paned)

        note = Gtk.Label(xalign=0, wrap=True,
                         label="SoulSync never modifies, moves or deletes anything in your existing collection. "
                               "This view is read-only.")
        note.add_css_class("caption")
        note.add_css_class("dim-label")
        note.set_margin_start(14)
        note.set_margin_end(14)
        note.set_margin_top(6)
        note.set_margin_bottom(8)
        root.append(note)

    def header_widgets(self):
        rescan = Gtk.Button(icon_name="view-refresh-symbolic", tooltip_text="Rescan library on the server")
        rescan.connect("clicked", lambda *_: self._rescan())
        return [rescan]

    # Loading #

    def on_show(self):
        self._load_artists()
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
            part = stats.get(self.source) or {}
            text = f"{part.get('files', 0)} tracks · {part.get('artists', 0)} artists · {fmt.size(part.get('bytes'))}"
            if stats.get("state") == "scanning":
                text = f"Scanning… {stats.get('scan_progress', 0)} files"
            self.stats_label.set_text(text)
            if previous == "scanning" and stats.get("state") == "ready":
                self._load_artists()

        self.call(lambda api: api.library_stats(), done, quiet=True)

    def _load_artists(self):
        source = self.source

        def done(payload):
            if source != self.source:
                return
            artists = payload.get("artists") or []
            self.artists_table.set_rows((artist["name"], artist) for artist in artists)
            self._load_tracks()

        self.call(lambda api: api.library_artists(source), done, quiet=True)

    def _load_tracks(self):
        source, artist = self.source, self.artist
        query = self.search.get_text().strip() or None

        def done(payload):
            if (source, artist) != (self.source, self.artist):
                return
            tracks = payload.get("tracks") or []
            self.tracks_table.set_rows((track["path"], track) for track in tracks)
            self.tracks_stack.set_visible_child_name("tracks" if tracks else "empty")

        self.call(lambda api: api.library_tracks(source, artist=artist, query=query, limit=5000), done, quiet=True)

    # Events #

    def _on_source(self, *_args):
        self.source = self.toggles.get_active_name() or "library"
        self.artist = None
        self.artists_table.clear()
        self.tracks_table.clear()
        self._load_artists()
        self._load_stats()

    def _on_artist(self):
        selected = self.artists_table.selected()
        self.artist = selected[0]["name"] if selected else None
        self._load_tracks()

    def _on_search_changed(self, *_args):
        if self._search_timer:
            GLib.source_remove(self._search_timer)
        self._search_timer = GLib.timeout_add(300, self._run_search)

    def _run_search(self):
        self._search_timer = None
        if self.search.get_text().strip():
            self.artist = None
            self.artists_table.unselect_all()
        self._load_tracks()
        return False

    def _rescan(self):
        def done(result):
            self.toast("Library rescan started" if result.get("started") else "A rescan is already running")
            self._stats["state"] = "scanning"

        self.call(lambda api: api.library_rescan(), done)
