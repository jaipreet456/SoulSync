"""Pre-download review of a playlist: what would be downloaded, from where, and how much space it needs.

The analysis itself runs on the server (it continues while the app is closed);
this view only shows the server's plan and sends the user's decisions.
Nothing is downloaded until the user confirms with "Download".
"""

from gi.repository import Adw, Gtk, Pango

from .. import applemusic, jobcontrol, secretstore
from ..applemusic import track_payload  # noqa: F401  (also used by the Playlist Sync page)
from .. import formatting as fmt
from ..widgets import Column, DataTable, StatCard, empty_state

APPLE_TOKEN_SECRET = "apple-developer-token"

CEILINGS = [("best", "Best quality"), ("hires", "Up to hi-res"), ("lossless", "Up to CD"),
            ("lossy", "MP3/AAC only")]
CATEGORY_LABELS = {"available": "In library", "download": "Download", "not_found": "Not found",
                   "not_checked": "Not checked", "possible": "Possible match", "skipped": "Left out", "pending": "Checking…",
                   "downloading": "Downloading", "downloaded": "Downloaded", "other": ""}
CATEGORY_CSS = {"available": "st-ok", "download": "st-active", "not_found": "st-bad", "not_checked": "st-wait",
                "possible": "st-wait",
                "skipped": "st-muted", "pending": "st-muted", "downloading": "st-active",
                "downloaded": "st-ok", "other": "st-muted"}
STATUS_LABELS = {"analyzing": "Analyzing", "review": "Ready for review", "running": "Downloading",
                 "paused": "Paused", "completed": "Completed", "cancelled": "Cancelled"}


def _artists(data):
    return ", ".join(data.get("artists") or []) or ""


def size_text(size, exact):
    if size is None:
        return "size unknown"
    return fmt.size(size) if exact else f"~{fmt.size(size)}"


def _category_text(data):
    label = CATEGORY_LABELS.get(data["category"], data["category"])
    if data["category"] in ("available", "possible") and (data.get("match") or {}).get("location"):
        return f"{label} · {data['match']['location']}"
    if data["category"] == "pending" and data.get("state") == "searching":
        return "Searching…"
    return label


def _chosen(data, key, default=""):
    chosen = data.get("chosen") or {}
    return chosen.get(key) if chosen.get(key) is not None else default


def _size_cell(data):
    chosen = data.get("chosen")
    return size_text(chosen["size"], chosen["exact"]) if chosen else ""


def _size_tooltip(data):
    chosen = data.get("chosen")
    if not chosen:
        return None
    lines = ["Exact size, as reported by the source." if chosen["exact"] else
             "Estimated from the track length and the file format (the source didn't report a size)."]
    if data.get("max_size") and data["max_size"] > (chosen["size"] or 0):
        lines.append(f"If a fallback source is needed: up to {fmt.size(data['max_size'])}.")
    return "\n".join(lines)


