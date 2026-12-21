"""Manual search through the server's Nicotine+."""

import time

from gi.repository import Adw, Gtk, Pango

from .. import formatting as fmt
from .. import jobcontrol
from ..widgets import Column, DataTable, empty_state, quality_css
from .base import Page

FORMAT_FILTERS = ["All audio", "Lossless and better", "Hi-Res and DSD", "DSD only", "Lossy only"]
POLL_SECONDS = 300


def _q(data):
    return data.get("quality") or {}


def _bitrate(data):
    quality = _q(data)
    return quality.get("bitrate") or quality.get("eff_kbps")


def _library_text(data):
    found = data.get("library") or {}
    if found.get("status") == "existing":
        return f"Have · {found.get('location')}"
    if found.get("status") == "possible":
        return f"Maybe · {found.get('location')}"
    return ""


def _library_tooltip(data):
    found = data.get("library") or {}
    if not found:
        return None
    text = ("Already in your library" if found["status"] == "existing" else "Possibly already in your library")
    text += f" ({found.get('location')}):\n{found.get('path')}"
    if found.get("reasons"):
        text += "\n" + "; ".join(found["reasons"])
    return text


def _quality_tooltip(data):
    quality = _q(data)
    lines = [quality.get("label", "")]
    if quality.get("eff_kbps"):
        lines.append(f"Effective bitrate from size/length: {quality['eff_kbps']} kbps")
    for flag in quality.get("flags") or []:
        lines.append(f"⚠ {flag}")
    lines.append(f"Quality score: {quality.get('score', 0):.0f}")
    return "\n".join(line for line in lines if line)


