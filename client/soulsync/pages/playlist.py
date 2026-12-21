"""Apple Music playlist synchronisation."""

from gi.repository import Adw, Gtk, Pango

from .. import applemusic, secretstore
from ..api import API_VERSION, ApiError
from .. import formatting as fmt
from ..widgets import Column, DataTable, StatCard, empty_state, load_image_async, run_async
from .base import Page
from ..applemusic import track_payload
from .review import APPLE_TOKEN_SECRET, ReviewView

MATCH_LABELS = {"existing": "In library", "possible": "Possible match", "missing": "Missing",
                None: "Checking…", "unknown": "Not checked"}
MATCH_CSS = {"existing": "st-ok", "possible": "st-wait", "missing": "st-wait", None: "st-muted",
             "unknown": "st-muted"}

STATE_LABELS = {
    "new": "Checking library", "existing": "Already have", "possible": "Possible match", "skipped": "Skipped",
    "missing": "Waiting to search",
    "searching": "Searching", "ready": "Ready", "downloading": "Downloading", "done": "Downloaded",
    "failed": "Failed", "not_found": "Not found", "not_checked": "Not checked", "cancelled": "Cancelled",
}
STATE_CSS = {
    "existing": "st-ok", "done": "st-ok", "skipped": "st-muted", "cancelled": "st-muted", "new": "st-muted",
    "possible": "st-wait",
    "missing": "st-wait", "ready": "st-wait", "searching": "st-active", "downloading": "st-active",
    "failed": "st-bad", "not_found": "st-bad", "not_checked": "st-wait",
}
JOB_STATUS = {"running": "Running", "paused": "Paused", "completed": "Completed", "cancelled": "Cancelled",
              "analyzing": "Analyzing", "review": "Waiting for review"}
PRE_DOWNLOAD = ("analyzing", "review")


def _artists(data):
    return ", ".join(data.get("artists") or []) or data.get("artist") or ""


def _match_text(data):
    if data.get("duplicate_of"):
        return f"Duplicate of #{data['duplicate_of']}"
    label = MATCH_LABELS.get(data.get("match"), "")
    location = data.get("match_location")
    return f"{label} · {location}" if location and data.get("match") in ("existing", "possible") else label


def _match_tooltip(data):
    if data.get("duplicate_of"):
        return ("The same Apple Music entry appears earlier in the playlist." if data.get("duplicate_kind") ==
                "same_entry" else "The same recording (same ISRC) appears earlier in the playlist, from another "
                                  "release.") + " Not synced unless you tick it."
    if not data.get("match_path"):
        return None
    lines = [data["match_path"]]
    if data.get("match_reasons"):
        lines.append("Why it is only a possible match: " + "; ".join(data["match_reasons"]))
    if data.get("match_online") is False:
        lines.append("This drive is currently unavailable.")
    return "\n".join(lines)


