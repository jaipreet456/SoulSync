"""Download manager (downloads run on the server and continue without this app)."""

from gi.repository import Adw, Gtk

from .. import formatting as fmt
from ..widgets import Column, DataTable, empty_state, quality_css
from .base import Page

STATUS_LABELS = {
    "waiting_space": "Waiting for space", "waiting_drive": "Waiting for drive", "queued": "Queued",
    "downloading": "Downloading", "paused": "Paused",
    "retrying": "Retrying", "processing": "Verifying", "completed": "Completed", "rejected": "Rejected",
    "failed": "Failed", "cancelled": "Cancelled",
}
STATUS_CSS = {
    "downloading": "st-active", "processing": "st-active", "queued": "st-wait", "waiting_space": "st-wait",
    "waiting_drive": "st-wait",
    "retrying": "st-wait", "paused": "st-muted", "completed": "st-ok", "rejected": "st-bad", "failed": "st-bad",
    "cancelled": "st-muted",
}
FILTERS = {
    "all": None,
    "active": {"downloading", "processing"},
    "queued": {"queued", "waiting_space", "waiting_drive", "retrying", "paused"},
    "completed": {"completed"},
    "failed": {"failed", "rejected", "cancelled"},
}


def _note(data):
    if data.get("error"):
        return data["error"]
    if data["status"] == "completed" and data.get("final_path"):
        verify = data.get("verify") or {}
        notes = [note for note in (verify.get("notes") or []) if note]
        return data["final_path"] + (f"  ·  {notes[0]}" if notes else "")
    if data["status"] == "queued" and data.get("queue_pos"):
        return f"Position {data['queue_pos']} in {data['user']}'s queue"
    return ""


def _real_quality(data):
    probe = ((data.get("verify") or {}).get("probe") or {})
    if probe.get("codec"):
        parts = [probe["codec"].upper().replace("_", " ")]
        if probe.get("bit_depth") and probe["bit_depth"] > 1:
            parts.append(f"{probe['bit_depth']}/{(probe.get('sample_rate') or 0) / 1000:g}")
        elif probe.get("sample_rate"):
            parts.append(fmt.sample_rate(probe["sample_rate"]))
        return " ".join(parts)
    return (data.get("quality") or {}).get("label", "")