class SearchPage(Page):
    title = "Search"
    subtitle = "Soulseek via your server"

    def __init__(self, window):
        super().__init__(window)
        self.search_id = None
        self.search_started = 0
        self.next_index = 0
        self.queued_keys = set()
        self._fetching = False
        self._summary = {}

        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.widget = root

        # Search bar
        bar = Gtk.Box(spacing=8)
        bar.add_css_class("toolbar-row")
        self.entry = Gtk.SearchEntry(placeholder_text="Search for a song, artist or album…", hexpand=True)
        self.entry.connect("activate", lambda entry: self.run_search(entry.get_text()))
        self.search_button = Gtk.Button(label="Search")
        self.search_button.add_css_class("suggested-action")
        self.search_button.connect("clicked", lambda *_: self.run_search(self.entry.get_text()))
        self.stop_button = Gtk.Button(icon_name="media-playback-stop-symbolic", tooltip_text="Stop collecting results",
                                      sensitive=False)
        self.stop_button.connect("clicked", lambda *_: self._stop())
        bar.append(self.entry)
        bar.append(self.search_button)
        bar.append(self.stop_button)
        root.append(bar)

        # Filters
        filters = Gtk.Box(spacing=10)
        filters.add_css_class("filter-bar")
        self.format_filter = Gtk.DropDown.new_from_strings(FORMAT_FILTERS)
        self.format_filter.set_tooltip_text("Format")
        self.format_filter.connect("notify::selected", lambda *_: self._refilter())
        self.free_only = Gtk.CheckButton(label="Free slot only")
        self.free_only.connect("toggled", lambda *_: self._refilter())
        self.hide_locked = Gtk.CheckButton(label="Hide locked", active=window.config.search_hide_locked)
        self.hide_locked.connect("toggled", self._on_hide_locked)
        self.hide_flagged = Gtk.CheckButton(label="Hide suspicious")
        self.hide_flagged.set_tooltip_text("Hide files whose size doesn't match the claimed format")
        self.hide_flagged.connect("toggled", lambda *_: self._refilter())
        self.text_filter = Gtk.SearchEntry(placeholder_text="Filter results…", width_chars=18)
        self.text_filter.connect("search-changed", lambda *_: self._refilter())
        for widget in (self.format_filter, self.free_only, self.hide_locked, self.hide_flagged):
            filters.append(widget)
        spacer = Gtk.Box(hexpand=True)
        filters.append(spacer)
        filters.append(self.text_filter)
        self.spinner = Gtk.Spinner()
        self.status = Gtk.Label(label="", xalign=0, ellipsize=Pango.EllipsizeMode.END)
        self.status.add_css_class("dim-label")
        root.append(filters)

        # Results
        columns = [
            Column("Quality", lambda d: _q(d).get("label", ""), sort=lambda d: _q(d).get("score", 0),
                   kind="badge", width=130, css=lambda d: quality_css(_q(d)), tooltip=_quality_tooltip),
            Column("File", lambda d: d["filename"], sort=lambda d: d["filename"].lower(), expand=True, width=300,
                   tooltip=lambda d: d["path"]),
            Column("Artist", lambda d: d.get("artist") or "", sort=lambda d: (d.get("artist") or "").lower(),
                   width=140),
            Column("Album", lambda d: d.get("album") or "", sort=lambda d: (d.get("album") or "").lower(),
                   width=150),
            Column("Bitrate", lambda d: f"{_bitrate(d)} kbps" if _bitrate(d) else "", sort=_bitrate, width=100,
                   xalign=1, monospace=True),
            Column("Sample rate", lambda d: fmt.sample_rate(_q(d).get("sample_rate")),
                   sort=lambda d: _q(d).get("sample_rate"), width=95, xalign=1, monospace=True),
            Column("Bits", lambda d: str(_q(d).get("bit_depth") or ""), sort=lambda d: _q(d).get("bit_depth"),
                   width=50, xalign=1, monospace=True),
            Column("Length", lambda d: fmt.duration(_q(d).get("duration")), sort=lambda d: _q(d).get("duration"),
                   width=65, xalign=1, monospace=True),
            Column("Size", lambda d: fmt.size(d["size"]), sort=lambda d: d["size"], width=85, xalign=1,
                   monospace=True),
            Column("User", lambda d: d["user"], sort=lambda d: d["user"].lower(), width=120),
            Column("Slot", lambda d: "Free" if d["free_slot"] else f"Queue {d['queue']}",
                   sort=lambda d: (0 if d["free_slot"] else 1, d["queue"]), width=85, kind="badge",
                   css=lambda d: ["st-ok"] if d["free_slot"] else ["st-muted"]),
            Column("Speed", lambda d: fmt.speed(d["speed"]), sort=lambda d: d["speed"], width=95, xalign=1,
                   monospace=True),
            Column("Status", self._status_text, sort=self._status_text, width=80, kind="badge",
                   css=self._status_css),
            Column("Library", _library_text, sort=_library_text, width=105, kind="badge", tooltip=_library_tooltip,
                   css=lambda d: ["st-ok" if (d.get("library") or {}).get("status") == "existing" else "st-wait"]
                   if d.get("library") else []),
        ]
        self.table = DataTable(columns, multi=True, on_activate=self._on_activate,
                               on_selection_changed=self._on_selection, filter_func=self._filter)
        self.table.sort_by(0, descending=True)  # best quality first

        self.empty = empty_state("system-search-symbolic", "Search Soulseek",
                                 "Results come from the Nicotine+ running on your server. Select files and "
                                 "click Download — they are saved to SoulSync-Test on the server.")
        self.content = Gtk.Stack()
        self.content.add_named(self.empty, "empty")
        self.content.add_named(self.table, "table")
        root.append(self.content)

        # Action bar
        action_bar = Gtk.ActionBar()
        self.selection_label = Gtk.Label(label="No files selected")
        self.selection_label.add_css_class("heading")
        action_bar.pack_start(self.spinner)
        action_bar.pack_start(self.status)
        action_bar.pack_start(self.selection_label)
        select_best = Gtk.Button(label="Select best per file name")
        select_best.set_tooltip_text("Select the highest-quality copy of each distinct file name")
        select_best.connect("clicked", lambda *_: self._select_best())
        clear_sel = Gtk.Button(label="Clear selection")
        clear_sel.connect("clicked", lambda *_: self.table.unselect_all())
        self.download_button = Gtk.Button(label="Download", sensitive=False)
        self.download_button.add_css_class("suggested-action")
        self.download_button.connect("clicked", lambda *_: self._download())
        action_bar.pack_end(self.download_button)
        action_bar.pack_end(clear_sel)
        action_bar.pack_end(select_best)
        root.append(action_bar)

    # Public #

    def focus_entry(self):
        self.entry.grab_focus()

    def run_search(self, text):
        text = " ".join((text or "").split())
        if len(text) < 2:
            self.toast("Type at least two characters")
            return
        self.entry.set_text(text)
        old = self.search_id
        if old is not None:
            self.call(lambda api: api.stop_search(old), quiet=True)
        self.search_id = None
        self.next_index = 0
        self.queued_keys = set()
        self.table.clear()
        self.content.set_visible_child_name("table")
        self.status.set_text("Starting search…")
        self.spinner.start()
        self.search_button.set_sensitive(False)

        def done(summary):
            self.search_button.set_sensitive(True)
            self.stop_button.set_sensitive(True)
            self.search_id = summary["id"]
            self.search_started = time.time()
            self._fetch()

        def failed(error):
            self.search_button.set_sensitive(True)
            self.spinner.stop()
            self.status.set_text("")
            self.toast(f"Search failed: {error}")

        self.call(lambda api: api.start_search(text), done, failed)

    # Polling #

    def on_tick(self):
        if self.search_id is not None and time.time() - self.search_started < POLL_SECONDS:
            self._fetch()
        elif self.search_id is not None and self.spinner.get_spinning():
            self.spinner.stop()

    def _fetch(self):
        if self._fetching or self.search_id is None:
            return
        search_id = self.search_id
        since = self.next_index
        self._fetching = True

        def done(payload):
            self._fetching = False
            if search_id != self.search_id:
                return
            results = payload.get("results") or []
            self.next_index = payload.get("next", since)
            self._summary = payload.get("search") or {}
            if results:
                self.table.append((f"{r['user']}\n{r['path']}", r) for r in results)
            self._update_status()

        def failed(error):
            self._fetching = False
            if getattr(error, "status", None) == 404:
                self.search_id = None
                self.spinner.stop()
                self.status.set_text("Search expired")

        self.call(lambda api: api.search_results(search_id, since), done, failed, quiet=True)

    def _update_status(self):
        summary = self._summary
        total = summary.get("total", 0)
        visible = self.table.visible_count()
        elapsed = time.time() - self.search_started
        searching = elapsed < 20 and self.search_id is not None
        if searching:
            self.spinner.start()
        else:
            self.spinner.stop()
        dropped = summary.get("dropped") or {}
        hidden_video = dropped.get("video", 0)
        text = f"{total} results from {summary.get('users', 0)} users"
        if visible != total:
            text += f" · {visible} shown"
        if hidden_video:
            text += f" · {hidden_video} videos excluded"
        self.status.set_text(("Searching… " if searching else "") + text)

    def _stop(self):
        if self.search_id is not None:
            search_id = self.search_id
            self.call(lambda api: api.stop_search(search_id), quiet=True)
        self.search_id = None
        self.spinner.stop()
        self.stop_button.set_sensitive(False)
        self._update_status()

    # Filtering #

    def _on_hide_locked(self, button):
        self.window.config.search_hide_locked = button.get_active()
        self._refilter()

    def _refilter(self):
        self.table.refilter()
        self._update_status()

    def _filter(self, data):
        quality = _q(data)
        kind = quality.get("kind")
        selected = self.format_filter.get_selected()
        if selected == 1 and kind not in ("lossless", "hires", "dsd"):
            return False
        if selected == 2 and kind not in ("hires", "dsd"):
            return False
        if selected == 3 and kind != "dsd":
            return False
        if selected == 4 and kind != "lossy":
            return False
        if self.free_only.get_active() and not data["free_slot"]:
            return False
        if self.hide_locked.get_active() and data["locked"]:
            return False
        if self.hide_flagged.get_active() and quality.get("flags"):
            return False
        text = self.text_filter.get_text().strip().lower()
        if text and not all(word in data["path"].lower() for word in text.split()):
            return False
        return True

    # Selection / download #

    def _key(self, data):
        return f"{data['user']}\n{data['path']}"

    def _status_text(self, data):
        if self._key(data) in self.queued_keys:
            return "Queued"
        if data["locked"]:
            return "Locked"
        return ""

    def _status_css(self, data):
        if self._key(data) in self.queued_keys:
            return ["st-active"]
        if data["locked"]:
            return ["st-bad"]
        return []

    def _on_selection(self):
        selected = self.table.selected()
        if not selected:
            self.selection_label.set_text("No files selected")
        else:
            total = sum(item["size"] for item in selected)
            self.selection_label.set_text(f"{len(selected)} selected · {fmt.size(total)}")
        self.download_button.set_sensitive(bool(selected))
        self.download_button.set_label(f"Download {len(selected)}" if selected else "Download")

    def _on_activate(self, data):
        self._download([data])

    def _select_best(self):
        best = {}
        for index in range(self.table.sort_model.get_n_items()):
            data = self.table.sort_model.get_item(index).data
            if data["locked"]:
                continue
            name = (data.get("title") or data["filename"]).lower()
            score = (_q(data).get("score", 0), data["free_slot"], -data["queue"])
            if name not in best or score > best[name][0]:
                best[name] = (score, index)
        self.table.unselect_all()
        for _score, index in best.values():
            self.table.selection.select_item(index, False)

    def _download(self, items=None, confirmed=False):
        items = items or self.table.selected()
        items = [item for item in items if not item["locked"] and self._key(item) not in self.queued_keys]
        if not items:
            self.toast("Nothing to download (locked or already queued)")
            return
        have = [item for item in items if item.get("library")]
        if have and not confirmed:
            first = have[0]["library"]
            dialog = Adw.AlertDialog(
                heading="Already in your library?",
                body=(f"{len(have)} of the selected file{'s' if len(items) != 1 else ''} "
                      f"{'is' if len(have) == 1 else 'are'} (possibly) already in your library, "
                      f"e.g. on the {first.get('location')}:\n{first.get('path')}\n\n"
                      "Download anyway?"))
            dialog.add_response("skip", "Skip those")
            dialog.add_response("all", "Download anyway")
            dialog.set_response_appearance("all", Adw.ResponseAppearance.DESTRUCTIVE)

            def response(_dialog, choice):
                if choice == "all":
                    self._download(items, confirmed=True)
                elif choice == "skip":
                    rest = [item for item in items if not item.get("library")]
                    if rest:
                        self._download(rest, confirmed=True)

            dialog.connect("response", response)
            dialog.present(self.window)
            return
        payload = [{"user": item["user"], "path": item["path"], "size": item["size"], "attrs": item["attrs"],
                    "artist": item.get("artist"), "album": item.get("album"), "title": item.get("title"),
                    "track": item.get("track")} for item in items]

        def done(result):
            created = result.get("created") or []
            errors = result.get("errors") or []
            for item in items:
                if not any(err.get("path") == item["path"] for err in errors):
                    self.queued_keys.add(self._key(item))
                    self.table.update_row(self._key(item), item)
            message = f"Queued {len(created)} file{'s' if len(created) != 1 else ''} on the server"
            if errors:
                message += f" · {len(errors)} failed: {errors[0]['error']}"
            self.toast(message)

        self.call(lambda _api: jobcontrol.start_downloads(
            self.window.current_api, payload, on_failure=self.window.connection.request_failed), done)

    def header_widgets(self):
        button = Gtk.Button(icon_name="folder-download-symbolic", tooltip_text="Open Downloads")
        button.connect("clicked", lambda *_: self.window.navigate("downloads"))
        return [button]