class PlaylistPage(Page):
    title = "Playlist Sync"
    subtitle = "Apple Music → SoulSync-Test"

    def __init__(self, window):
        super().__init__(window)
        self.playlist = None
        self._library_check = None   # the playlist whose library check is running
        self.selected_job = None
        self._jobs_loading = False
        self._job_loading = False
        self._ticks = 0

        self.review = ReviewView(self)
        self.view_stack = Adw.ViewStack()
        self.view_stack.add_titled_with_icon(self._build_new(), "new", "New Sync", "list-add-symbolic")
        self.view_stack.add_titled_with_icon(self.review.widget, "review", "Review", "view-list-bullet-symbolic")
        self.view_stack.add_titled_with_icon(self._build_jobs(), "jobs", "Sync Jobs",
                                             "media-playlist-repeat-symbolic")
        switcher = Adw.InlineViewSwitcher(stack=self.view_stack, halign=Gtk.Align.CENTER)
        switcher.add_css_class("toolbar-row")

        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        root.append(switcher)
        root.append(self.view_stack)
        self.view_stack.set_vexpand(True)
        self.view_stack.connect("notify::visible-child-name", lambda *_: self._on_view_changed())
        self.widget = root

    # ----- New sync view ----- #

    def _build_new(self):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)

        bar = Gtk.Box(spacing=8)
        bar.add_css_class("toolbar-row")
        self.url_entry = Gtk.Entry(placeholder_text="Paste a public Apple Music playlist link…", hexpand=True)
        self.url_entry.set_icon_from_icon_name(Gtk.EntryIconPosition.PRIMARY, "emblem-music-symbolic")
        self.url_entry.connect("activate", lambda e: self.load_url(e.get_text()))
        self.load_button = Gtk.Button(label="Load playlist")
        self.load_button.add_css_class("suggested-action")
        self.load_button.connect("clicked", lambda *_: self.load_url(self.url_entry.get_text()))
        self.load_spinner = Gtk.Spinner()
        bar.append(self.url_entry)
        bar.append(self.load_spinner)
        bar.append(self.load_button)
        box.append(bar)

        # Header
        header = Gtk.Box(spacing=18)
        header.add_css_class("page-pad")
        self.artwork = Gtk.Picture(width_request=112, height_request=112, can_shrink=True,
                                   content_fit=Gtk.ContentFit.COVER)
        self.artwork.add_css_class("artwork")
        frame = Gtk.Frame(child=self.artwork, valign=Gtk.Align.START)
        frame.add_css_class("artwork")
        header.append(frame)
        info = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4, hexpand=True, valign=Gtk.Align.CENTER)
        self.pl_name = Gtk.Label(xalign=0, wrap=True)
        self.pl_name.add_css_class("playlist-name")
        self.pl_meta = Gtk.Label(xalign=0)
        self.pl_meta.add_css_class("dim-label")
        self.pl_warning = Gtk.Label(xalign=0, wrap=True, visible=False)
        self.pl_warning.add_css_class("warning")
        self.import_retry = Gtk.Button(label="Try again", visible=False, halign=Gtk.Align.START)
        self.import_retry.set_tooltip_text("Load the playlist again from Apple Music, continuing where it stopped")
        self.import_retry.connect("clicked", lambda *_: self._retry_import())
        info.append(self.pl_name)
        info.append(self.pl_meta)
        info.append(self.pl_warning)
        info.append(self.import_retry)
        header.append(info)
        stats = Gtk.FlowBox(selection_mode=Gtk.SelectionMode.NONE, max_children_per_line=2, min_children_per_line=2,
                            column_spacing=8, row_spacing=8, homogeneous=True, valign=Gtk.Align.CENTER)
        self.s_total = StatCard("Tracks")
        self.s_existing = StatCard("Already have", css="good")
        self.s_possible = StatCard("Possible match", css="warn")
        self.s_missing = StatCard("Missing", css="warn")
        self.s_selected = StatCard("Will sync", css="accent")
        for card in (self.s_total, self.s_existing, self.s_possible, self.s_missing, self.s_selected):
            stats.append(card)
        header.append(stats)
        self.pl_header = header
        header.set_visible(False)
        box.append(header)

        columns = [
            Column("Sync", lambda d: d.get("selected", True), kind="check", width=60, on_toggle=self._on_toggle,
                   resizable=False),
            Column("#", lambda d: str(d.get("position", "")), sort=lambda d: d.get("position"), width=50,
                   xalign=1, monospace=True),
            Column("Title", lambda d: d["title"], sort=lambda d: d["title"].lower(), expand=True),
            Column("Artist", _artists, sort=lambda d: _artists(d).lower(), width=200),
            Column("Album", lambda d: d.get("album") or "", sort=lambda d: (d.get("album") or "").lower(), width=200),
            Column("Length", lambda d: fmt.duration((d.get("duration_ms") or 0) / 1000),
                   sort=lambda d: d.get("duration_ms"), width=70, xalign=1, monospace=True),
            Column("In collection", _match_text, kind="badge", width=170,
                   sort=lambda d: d.get("match") or "",
                   css=lambda d: ["st-muted" if d.get("duplicate_of") else MATCH_CSS.get(d.get("match"), "st-muted")],
                   tooltip=_match_tooltip),
        ]
        self.tracks_table = DataTable(columns, multi=False)
        self.new_stack = Gtk.Stack()
        self.new_stack.add_named(empty_state(
            "media-playlist-shuffle-symbolic", "Sync an Apple Music playlist",
            "Paste a public playlist link. SoulSync checks which songs you already have, finds the best "
            "available quality for the missing ones and shows you the sources and the space they need. "
            "Nothing is downloaded until you confirm."), "empty")
        self.new_stack.add_named(self.tracks_table, "tracks")
        box.append(self.new_stack)

        action_bar = Gtk.ActionBar()
        for label, mode in (("Missing only", "missing"), ("All", "all"), ("None", "none")):
            button = Gtk.Button(label=label)
            button.connect("clicked", lambda _b, m=mode: self._select(m))
            action_bar.pack_start(button)
        self.start_button = Gtk.Button(label="Analyze", sensitive=False)
        self.start_button.set_tooltip_text("Finds sources and works out the download size on the server. "
                                           "Nothing is downloaded until you confirm in Review.")
        self.start_button.add_css_class("suggested-action")
        self.start_button.connect("clicked", lambda *_: self._start_sync())
        action_bar.pack_end(self.start_button)
        self.new_action_bar = action_bar
        action_bar.set_visible(False)
        box.append(action_bar)
        return box

    def load_url(self, url):
        url = (url or "").strip()
        self.view_stack.set_visible_child_name("new")
        self.url_entry.set_text(url)
        try:
            applemusic.parse_url(url)
        except applemusic.AppleMusicError as error:
            self.toast(str(error))
            return
        self.load_button.set_sensitive(False)
        self.load_spinner.start()
        self._fetch(url)

    def _fetch(self, url, resume=None):
        token = secretstore.lookup(APPLE_TOKEN_SECRET)
        self.load_button.set_sensitive(False)
        self.import_retry.set_sensitive(False)
        self.load_spinner.start()

        def done(playlist):
            self.load_button.set_sensitive(True)
            self.import_retry.set_sensitive(True)
            self.load_spinner.stop()
            self._show_playlist(playlist, previous=resume)

        def failed(error):
            self.load_button.set_sensitive(True)
            self.import_retry.set_sensitive(True)
            self.load_spinner.stop()
            self.toast(f"Could not load playlist: {error}")

        run_async(lambda: applemusic.fetch_playlist(url, token, resume=resume), done, failed)

    def _retry_import(self):
        if self.playlist:
            self._fetch(self.playlist["url"], resume=self.playlist)

    def _show_playlist(self, playlist, previous=None):
        self.playlist = playlist
        # After "Try again" keep the user's ticks for the tracks that were already there
        kept = {(t.get("position"), t.get("apple_id")): t.get("selected") for t in (previous or {}).get("tracks") or []}
        for track in playlist["tracks"]:
            key = (track.get("position"), track.get("apple_id"))
            track["selected"] = kept[key] if key in kept else not track.get("duplicate_of")
            track["match"] = None
        report = playlist.get("import") or {}
        self.pl_name.set_text(playlist["name"])
        meta = [playlist.get("curator") or "", f"{len(playlist['tracks'])} tracks"]
        total_ms = sum(track.get("duration_ms") or 0 for track in playlist["tracks"])
        if total_ms:
            meta.append(fmt.eta(total_ms / 1000))
        self.pl_meta.set_text(" · ".join(part for part in meta if part))
        complete = bool(report.get("complete"))
        for css in ("warning", "success"):
            self.pl_warning.remove_css_class(css)
        self.pl_warning.add_css_class("success" if complete else "warning")
        self.pl_warning.set_text(report.get("message", "") + ("" if complete or not report.get("note")
                                                               else ". " + report["note"]))
        self.pl_warning.set_visible(bool(report))
        self.import_retry.set_visible(bool(report) and not complete)
        self.artwork.set_paintable(None)
        load_image_async(self.artwork, playlist.get("artwork"))
        self.pl_header.set_visible(True)
        self.new_action_bar.set_visible(True)
        self.tracks_table.clear()
        self.tracks_table.append((track["position"], track) for track in playlist["tracks"])
        self.new_stack.set_visible_child_name("tracks")
        self._update_counts()
        self._check_library()

    def _check_library(self):
        playlist = self.playlist
        if playlist is None or self._library_check is playlist:
            return                 # already being checked (e.g. a reconnect while the check runs)
        self._library_check = playlist
        payload = [{"title": t["title"], "artists": t["artists"], "album": t.get("album"),
                    "duration_ms": t.get("duration_ms"), "isrc": t.get("isrc"),
                    "track_number": t.get("track_number")} for t in playlist["tracks"]]

        def done(result):
            if self._library_check is playlist:
                self._library_check = None
            if self.playlist is not playlist:
                return
            for item in result.get("results") or []:
                track = playlist["tracks"][item["index"]]
                track["match"] = item["status"] if item["status"] in ("existing", "possible") else "missing"
                track["match_location"] = item.get("location")
                track["match_path"] = item.get("path")
                track["match_reasons"] = item.get("reasons") or []
                track["match_online"] = item.get("online")
                self.tracks_table.update_row(track["position"], track)
            if result.get("library_state") not in ("ready",):
                self.toast("The server's library index is still being built; results may be incomplete")
            self._update_counts()

        def failed(error):
            if self._library_check is playlist:
                self._library_check = None
            if self.playlist is not playlist:
                return
            for track in playlist["tracks"]:
                track["match"] = "unknown"
                self.tracks_table.update_row(track["position"], track)
            self.toast(f"Could not check your library. {self.window.describe_error(error)}")
            self._update_counts()

        self.call(lambda api: api.library_match(payload), done, failed)

    def _on_toggle(self, data, active):
        data["selected"] = active
        self._update_counts()

    def _select(self, mode):
        if not self.playlist:
            return
        for track in self.playlist["tracks"]:
            if mode == "all":
                track["selected"] = True
            elif mode == "none":
                track["selected"] = False
            else:
                track["selected"] = track.get("match") not in ("existing", "possible") and not track.get("duplicate_of")
            self.tracks_table.update_row(track["position"], track)
        self._update_counts()

    def _update_counts(self):
        tracks = self.playlist["tracks"] if self.playlist else []
        existing = sum(1 for t in tracks if t.get("match") == "existing")
        possible = sum(1 for t in tracks if t.get("match") == "possible")
        missing = sum(1 for t in tracks if t.get("match") == "missing")
        selected = sum(1 for t in tracks if t.get("selected") and t.get("match") != "existing")
        self.s_total.set_value(len(tracks))
        self.s_existing.set_value(existing)
        self.s_possible.set_value(possible)
        self.s_missing.set_value(missing)
        self.s_selected.set_value(selected)
        self.start_button.set_sensitive(selected > 0)
        self.start_button.set_label(f"Analyze {selected} track{'s' if selected != 1 else ''}" if selected
                                    else "Analyze")

    def _start_sync(self):
        playlist = self.playlist
        if not playlist:
            return
        report = playlist.get("import") or {}
        if report and not report.get("complete"):
            parts = [f"{report.get('message')}.", report.get("note"),
                     f"If you analyze it now, only the {len(playlist['tracks'])} imported tracks are checked. The "
                     "review will say that the playlist is incomplete, and downloading stays blocked until you "
                     "retrieve the missing tracks there or explicitly accept the incomplete playlist."]
            dialog = Adw.AlertDialog(heading="This playlist was not imported completely",
                                     body="\n\n".join(part for part in parts if part))
            dialog.add_response("cancel", "Don't analyze")
            dialog.add_response("analyze", "Analyze the imported tracks")
            dialog.set_default_response("cancel")
            dialog.set_close_response("cancel")
            dialog.connect("response", lambda _d, response: response == "analyze" and self._create_job(playlist))
            dialog.present(self.window)
            return
        self._create_job(playlist)

    def _create_job(self, playlist):
        tracks = [track_payload(t) for t in playlist["tracks"]]
        meta = {"curator": playlist.get("curator"), "artwork": playlist.get("artwork"),
                "storefront": playlist.get("storefront"), "import": playlist.get("import")}
        self.start_button.set_sensitive(False)

        def done(job):
            self.start_button.set_sensitive(True)
            self.toast(f"Analyzing on the server: {job['name']}. Nothing is downloaded until you confirm.")
            self.selected_job = job["id"]
            self.review.set_job(job["id"])
            self.view_stack.set_visible_child_name("review")
            self._refresh_jobs()

        def failed(error):
            self.start_button.set_sensitive(True)
            self.toast(f"Could not start the analysis: {error}")

        def create(api):
            # An older bridge would start downloading without a review: refuse instead
            bridge = api.ping().get("api") or 0
            if bridge < API_VERSION:
                raise ApiError(426, "The SoulSync Bridge on the server is older than this app and can't do a "
                                    "pre-download review. Update the bridge first; nothing was started.")
            return api.create_job(playlist["name"], playlist.get("url"), tracks, meta)

        self.call(create, done, failed)

    def show_review(self, job_id):
        self.review.set_job(job_id)
        self.view_stack.set_visible_child_name("review")

    def check_remaining(self, job_id):
        """Search for the songs Soulseek gave no answer for: in the same review, or in a follow-up once confirmed."""
        def done(job):
            if not self._open_follow_up(job):
                self.show_review(job_id)

        self.call(lambda api: api.job_action(job_id, "check_remaining"), done)

    def _open_follow_up(self, job):
        """Show the follow-up review the server opened for songs that need a new search, if it did."""
        if not job.get("follow_up"):
            return False
        self.toast("Songs that need a new search are in a review of their own. Nothing is downloaded until you "
                   "confirm it.")
        self.show_review(job["follow_up"])
        return True

    def show_job(self, job_id):
        self.selected_job = job_id
        self.view_stack.set_visible_child_name("jobs")
        self._refresh_jobs()
        self._refresh_job()

    def _on_view_changed(self):
        name = self.view_stack.get_visible_child_name()
        if name == "review":
            if self.review.job_id is None:
                self._open_latest_review()
            else:
                self.review.refresh()
        else:
            self._refresh_jobs()

    def _open_latest_review(self):
        """Back in the app (e.g. after a restart): show the newest playlist that is analysing or waiting."""
        def done(payload):
            waiting = [job for job in payload.get("jobs") or [] if job["status"] in PRE_DOWNLOAD]
            if waiting and self.review.job_id is None:
                self.review.set_job(max(waiting, key=lambda job: job["id"])["id"])

        self.call(lambda api: api.jobs(), done, quiet=True)

    # ----- Jobs view ----- #

    def _build_jobs(self):
        paned = Gtk.Paned(orientation=Gtk.Orientation.HORIZONTAL, position=250, shrink_start_child=False)

        self.jobs_list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.SINGLE)
        self.jobs_list.add_css_class("navigation-sidebar")
        self.jobs_list.connect("row-selected", self._on_job_selected)
        self.jobs_list.set_placeholder(Gtk.Label(label="No sync jobs yet", margin_top=24))
        scrolled = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, width_request=240)
        scrolled.set_child(self.jobs_list)
        paned.set_start_child(scrolled)

        detail = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        head = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        head.add_css_class("page-pad")
        title_row = Gtk.Box(spacing=10)
        self.job_title = Gtk.Label(xalign=0, hexpand=True, ellipsize=Pango.EllipsizeMode.END)
        self.job_title.add_css_class("playlist-name")
        self.job_status = Gtk.Label()
        self.job_status.add_css_class("badge")
        title_row.append(self.job_title)
        title_row.append(self.job_status)
        head.append(title_row)
        self.job_message = Gtk.Label(xalign=0, wrap=True)
        self.job_message.add_css_class("dim-label")
        head.append(self.job_message)

        stats = Gtk.FlowBox(selection_mode=Gtk.SelectionMode.NONE, max_children_per_line=9, min_children_per_line=3,
                            column_spacing=8, row_spacing=8, homogeneous=True)
        self.j_stats = {}
        for key, label, css in (("total", "Total", None), ("existing", "Already have", "good"),
                                ("possible", "Possible match", "warn"), ("missing", "Missing", "warn"), ("completed", "Downloaded", "good"),
                                ("active", "In progress", "accent"), ("skipped", "Skipped", None),
                                ("failed", "Failed", "bad"), ("not_checked", "Not checked", "warn")):
            card = StatCard(label, css=css)
            self.j_stats[key] = card
            stats.append(card)
        head.append(stats)
        self.job_progress = Gtk.ProgressBar(show_text=True)
        head.append(self.job_progress)

        actions = Gtk.Box(spacing=6)
        self.job_buttons = {}
        review_button = Gtk.Button(label="Open review")
        review_button.add_css_class("suggested-action")
        review_button.connect("clicked", lambda *_: self.selected_job and self.show_review(self.selected_job))
        actions.append(review_button)
        self.job_buttons["review"] = review_button
        for action, label in (("pause", "Pause"), ("resume", "Resume"), ("retry_failed", "Retry failed"),
                              ("check_remaining", "Check remaining"), ("cancel", "Cancel"), ("delete", "Remove")):
            button = Gtk.Button(label=label)
            if action == "cancel":
                button.add_css_class("destructive-action")
            button.connect("clicked", lambda _b, a=action: self._job_action(a))
            if action == "retry_failed":
                button.set_tooltip_text("Tries the sources you approved again, if one is still usable. Songs without "
                                        "one are searched for again in a separate review.")
            if action == "check_remaining":
                button.set_tooltip_text("Searches for the songs that were not checked, in a separate review.")
            self.job_buttons[action] = button
            actions.append(button)
        head.append(actions)

        # Decision on a "possible match": the server never downloads those by itself
        self.decision_bar = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6, visible=False)
        self.decision_label = Gtk.Label(xalign=0, hexpand=True, wrap=True, width_chars=20)
        self.decision_label.add_css_class("dim-label")
        self.decision_bar.append(self.decision_label)
        decision_buttons = Gtk.Box(spacing=6)
        for action, label in (("have", "Mark as in library"), ("download", "Find a source to review")):
            button = Gtk.Button(label=label)
            button.connect("clicked", lambda _b, a=action: self._track_action(a))
            decision_buttons.append(button)
        self.decision_bar.append(decision_buttons)
        head.append(self.decision_bar)
        detail.append(head)

        columns = [
            Column("#", lambda d: str(d["idx"] + 1), sort=lambda d: d["idx"], width=50, xalign=1, monospace=True),
            Column("Title", lambda d: d["title"], sort=lambda d: d["title"].lower(), expand=True, width=220),
            Column("Artist", _artists, sort=lambda d: _artists(d).lower(), width=170),
            Column("State", lambda d: STATE_LABELS.get(d["state"], d["state"]), sort=lambda d: d["state"],
                   kind="badge", width=130, css=lambda d: [STATE_CSS.get(d["state"], "st-muted")]),
            Column("Progress", lambda d: 1.0 if d["state"] == "done" else (
                (d.get("download") or {}).get("progress") if d["state"] == "downloading" else None),
                   sort=lambda d: (d.get("download") or {}).get("progress", 0), kind="progress", width=110),
            Column("Source", self._source_text, sort=self._source_text, width=150,
                   tooltip=self._candidates_tooltip),
            Column("Details", lambda d: d.get("detail") or "", sort=lambda d: d.get("detail") or "", width=300,
                   tooltip=lambda d: (d.get("detail") or "") + (f"\n{d['match_path']}" if d.get("match_path") else "")),
        ]
        self.job_tracks = DataTable(columns, multi=False, on_selection_changed=self._on_job_track_selected)
        self.detail_stack = Gtk.Stack()
        self.detail_stack.add_named(empty_state("media-playlist-repeat-symbolic", "Select a sync job",
                                                "Jobs keep running on the server even when SoulSync is closed."),
                                    "empty")
        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        content.append(detail)
        content.append(self.job_tracks)
        self.detail_stack.add_named(content, "detail")
        paned.set_end_child(self.detail_stack)
        return paned

    @staticmethod
    def _source_text(data):
        download = data.get("download") or {}
        if download.get("label"):
            return f"{download['label']} · {download.get('user', '')}"
        candidates = data.get("candidates") or []
        index = data.get("cand_index") or 0
        if candidates and index < len(candidates):
            return candidates[index].get("label") or ""
        return ""

    @staticmethod
    def _candidates_tooltip(data):
        candidates = data.get("candidates") or []
        if not candidates:
            return None
        lines = ["Candidates (best first):"]
        for index, cand in enumerate(candidates):
            marker = "▶ " if index == (data.get("cand_index") or 0) else "   "
            lines.append(f"{marker}{cand.get('label')}  ·  {cand.get('user')}  ·  {fmt.size(cand.get('size'))}")
        return "\n".join(lines)

    def _refresh_jobs(self):
        if self._jobs_loading:
            return
        self._jobs_loading = True

        def done(payload):
            self._jobs_loading = False
            self._render_jobs(payload.get("jobs") or [], payload.get("engine_message"))

        self.call(lambda api: api.jobs(), done, lambda _e: setattr(self, "_jobs_loading", False), quiet=True)

    def _render_jobs(self, jobs, engine_message):
        existing_rows = {}
        child = self.jobs_list.get_first_child()
        while child is not None:
            if hasattr(child, "job_id"):
                existing_rows[child.job_id] = child
            child = child.get_next_sibling()

        ids = [job["id"] for job in jobs]
        for job_id, row in list(existing_rows.items()):
            if job_id not in ids:
                self.jobs_list.remove(row)
                existing_rows.pop(job_id)

        for position, job in enumerate(jobs):
            row = existing_rows.get(job["id"])
            if row is None:
                row = Gtk.ListBoxRow()
                row.job_id = job["id"]
                box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, margin_top=4, margin_bottom=4)
                row.title_label = Gtk.Label(xalign=0, ellipsize=Pango.EllipsizeMode.END)
                row.title_label.add_css_class("heading")
                row.sub_label = Gtk.Label(xalign=0)
                row.sub_label.add_css_class("caption")
                row.sub_label.add_css_class("dim-label")
                row.bar = Gtk.ProgressBar()
                box.append(row.title_label)
                box.append(row.sub_label)
                box.append(row.bar)
                row.set_child(box)
                self.jobs_list.insert(row, position)
            counts = job["counts"]
            finished = counts["existing"] + counts.get("possible", 0) + counts["completed"] + counts["failed"] + \
                counts["skipped"] + counts["not_checked"] + counts.get("cancelled", 0)
            row.title_label.set_text(job["name"])
            row.sub_label.set_text(f"{JOB_STATUS.get(job['status'], job['status'])} · "
                                   f"{counts['completed']} downloaded · {counts['failed']} failed")
            row.bar.set_fraction(finished / counts["total"] if counts["total"] else 0)
            if job["id"] == self.selected_job and self.jobs_list.get_selected_row() is not row:
                self.jobs_list.select_row(row)

        if self.selected_job is None and jobs:
            first = self.jobs_list.get_row_at_index(0)
            if first is not None:
                self.jobs_list.select_row(first)
        self._engine_message = engine_message

    def _on_job_selected(self, _listbox, row):
        if row is None:
            return
        if self.selected_job != row.job_id:
            self.selected_job = row.job_id
            self.job_tracks.clear()
        self.detail_stack.set_visible_child_name("detail")
        self._refresh_job()

    def _refresh_job(self):
        job_id = self.selected_job
        if job_id is None or self._job_loading:
            return
        self._job_loading = True

        def done(job):
            self._job_loading = False
            if job_id != self.selected_job:
                return
            self._render_job(job)

        def failed(error):
            self._job_loading = False
            if getattr(error, "status", None) == 404:
                self.selected_job = None
                self.detail_stack.set_visible_child_name("empty")

        self.call(lambda api: api.job(job_id), done, failed, quiet=True)

    def _render_job(self, job):
        counts = job["counts"]
        self.job_title.set_text(job["name"])
        status = job["status"]
        self.job_status.set_text(JOB_STATUS.get(status, status))
        for css in ("st-ok", "st-active", "st-wait", "st-muted", "st-bad"):
            self.job_status.remove_css_class(css)
        self.job_status.add_css_class({"running": "st-active", "paused": "st-wait", "completed": "st-ok",
                                       "analyzing": "st-active", "review": "st-wait"}.get(status, "st-muted"))
        active = counts["searching"] + counts["downloading"] + counts["pending"]
        values = {"total": counts["total"], "existing": counts["existing"], "possible": counts.get("possible", 0),
                  "missing": counts["missing"],
                  "completed": counts["completed"], "active": active, "skipped": counts["skipped"],
                  "failed": counts["failed"], "not_checked": counts["not_checked"]}
        for key, value in values.items():
            self.j_stats[key].set_value(value)
        to_get = counts["missing"]
        done_count = counts["completed"] + counts["failed"] + counts.get("cancelled", 0)
        self.job_progress.set_fraction(done_count / to_get if to_get else 1.0)
        self.job_progress.set_text(f"{counts['completed']} of {to_get} missing tracks downloaded"
                                   + (f" · {counts['failed']} failed" if counts["failed"] else ""))
        message = getattr(self, "_engine_message", None)
        source = job.get("source_url") or ""
        self.job_message.set_text(message or (f"Source: {source}" if source else ""))

        self.job_buttons["review"].set_visible(status in PRE_DOWNLOAD)
        self.job_buttons["pause"].set_visible(status == "running")
        self.job_buttons["resume"].set_visible(status in ("paused", "completed"))
        self.job_buttons["retry_failed"].set_sensitive(counts["failed"] + counts.get("cancelled", 0) > 0)
        self.job_buttons["retry_failed"].set_visible(status not in PRE_DOWNLOAD)
        self.job_buttons["check_remaining"].set_visible(status in ("running", "paused", "completed")
                                                        and counts["not_checked"] > 0)
        self.job_buttons["cancel"].set_visible(status in ("running", "paused") + PRE_DOWNLOAD)
        self.job_buttons["delete"].set_visible(status in ("cancelled", "completed"))
        self.job_tracks.set_rows((track["id"], track) for track in job.get("tracks") or [])
        self._on_job_track_selected()

    def _on_job_track_selected(self):
        selected = self.job_tracks.selected()
        track = selected[0] if selected else None
        if track is None or track["state"] != "possible":
            self.decision_bar.set_visible(False)
            return
        match = (track.get("meta") or {}).get("match") or {}
        found = " – ".join(part for part in (match.get("artist"), match.get("title")) if part)
        self.decision_label.set_text(f"“{track['title']}” may already be in your library ({match.get('location')}): "
                                     f"{found}. {'; '.join(match.get('reasons') or [])}.")
        self.decision_label.set_tooltip_text(match.get("path"))
        self.decision_bar.set_visible(True)

    def _track_action(self, action):
        selected = self.job_tracks.selected()
        job_id = self.selected_job
        if not selected or job_id is None:
            return
        track_id = selected[0]["id"]

        def done(job):
            self._render_job(job)
            self._refresh_jobs()
            self._open_follow_up(job)

        self.call(lambda api: api.job_track_action(job_id, track_id, action), done)

    def _job_action(self, action):
        job_id = self.selected_job
        if job_id is None:
            return
        if action in ("cancel", "delete"):
            dialog = Adw.AlertDialog(
                heading="Cancel this sync?" if action == "cancel" else "Remove this job?",
                body=("Active downloads for this playlist will be stopped. Files already downloaded are kept."
                      if action == "cancel" else
                      "The job is removed from the list. Downloaded files are kept in SoulSync-Test."))
            dialog.add_response("no", "Keep")
            dialog.add_response("yes", "Cancel sync" if action == "cancel" else "Remove")
            dialog.set_response_appearance("yes", Adw.ResponseAppearance.DESTRUCTIVE)
            dialog.connect("response", lambda _d, response: response == "yes" and self._do_job_action(job_id, action))
            dialog.present(self.window)
            return
        self._do_job_action(job_id, action)

    def _do_job_action(self, job_id, action):
        def done(result):
            if action == "delete":
                self.selected_job = None
                self.detail_stack.set_visible_child_name("empty")
            self._refresh_jobs()
            self._refresh_job()
            self._open_follow_up(result)

        if action == "check_remaining":
            self.check_remaining(job_id)
            return
        if action == "cancel":
            self.window.cancel_job(job_id, done)      # reported only once the server confirms it
            return
        self.call(lambda api: api.job_action(job_id, action), done)

    # ----- Lifecycle ----- #

    def on_show(self):
        self._refresh_jobs()
        if self.view_stack.get_visible_child_name() == "review":
            self._on_view_changed()

    def on_tick(self):
        self._ticks += 1
        if self.view_stack.get_visible_child_name() == "review":
            # Every second while analysing, every 3 s while waiting (free space can change)
            if self.review.analysing or self._ticks % 3 == 0:
                self.review.refresh()
        if self.view_stack.get_visible_child_name() == "jobs":
            if self._ticks % 2 == 0:
                self._refresh_job()
            if self._ticks % 4 == 0:
                self._refresh_jobs()

    def on_connection_changed(self, connected):
        if connected:
            self._refresh_jobs()
            self.review.refresh()
            if self.playlist and any(t.get("match") in (None, "unknown") for t in self.playlist["tracks"]):
                self._check_library()