class DownloadsPage(Page):
    title = "Downloads"
    subtitle = "Running on your server"

    def __init__(self, window):
        super().__init__(window)
        self._filter = "all"
        self._external = False
        self._loading = False
        self._space = {}

        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.widget = root

        bar = Gtk.Box(spacing=12)
        bar.add_css_class("toolbar-row")
        self.toggles = Adw.ToggleGroup()
        for name, label in (("all", "All"), ("active", "Downloading"), ("queued", "Queued"),
                            ("completed", "Completed"), ("failed", "Failed")):
            self.toggles.add(Adw.Toggle(name=name, label=label))
        self.toggles.set_active_name("all")
        self.toggles.connect("notify::active-name", self._on_filter)
        bar.append(self.toggles)
        bar.append(Gtk.Box(hexpand=True))

        space_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, valign=Gtk.Align.CENTER)
        self.space_label = Gtk.Label(xalign=1)
        self.space_label.add_css_class("caption")
        self.space_bar = Gtk.LevelBar(min_value=0, max_value=1, width_request=160)
        space_box.append(self.space_label)
        space_box.append(self.space_bar)
        bar.append(space_box)

        self.external_switch = Gtk.Switch(valign=Gtk.Align.CENTER)
        self.external_switch.connect("notify::active", self._on_external)
        ext_label = Gtk.Label(label="All Nicotine+")
        ext_label.set_tooltip_text("Show every download in Nicotine+ (read-only), not only SoulSync's")
        bar.append(ext_label)
        bar.append(self.external_switch)
        root.append(bar)

        columns = [
            Column("File", lambda d: d["filename"], sort=lambda d: d["filename"].lower(), expand=True,
                   tooltip=lambda d: f"{d['user']}: {d['path']}"),
            Column("Status", lambda d: STATUS_LABELS.get(d["status"], d["status"]), sort=lambda d: d["status"],
                   kind="badge", width=120, css=lambda d: [STATUS_CSS.get(d["status"], "st-muted")],
                   tooltip=lambda d: d.get("nstatus") or ""),
            Column("Progress", lambda d: d["progress"], sort=lambda d: d["progress"], kind="progress", width=120),
            Column("Size", lambda d: fmt.size(d["size"]), sort=lambda d: d["size"], width=85, xalign=1,
                   monospace=True),
            Column("Speed", lambda d: fmt.speed(d["speed"]) if d["status"] == "downloading" else "",
                   sort=lambda d: d["speed"], width=95, xalign=1, monospace=True),
            Column("ETA", lambda d: fmt.eta(d["eta"]) if d["status"] == "downloading" else "",
                   sort=lambda d: d["eta"], width=75, xalign=1, monospace=True),
            Column("Quality", _real_quality, sort=lambda d: (d.get("quality") or {}).get("score", 0), kind="badge",
                   width=120, css=lambda d: quality_css(d.get("quality")) + (
                       ["q-flagged"] if (d.get("verify") or {}).get("verdict") == "suspect" else []),
                   tooltip=lambda d: "\n".join((d.get("verify") or {}).get("notes") or []) or None),
            Column("User", lambda d: d["user"], sort=lambda d: d["user"].lower(), width=110),
            Column("Source", lambda d: {"manual": "Search", "playlist": "Playlist"}.get(d["origin"], d["origin"]),
                   sort=lambda d: d["origin"], width=80),
            Column("Added", lambda d: fmt.ago(d.get("created")), sort=lambda d: d.get("created") or 0, width=95),
            Column("Details", _note, sort=_note, width=260, tooltip=_note),
        ]
        self.table = DataTable(columns, multi=True, on_selection_changed=self._on_selection,
                               filter_func=self._filter_func)
        self.table.sort_by(9, descending=True)

        ext_columns = [
            Column("File", lambda d: d["vpath"].split("\\")[-1], sort=lambda d: d["vpath"].lower(), expand=True,
                   tooltip=lambda d: d["vpath"]),
            Column("Status", lambda d: d["status"] or "", sort=lambda d: d["status"] or "", kind="badge", width=130),
            Column("Progress", lambda d: (d["bytes_done"] / d["size"]) if d["size"] else 0,
                   sort=lambda d: d["bytes_done"], kind="progress", width=120),
            Column("Size", lambda d: fmt.size(d["size"]), sort=lambda d: d["size"], width=85, xalign=1),
            Column("Speed", lambda d: fmt.speed(d["speed"]), sort=lambda d: d["speed"], width=95, xalign=1),
            Column("User", lambda d: d["user"], sort=lambda d: d["user"].lower(), width=120),
            Column("Folder", lambda d: d["folder"] or "", sort=lambda d: d["folder"] or "", width=260),
        ]
        self.ext_table = DataTable(ext_columns, multi=False)

        self.empty = empty_state("folder-download-symbolic", "No downloads yet",
                                 "Files you download from Search or Playlist Sync appear here. They download on the "
                                 "server, so you can close SoulSync at any time.")
        self.stack = Gtk.Stack()
        self.stack.add_named(self.table, "table")
        self.stack.add_named(self.ext_table, "external")
        self.stack.add_named(self.empty, "empty")
        root.append(self.stack)

        action_bar = Gtk.ActionBar()
        self.sel_label = Gtk.Label(label="")
        self.sel_label.add_css_class("dim-label")
        action_bar.pack_start(self.sel_label)
        self.buttons = {}
        for action, label, icon in (("pause", "Pause", "media-playback-pause-symbolic"),
                                    ("resume", "Resume", "media-playback-start-symbolic"),
                                    ("retry", "Retry", "view-refresh-symbolic"),
                                    ("cancel", "Cancel", "process-stop-symbolic"),
                                    ("remove", "Remove from list", "edit-clear-symbolic")):
            button = Gtk.Button(tooltip_text=label, sensitive=False)
            content = Adw.ButtonContent(icon_name=icon, label=label)
            button.set_child(content)
            button.connect("clicked", lambda _b, a=action: self._action(a))
            if action == "cancel":
                button.add_css_class("destructive-action")
            self.buttons[action] = button
            action_bar.pack_end(button)
        clear_done = Gtk.Button(label="Clear finished")
        clear_done.set_tooltip_text("Remove completed downloads from this list (files are kept)")
        clear_done.connect("clicked", lambda *_: self._clear_finished())
        action_bar.pack_start(clear_done)
        self.action_bar = action_bar
        root.append(action_bar)

    # Refresh #

    def on_show(self):
        self._refresh()

    def on_tick(self):
        self._refresh()

    def on_connection_changed(self, connected):
        if connected and self.window.current == "downloads":
            self._refresh()

    def _refresh(self):
        if self._loading:
            return
        self._loading = True

        if self._external:
            def done_ext(payload):
                self._loading = False
                rows = payload.get("downloads") or []
                self.ext_table.set_rows((f"{d['user']}\n{d['vpath']}", d) for d in rows)

            self.call(lambda api: api.nicotine_downloads(), done_ext, lambda _e: setattr(self, "_loading", False),
                      quiet=True)
            return

        def done(payload):
            self._loading = False
            rows = payload.get("downloads") or []
            self.table.set_rows((d["id"], d) for d in rows)
            self._space = payload.get("space") or {}
            self._update_space()
            self.stack.set_visible_child_name("table" if rows else "empty")
            self._on_selection()

        self.call(lambda api: api.downloads(limit=2000), done, lambda _e: setattr(self, "_loading", False),
                  quiet=True)

    def _update_space(self):
        space = self._space
        free, minimum = space.get("free"), space.get("min_free") or 0
        if free is None:
            self.space_label.set_text("")
            return
        reserved = space.get("reserved") or 0
        usable = max(0, free - minimum - reserved)
        self.space_label.set_text(f"{fmt.size(usable)} usable · {fmt.size(minimum)} kept free")
        self.space_label.set_tooltip_text(f"Free on server: {fmt.size(free)}. SoulSync always leaves at least "
                                          f"{fmt.size(minimum)} free and reserves room for active downloads.")
        self.space_bar.set_value(max(0.0, min(1.0, (free - minimum) / max(minimum * 3, 1))))
        if space.get("low"):
            self.space_label.set_text("Low disk space: downloads paused")

    # Filters #

    def _on_filter(self, *_args):
        self._filter = self.toggles.get_active_name() or "all"
        self.table.refilter()

    def _filter_func(self, data):
        allowed = FILTERS.get(self._filter)
        return allowed is None or data["status"] in allowed

    def _on_external(self, switch, _param):
        self._external = switch.get_active()
        self.toggles.set_sensitive(not self._external)
        self.action_bar.set_visible(not self._external)
        self.stack.set_visible_child_name("external" if self._external else "table")
        self._loading = False
        self._refresh()

    # Actions #

    def _on_selection(self):
        selected = self.table.selected()
        statuses = {item["status"] for item in selected}
        self.sel_label.set_text(f"{len(selected)} selected" if selected else "")
        self.buttons["pause"].set_sensitive(bool(statuses & {"queued", "downloading", "retrying"}))
        self.buttons["resume"].set_sensitive("paused" in statuses)
        self.buttons["retry"].set_sensitive(bool(statuses & {"failed", "cancelled"}))
        self.buttons["cancel"].set_sensitive(bool(statuses & {"queued", "downloading", "retrying", "paused",
                                                              "waiting_space", "waiting_drive"}))
        self.buttons["remove"].set_sensitive(bool(statuses & {"completed", "failed", "cancelled", "rejected"}))

    def _action(self, action, ids=None):
        if ids is None:
            ids = [item["id"] for item in self.table.selected()]
        if not ids:
            return

        def done(result):
            results = result.get("results") or {}
            ok = sum(1 for value in results.values() if value is True)
            errors = [value for value in results.values() if isinstance(value, str)]
            if errors:
                self.toast(errors[0])
            elif ok == 0:
                self.toast("Nothing to do for the selected downloads")
            self._loading = False
            self._refresh()

        self.call(lambda api: api.download_action(action, ids), done)

    def _clear_finished(self):
        ids = [data["id"] for data in self.table.all_data() if data["status"] == "completed"]
        if ids:
            self._action("remove", ids)