class ReviewView:
    """Embedded in the Playlist Sync page as its "Review" tab."""

    def __init__(self, page):
        self.page = page
        self.job_id = None
        self.plan = None
        self._loading = False
        self._detail_key = None
        self._rendering = False
        self._candidates = {}          # track id -> candidate list from the server, for the selected track
        self._retrieving = False

        self.stack = Gtk.Stack()
        self.stack.add_named(empty_state(
            "view-list-bullet-symbolic", "Nothing to review",
            "Load a playlist under New Sync and press Analyze. SoulSync checks your library, finds sources for "
            "the missing tracks and shows how much space they need — nothing is downloaded until you confirm."),
            "empty")
        self.stack.add_named(self._build(), "review")
        self.widget = self.stack

    # Layout #

    def _build(self):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        head = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        head.add_css_class("page-pad")

        title_row = Gtk.Box(spacing=10)
        self.title = Gtk.Label(xalign=0, hexpand=True, ellipsize=Pango.EllipsizeMode.END)
        self.title.add_css_class("playlist-name")
        self.status = Gtk.Label(valign=Gtk.Align.CENTER, ellipsize=Pango.EllipsizeMode.END, max_width_chars=18)
        self.status.add_css_class("badge")
        self.quality = Gtk.DropDown.new_from_strings([label for _key, label in CEILINGS])
        self.quality.set_valign(Gtk.Align.CENTER)
        self.quality.set_tooltip_text("Highest quality to download. The best available source at or below this "
                                      "level is chosen for each track (DSD → hi-res → CD lossless → MP3/AAC).")
        self.quality.connect("notify::selected", self._on_quality)
        title_row.append(self.title)
        title_row.append(self.quality)
        title_row.append(self.status)
        head.append(title_row)

        self.progress = Gtk.ProgressBar(show_text=True)
        self.progress_note = Gtk.Label(xalign=0, wrap=True, width_chars=20)
        self.progress_note.add_css_class("dim-label")
        self.progress_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        self.progress_box.append(self.progress)
        self.progress_box.append(self.progress_note)
        head.append(self.progress_box)

        # Playlist import: complete, or what is missing (never presented as complete when it isn't)
        self.import_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6, visible=False)
        self.import_label = Gtk.Label(xalign=0, wrap=True, width_chars=20)
        self.import_note = Gtk.Label(xalign=0, wrap=True, width_chars=20)
        self.import_note.add_css_class("dim-label")
        import_actions = Gtk.Box(spacing=8)
        self.retrieve_button = Gtk.Button(label="Retrieve missing tracks")
        self.retrieve_button.set_tooltip_text("Loads the playlist from Apple Music again and adds the tracks this "
                                              "review doesn't have yet; they are analysed before you can download.")
        self.retrieve_button.connect("clicked", lambda *_: self._retrieve_missing())
        self.accept_incomplete = Gtk.CheckButton()
        self.accept_incomplete.set_child(Gtk.Label(
            label="I understand the playlist is incomplete; allow downloading only the imported tracks",
            xalign=0, wrap=True, width_chars=20))
        self.accept_incomplete.connect("toggled", lambda *_: self.plan and self.render(self.plan))
        import_actions.append(self.retrieve_button)
        self.import_box.append(self.import_label)
        self.import_box.append(self.import_note)
        self.import_box.append(import_actions)
        self.import_box.append(self.accept_incomplete)
        head.append(self.import_box)

        # Songs Soulseek gave no answer for: not "not found", and never downloaded without another look here
        self.unchecked_box = Gtk.Box(spacing=8, visible=False)
        self.unchecked_label = Gtk.Label(xalign=0, wrap=True, width_chars=20, hexpand=True)
        self.unchecked_label.add_css_class("warning")
        check_button = Gtk.Button(label="Check remaining songs", valign=Gtk.Align.CENTER)
        check_button.set_tooltip_text("Searches only for the songs that were not checked. Found songs and your "
                                      "choices stay as they are, and nothing is downloaded until you confirm.")
        check_button.connect("clicked", lambda *_: self._check_remaining())
        self.unchecked_box.append(self.unchecked_label)
        self.unchecked_box.append(check_button)
        head.append(self.unchecked_box)

        # Summary: compact and capped in height, so the track list always has room
        summary = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        cards = Gtk.FlowBox(selection_mode=Gtk.SelectionMode.NONE, max_children_per_line=8, min_children_per_line=2,
                            column_spacing=8, row_spacing=8, homogeneous=True)
        self.cards = {}
        for key, label, css in (("total", "Playlist tracks", None), ("available", "Already available", "good"),
                                ("download", "To download", "accent"), ("not_found", "Not found", "bad"),
                                ("not_checked", "Not checked", "warn"), ("possible", "Possible match", "warn"), ("skipped", "Left out", None), ("downloaded", "Downloaded", "good")):
            card = StatCard(label, css=css)
            self.cards[key] = card
            cards.append(card)
        summary.append(cards)

        storage = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        storage.add_css_class("card")
        storage.add_css_class("info-card")
        heading = Gtk.Label(label="Storage", xalign=0)
        heading.add_css_class("heading")
        storage.append(heading)
        # Two small grids that sit side by side when there is room and stack when the window is narrow
        halves = Gtk.FlowBox(selection_mode=Gtk.SelectionMode.NONE, max_children_per_line=2, min_children_per_line=1,
                             column_spacing=24, row_spacing=4, homogeneous=True)
        halves.add_css_class("plain-flow")
        grids = [Gtk.Grid(column_spacing=14, row_spacing=4) for _ in range(2)]
        for grid in grids:
            halves.append(grid)
        self.rows = {}
        fields = (("drive", "Download drive"), ("free", "Free now"), ("after", "Free afterwards"),
                  ("reserve", "Reserve kept free"), ("size", "Download size"), ("split", "Exact + estimated"),
                  ("fallback", "With fallbacks"))
        for position, (key, label) in enumerate(fields):
            name = Gtk.Label(label=label, xalign=0)
            name.add_css_class("dim-label")
            value = Gtk.Label(xalign=0, hexpand=True, ellipsize=Pango.EllipsizeMode.END, width_chars=8,
                              selectable=True)
            grid, row = (grids[1], position) if position < 4 else (grids[0], position - 4)
            grid.attach(name, 0, row, 1, 1)
            grid.attach(value, 1, row, 1, 1)
            self.rows[key] = (name, value)
        storage.append(halves)
        summary.append(storage)

        summary_scroll = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, propagate_natural_height=True,
                                            max_content_height=230)
        summary_scroll.set_child(summary)
        head.append(summary_scroll)
        # Whether it fits is always visible, outside the scrolling summary
        self.space_note = Gtk.Label(xalign=0, wrap=True, width_chars=20)
        head.append(self.space_note)
        box.append(head)

        columns = [
            Column("#", lambda d: str(d["idx"] + 1), sort=lambda d: d["idx"], width=50, xalign=1, monospace=True),
            Column("Title", lambda d: d["title"], sort=lambda d: d["title"].lower(), expand=True, width=200),
            Column("Artist", _artists, sort=lambda d: _artists(d).lower(), width=150),
            Column("Result", _category_text, sort=lambda d: d["category"], kind="badge", width=150,
                   css=lambda d: [CATEGORY_CSS.get(d["category"], "st-muted")],
                   tooltip=lambda d: d.get("detail") or None),
            Column("Quality", lambda d: _chosen(d, "label"), sort=lambda d: _chosen(d, "label"), width=140),
            Column("Source", lambda d: _chosen(d, "user"), sort=lambda d: _chosen(d, "user"), width=120),
            Column("Size", _size_cell, sort=lambda d: _chosen(d, "size", 0) or 0, width=100, xalign=1,
                   monospace=True, tooltip=_size_tooltip),
        ]
        self.table = DataTable(columns, multi=False, on_selection_changed=self._on_track_selected)
        self.table.set_vexpand(True)
        box.append(self.table)

        self.details = Gtk.Revealer(transition_type=Gtk.RevealerTransitionType.SLIDE_UP)
        details_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        details_box.add_css_class("page-pad")
        details_box.add_css_class("track-details")
        self.detail_title = Gtk.Label(xalign=0, wrap=True, width_chars=20)
        self.detail_title.add_css_class("heading")
        self.detail_text = Gtk.Label(xalign=0, wrap=True, selectable=True, width_chars=20)
        self.detail_text.add_css_class("dim-label")
        self.candidates = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        self.candidates.add_css_class("boxed-list")
        self.candidates.connect("row-activated", self._on_candidate)
        candidates_scroll = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, max_content_height=120,
                                               propagate_natural_height=True)
        candidates_scroll.set_child(self.candidates)
        self.candidates_scroll = candidates_scroll
        self.detail_buttons = Gtk.Box(spacing=6)
        for name in ("detail_title", "detail_text"):
            details_box.append(getattr(self, name))
        details_box.append(candidates_scroll)
        details_box.append(self.detail_buttons)
        self.details.set_child(details_box)
        box.append(self.details)

        bar = Gtk.ActionBar()
        self.cancel_button = Gtk.Button(label="Cancel")
        self.cancel_button.add_css_class("destructive-action")
        self.cancel_button.connect("clicked", lambda *_: self._cancel())
        self.retry_button = Gtk.Button(label="Search again", tooltip_text="Search again for the tracks that were not found")
        self.retry_button.connect("clicked", lambda *_: self._retry())
        self.jobs_button = Gtk.Button(label="Open in Sync Jobs")
        self.jobs_button.connect("clicked", lambda *_: self.page.show_job(self.job_id))
        self.retry_button.set_visible(False)
        self.jobs_button.set_visible(False)
        bar.pack_start(self.cancel_button)
        bar.pack_start(self.retry_button)
        bar.pack_start(self.jobs_button)
        self.download_button = Gtk.Button(label="Download")
        self.download_button.add_css_class("suggested-action")
        self.download_button.connect("clicked", lambda *_: self._confirm())
        bar.pack_end(self.download_button)
        box.append(bar)
        return box

    def _set_row(self, key, text):
        self.rows[key][1].set_text(text)
        self.rows[key][1].set_tooltip_text(text)

    # Data #

    def set_job(self, job_id):
        if job_id != self.job_id:
            self.job_id = job_id
            self.plan = None
            self._detail_key = None
            self._candidates = {}
            self.accept_incomplete.set_active(False)
            self.table.clear()
            self.details.set_reveal_child(False)
        self.stack.set_visible_child_name("review" if job_id else "empty")
        self.refresh()

    def refresh(self):
        job_id = self.job_id
        if job_id is None or self._loading:
            return
        self._loading = True

        def done(plan):
            self._loading = False
            if job_id == self.job_id:
                self.render(plan)

        def failed(error):
            self._loading = False
            if getattr(error, "status", None) == 404 and job_id == self.job_id:
                self.set_job(None)

        self.page.call(lambda api: api.job_review(job_id), done, failed, quiet=True)

    @property
    def analysing(self):
        return bool(self.plan) and self.plan["job"]["status"] == "analyzing"

    def render(self, plan):
        self.plan = plan
        job, counts, size, space, progress = plan["job"], plan["counts"], plan["size"], plan["space"], \
            plan["progress"]
        status = job["status"]
        pre_download = status in ("analyzing", "review")
        self.title.set_text(job["name"])
        self.status.set_text(STATUS_LABELS.get(status, status))
        for css in ("st-ok", "st-active", "st-wait", "st-muted", "st-bad"):
            self.status.remove_css_class(css)
        self.status.add_css_class({"analyzing": "st-active", "review": "st-wait", "running": "st-active",
                                   "completed": "st-ok"}.get(status, "st-muted"))

        # Progress
        total = progress["total"] or 1
        self.progress_box.set_visible(status == "analyzing")
        self.progress.set_fraction(progress["analysed"] / total)
        self.progress.set_text(f"Analyzing {progress['analysed']} of {progress['total']} tracks")
        note = []
        if progress.get("message"):
            note.append(progress["message"])
        if progress.get("searching"):
            note.append(progress["searching"])
        if progress.get("eta_s"):
            note.append(f"about {fmt.eta(progress['eta_s'])} left")
        note.append("Continues on the server if you close SoulSync.")
        self.progress_note.set_text(" · ".join(note))

        for key, card in self.cards.items():
            card.set_value(counts.get(key, 0))
        self.unchecked_box.set_visible(status not in ("analyzing", "cancelled") and counts["not_checked"] > 0)
        if counts["not_checked"]:
            self.unchecked_label.set_text(
                f"{counts['not_checked']} song{'s were' if counts['not_checked'] != 1 else ' was'} not checked, because "
                "Soulseek stopped delivering search results. "
                + ("Checking them again opens a separate review; nothing of it is downloaded until you confirm it."
                   if not pre_download else
                   "You can download the songs that were found now and check the rest later."
                   if counts["download"] else "Check them again when Soulseek works (see Troubleshooting)."))

        report = plan.get("import")
        import_incomplete = bool(report) and not report.get("complete")
        self.import_box.set_visible(bool(report))
        for css in ("success", "warning"):
            self.import_label.remove_css_class(css)
        if report:
            self.import_label.set_text("Playlist import — " + (report.get("message") or ""))
            self.import_label.add_css_class("warning" if import_incomplete else "success")
            self.import_note.set_text(report.get("note") or "")
            self.import_note.set_visible(import_incomplete and bool(report.get("note")))
        self.retrieve_button.set_visible(import_incomplete and pre_download)
        self.retrieve_button.set_sensitive(not self._retrieving)
        self.retrieve_button.set_label("Retrieving…" if self._retrieving else "Retrieve missing tracks")
        self.accept_incomplete.set_visible(import_incomplete and status == "review")
        if not import_incomplete and self.accept_incomplete.get_active():
            self.accept_incomplete.set_active(False)

        # Storage
        self._set_row("size", 
            ("about " if size["estimated"] else "") + fmt.size(size["total"]) + (" so far" if status == "analyzing"
                                                                                 else ""))
        self._set_row("split", 
            f"{fmt.size(size['exact'])} exact ({size['exact_tracks']}) + "
            f"~{fmt.size(size['estimated'])} estimated ({size['estimated_tracks']})"
            + (f" · {size['unknown_tracks']} unknown" if size.get("unknown_tracks") else ""))
        self._set_row("fallback", f"up to {fmt.size(size['max_total'])}")
        for widget in self.rows["fallback"]:
            widget.set_visible(size["max_total"] > size["total"])
        drive = space.get("drive") or "download"
        self._set_row("drive", f"{drive}" + ("" if space.get("drive_online") else " (unavailable)"))
        self._set_row("free", fmt.size(space.get("free")))
        self._set_row("after", fmt.size(space.get("after")) if space.get("after") is not None else "—")
        self._set_row("reserve", fmt.size(space.get("min_free")))
        incomplete = space.get("incomplete")
        if incomplete:
            self.rows["free"][1].set_tooltip_text(
                f"Nicotine+'s incomplete-downloads folder is on another drive: {fmt.size(incomplete['free'])} free; "
                f"the files downloading at the same time need up to {fmt.size(incomplete['needed'])}.")
        for css in ("success", "error"):
            self.space_note.remove_css_class(css)
        if space["ok"]:
            self.space_note.set_text(f"Fits: at least {fmt.size(space['min_free'])} stays free on the {drive} drive"
                                     + (" even if fallback sources are needed." if size["max_total"] > size["total"]
                                        else "."))
            self.space_note.add_css_class("success")
        else:
            self.space_note.set_text(" ".join(space["problems"]))
            self.space_note.add_css_class("error")

        # Quality ceiling (don't send a change back while rendering)
        self._rendering = True
        keys = [key for key, _label in CEILINGS]
        self.quality.set_selected(keys.index(plan["ceiling"]) if plan["ceiling"] in keys else 0)
        self.quality.set_sensitive(pre_download)
        self._rendering = False

        # Buttons
        downloadable = counts["download"]
        self.cancel_button.set_visible(pre_download)
        self.cancel_button.set_label("Cancel analysis" if status == "analyzing" else "Cancel")
        self.retry_button.set_visible(status == "review" and counts["not_found"] > 0)
        self.jobs_button.set_visible(not pre_download)
        self.download_button.set_visible(pre_download)
        if status == "analyzing":
            self.download_button.set_label("Analyzing…")
            self.download_button.set_sensitive(False)
            self.download_button.set_tooltip_text("Available when the analysis is finished")
        else:
            self.download_button.set_label(f"Download {downloadable} track{'s' if downloadable != 1 else ''} "
                                           f"({'~' if size['estimated'] else ''}{fmt.size(size['total'])})"
                                           if downloadable else "Nothing to download")
            blocked_by_import = import_incomplete and not self.accept_incomplete.get_active()
            self.download_button.set_sensitive(downloadable > 0 and space["ok"] and not blocked_by_import)
            self.download_button.set_tooltip_text(
                " ".join(space["problems"]) if not space["ok"] else
                "The playlist was not imported completely: retrieve the missing tracks, or tick the box above to "
                "download only the imported ones." if blocked_by_import else None)

        self.table.set_rows((track["id"], track) for track in plan.get("tracks") or [])
        self._on_track_selected()

    # Track details #

    def _selected_track(self):
        selected = self.table.selected()
        if not selected or not self.plan:
            return None
        track_id = selected[0]["id"]
        return next((track for track in self.plan.get("tracks") or [] if track["id"] == track_id), None)

    def _on_track_selected(self):
        track = self._selected_track()
        if track is None:
            self.details.set_reveal_child(False)
            self._detail_key = None
            return
        status = self.plan["job"]["status"]
        key = (track["id"], track["category"], track["state"], (track.get("chosen") or {}).get("index"),
               track.get("pool_size"), self.plan["ceiling"], status)
        self.details.set_reveal_child(True)
        if key == self._detail_key:
            return
        self._detail_key = key
        editable = status in ("analyzing", "review")

        self.detail_title.set_text(f"{track['title']} — {_artists(track)}")
        match = track.get("match") or {}
        category = track["category"]
        if category == "available":
            text = f"Already in your library on the {match.get('location')}: {match.get('path') or ''}"
        elif category == "possible":
            found = " – ".join(part for part in (match.get("artist"), match.get("title")) if part)
            text = (f"May already be in your library ({match.get('location')}): {found}. "
                    f"{'; '.join(match.get('reasons') or [])}. It is only downloaded if you choose so.")
        elif category == "download":
            chosen = track["chosen"]
            text = (f"Will be downloaded from {chosen['user']}: {chosen['label']}, "
                    f"{size_text(chosen['size'], chosen['exact'])}"
                    f"{'' if chosen['exact'] else ' (estimated)'}. Choose another source below. If it fails, the "
                    "ones marked as fallback are used in that order; no other source is.")
        elif category == "not_found":
            text = track.get("detail") or "No suitable source was found on Soulseek."
        elif category == "not_checked":
            text = ("Not checked: Soulseek delivered no search results at all when this song was searched for, so it "
                    "may well be available.")
        elif category == "skipped":
            text = "Left out: it won't be downloaded."
        else:
            text = track.get("detail") or ""
        self.detail_text.set_text(text)

        self._fill_candidates([], None, editable)
        if category == "download" and track.get("pool_size"):
            self._load_candidates(track["id"], key, editable)

        child = self.detail_buttons.get_first_child()
        while child is not None:
            following = child.get_next_sibling()
            self.detail_buttons.remove(child)
            child = following
        actions = []
        if editable:
            if category == "possible":
                actions = [("have", "Mark as in library"), ("download", "Download anyway")]
            elif category == "download":
                actions = [("skip", "Leave out")]
            elif category == "skipped":
                actions = [("include", "Include again")]
        for action, label in actions:
            button = Gtk.Button(label=label)
            button.connect("clicked", lambda _b, a=action, t=track["id"]: self._track_action(t, a))
            self.detail_buttons.append(button)
        self.detail_buttons.set_visible(bool(actions))

    def _load_candidates(self, track_id, key, editable):
        """The candidate list of one track (not part of the plan: it would be megabytes for big playlists)."""
        job_id = self.job_id

        def done(result):
            if self._detail_key == key and self.job_id == job_id:
                self._fill_candidates(result.get("pool") or [], result.get("chosen"), editable)

        self.page.call(lambda api: api.job_track_candidates(job_id, track_id), done, quiet=True)

    def _fill_candidates(self, pool, chosen_index, editable):
        child = self.candidates.get_first_child()
        while child is not None:
            following = child.get_next_sibling()
            self.candidates.remove(child)
            child = following
        self.candidates_scroll.set_visible(bool(pool))
        for cand in pool:
            row = Gtk.ListBoxRow(activatable=editable and cand["allowed"] and cand["index"] != chosen_index)
            row.cand_index = cand["index"]
            line = Gtk.Box(spacing=10, margin_start=8, margin_end=8, margin_top=4, margin_bottom=4)
            mark = Gtk.Image.new_from_icon_name("object-select-symbolic") if cand["index"] == chosen_index \
                else Gtk.Image()
            mark.set_size_request(16, -1)
            label = Gtk.Label(xalign=0, hexpand=True, ellipsize=Pango.EllipsizeMode.END,
                              label=f"{cand['label']} · {cand['user']}")
            label.set_tooltip_text(cand["path"] + ("\n" + "; ".join(cand["flags"]) if cand["flags"] else ""))
            availability = "free slot" if cand.get("free_slot") else f"queue {cand.get('queue') or 0}"
            use = ("above quality limit" if not cand["allowed"] else "not used" if cand["order"] is None
                   else "chosen" if cand["order"] == 0 else f"fallback {cand['order']}")
            extra = Gtk.Label(label=f"{size_text(cand['size'], cand['exact'])} · {availability} · {use}")
            extra.add_css_class("dim-label")
            line.append(mark)
            line.append(label)
            line.append(extra)
            row.set_child(line)
            row.set_sensitive(cand["allowed"])
            self.candidates.append(row)

    # Actions #

    def _after_change(self, _result=None):
        self._detail_key = None
        self.refresh()

    def _track_action(self, track_id, action, candidate=None):
        job_id = self.job_id
        self.page.call(lambda api: api.job_track_action(job_id, track_id, action, candidate), self._after_change)

    def _on_candidate(self, _listbox, row):
        track = self._selected_track()
        if track is not None and row.get_activatable():
            self._track_action(track["id"], "choose", row.cand_index)

    def _on_quality(self, *_):
        if self._rendering or self.job_id is None:
            return
        ceiling = CEILINGS[self.quality.get_selected()][0]
        job_id = self.job_id

        def done(plan):
            self._detail_key = None
            self.render(plan)

        self.page.call(lambda api: api.job_quality(job_id, ceiling), done)

    def _retry(self):
        job_id = self.job_id
        self.page.call(lambda api: api.job_action(job_id, "retry_failed"), self._after_change)

    def _check_remaining(self):
        job_id = self.job_id
        self.page.check_remaining(job_id)

    def _cancel(self):
        job_id = self.job_id
        dialog = Adw.AlertDialog(
            heading="Cancel this playlist?",
            body="Nothing has been downloaded for it. The analysis and your choices are discarded.")
        dialog.add_response("no", "Keep")
        dialog.add_response("yes", "Cancel playlist")
        dialog.set_response_appearance("yes", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response("no")
        dialog.set_close_response("no")
        dialog.connect("response", lambda _d, response: response == "yes" and self.page.window.cancel_job(
            job_id, self._after_change))
        dialog.present(self.page.window)

    def _confirm(self):
        plan = self.plan
        if not plan or plan["job"]["status"] != "review":
            return
        counts, size, space = plan["counts"], plan["size"], plan["space"]
        lines = [f"{counts['download']} track{'s' if counts['download'] != 1 else ''}, "
                 f"{'about ' if size['estimated'] else ''}{fmt.size(size['total'])}"
                 + (f" ({fmt.size(size['exact'])} exact + ~{fmt.size(size['estimated'])} estimated)"
                    if size["estimated"] else "") + f", to the {space.get('drive') or 'download'} drive.",
                 f"About {fmt.size(space.get('after'))} will remain free there "
                 f"(at least {fmt.size(space['min_free'])} is always kept free)."]
        unresolved = [track["title"] for track in plan.get("tracks") or [] if track["category"] == "possible"]
        if unresolved:
            shown = ", ".join(f"“{title}”" for title in unresolved[:5]) + (" …" if len(unresolved) > 5 else "")
            lines.append(f"{len(unresolved)} possible match{'es' if len(unresolved) != 1 else ''} not decided "
                         f"will not be downloaded: {shown}.")
        if counts["not_found"]:
            lines.append(f"{counts['not_found']} track{'s were' if counts['not_found'] != 1 else ' was'} not found.")
        if counts["not_checked"]:
            lines.append(f"{counts['not_checked']} track{'s were' if counts['not_checked'] != 1 else ' was'} not "
                         "checked, because Soulseek delivered no search results. They are not downloaded; when you "
                         "check them later, they get their own review.")
        report = plan.get("import")
        if report and not report.get("complete"):
            lines.insert(0, f"The playlist is incomplete — {report.get('message')}. Only the imported tracks "
                            "are downloaded; the rest are not part of this download.")
        lines.append("For each song you approve the chosen source and the fallbacks listed under it. If all of them "
                     "fail, the song is marked as failed; any other source needs a new review.")
        lines.append("Free space is checked again on the server before anything starts.")
        dialog = Adw.AlertDialog(heading="Start downloading?", body="\n\n".join(lines))
        dialog.add_response("cancel", "Not yet")
        dialog.add_response("download", "Download")
        dialog.set_response_appearance("download", Adw.ResponseAppearance.SUGGESTED)
        dialog.set_default_response("cancel")
        dialog.set_close_response("cancel")
        dialog.connect("response", lambda _d, response: response == "download" and self._do_confirm())
        dialog.present(self.page.window)

    def _do_confirm(self):
        job_id = self.job_id

        def done(plan):
            self.render(plan)
            self.page.toast(f"Downloading {plan['counts']['download']} track(s) on the server")
            self.page.show_job(job_id)

        def failed(error):
            unknown = isinstance(error, jobcontrol.StartNotConfirmed)
            dialog = Adw.AlertDialog(heading="Download not confirmed" if unknown else "Download not started",
                                     body=str(error))
            dialog.add_response("ok", "OK")
            dialog.present(self.page.window)
            self.refresh()

        report = (self.plan or {}).get("import")
        accept = bool(report) and not report.get("complete") and self.accept_incomplete.get_active()
        window = self.page.window
        self.page.call(lambda _api: jobcontrol.confirm_download(
            window.current_api, job_id, accept, on_failure=window.connection.request_failed), done, failed)

    def _retrieve_missing(self):
        """Import the playlist again and add what this review is missing (the server skips what it has)."""
        plan = self.plan
        url = (plan or {}).get("job", {}).get("source_url")
        if not plan or not url or self._retrieving:
            return
        job_id = self.job_id
        token = secretstore.lookup(APPLE_TOKEN_SECRET)
        self._retrieving = True
        self.render(plan)

        def fetch(api):              # runs in a worker thread
            playlist = applemusic.fetch_playlist(url, token)
            tracks = [track_payload(track) for track in playlist["tracks"]]
            return playlist, api.job_add_tracks(job_id, tracks, playlist["import"])

        def done(result):
            self._retrieving = False
            playlist, added = result
            report = playlist["import"]
            if job_id == self.job_id:
                self.render(added["plan"])
            message = f"Added {added['added']} track(s); they are analysed now." if added["added"] else \
                "No new tracks were found."
            if not report["complete"]:
                message += " " + report["message"] + "."
            self.page.toast(message)

        def failed(error):
            self._retrieving = False
            if self.plan:
                self.render(self.plan)
            self.page.toast(f"Could not retrieve the playlist: {error}")

        self.page.call(fetch, done, failed)

