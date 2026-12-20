"""Settings: client connection + server-side (bridge) preferences."""

import time

from gi.repository import Adw, Gtk

from .. import applemusic, secretstore
from ..connection import TOKEN_SECRET
from ..widgets import run_async
from .base import Page
from .review import APPLE_TOKEN_SECRET

SERVER_SPIN = [
    # key, title, subtitle, min, max, step, digits
    ("min_free_gb", "Minimum free space (GB)", "Downloads wait or pause below this; never lower than 5 GB",
     5, 500, 0.5, 1),
    ("max_candidates", "Sources to try per track", "Next-best file is tried when one fails", 1, 20, 1, 0),
    ("queue_timeout_min", "Queue timeout (minutes)", "Give up on a source stuck in a remote queue", 1, 240, 1, 0),
    ("stall_timeout_min", "Stall timeout (minutes)", "Give up when a transfer makes no progress", 1, 120, 1, 0),
    ("search_wait_s", "Search listening time (seconds)", "How long to collect results per track", 5, 120, 1, 0),
    ("search_interval_s", "Pause between searches (seconds)", "Keeps automated searching gentle on the network",
     3, 120, 1, 0),
    ("max_parallel_downloads", "Parallel playlist downloads", "", 1, 10, 1, 0),
    ("duration_tolerance_s", "Duration tolerance (seconds)", "Max difference from the Apple Music track length",
     1, 30, 1, 0),
    ("min_mp3_kbps", "Minimum MP3 bitrate (kbps)", "Fallback only; 256 or lower also accepts V0", 128, 320, 32, 0),
    ("min_aac_kbps", "Minimum AAC / Ogg bitrate (kbps)", "Fallback only", 128, 512, 32, 0),
]
SERVER_SWITCH = [
    ("prefer_dsd", "Prefer DSD", "Rank genuine DSD above hi-res PCM"),
    ("allow_lossy", "Allow lossy fallback", "Use MP3/AAC when no lossless copy is available"),
    ("verify_downloads", "Verify downloads", "Check codec, sample rate, bit depth and spectrum after download"),
    ("reject_suspect_lossless", "Reject fake lossless (playlists)",
     "Quarantine lossless files transcoded from MP3/AAC and try the next source"),
]


class SettingsPage(Page):
    title = "Settings"
    subtitle = ""

    def __init__(self, window):
        super().__init__(window)
        self.server = {}
        self.server_rows = {}
        config = window.config

        scrolled = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER)
        prefs = Adw.PreferencesPage()
        scrolled.set_child(prefs)
        self.widget = scrolled

        # Connection #
        group = Adw.PreferencesGroup(title="Connection",
                                     description="SoulSync talks to the SoulSync Bridge plugin inside Nicotine+ "
                                                 "through an SSH tunnel with a dedicated, restricted key.")
        self.mode_row = Adw.ComboRow(title="Connection type",
                                     model=Gtk.StringList.new(["SSH tunnel (recommended)", "Direct URL (developer)"]))
        self.mode_row.set_selected(0 if config.connection == "ssh" else 1)
        self.host_row = Adw.EntryRow(title="Server address", text=config.host)
        self.user_row = Adw.EntryRow(title="SSH user", text=config.ssh_user)
        self.key_row = Adw.EntryRow(title="SSH key file", text=config.ssh_key)
        self.port_row = Adw.SpinRow.new_with_range(1, 65535, 1)
        self.port_row.set_title("SSH port")
        self.port_row.set_value(config.ssh_port)
        self.url_row = Adw.EntryRow(title="Direct URL", text=config.direct_url)
        self.token_row = Adw.PasswordEntryRow(title="API token (only needed for Direct URL)")
        for row in (self.mode_row, self.host_row, self.user_row, self.key_row, self.port_row, self.url_row,
                    self.token_row):
            group.add(row)
        buttons = Gtk.Box(spacing=8, margin_top=10)
        save = Gtk.Button(label="Save & reconnect")
        save.add_css_class("suggested-action")
        save.connect("clicked", lambda *_: self._save_connection())
        pair = Gtk.Button(label="Pair again")
        pair.set_tooltip_text("Fetch a fresh API token from the server")
        pair.connect("clicked", lambda *_: self._pair())
        buttons.append(save)
        buttons.append(pair)
        group.add(buttons)
        prefs.add(group)

        # Server-side settings #
        self.roots_group = Adw.PreferencesGroup(
            title="Library folders (on the server)",
            description="Music in these folders — on any drive — is shown as one library, and every track is "
                        "checked against all of them before anything is downloaded. Folders are only read, "
                        "never changed. Changes take effect with “Apply server settings”.")
        self.root_rows = []
        self.pending_roots = None
        self.root_details = {}
        self.root_add_row = Adw.EntryRow(title="Add a folder (full path on the server)", show_apply_button=True)
        self.root_add_row.connect("apply", lambda *_: self._add_root())
        self.roots_group.add(self.root_add_row)
        prefs.add(self.roots_group)

        self.server_group_storage = Adw.PreferencesGroup(
            title="Storage (on the server)",
            description="All SoulSync downloads go into this folder. It must be new or a folder SoulSync created; "
                        "your existing collection is never written to. SoulSync remembers which drive it is on "
                        "and never downloads while that drive is unavailable.")
        self.dest_row = Adw.EntryRow(title="Download folder")
        self.folder_tpl_row = Adw.EntryRow(title="Folder layout  ({artist}, {album}, {year})")
        self.file_tpl_row = Adw.EntryRow(title="File name  ({title}, {track}, {artist})")
        for row in (self.dest_row, self.folder_tpl_row, self.file_tpl_row):
            self.server_group_storage.add(row)
        prefs.add(self.server_group_storage)

        quality = Adw.PreferencesGroup(title="Audio quality")
        for key, title, subtitle in SERVER_SWITCH:
            row = Adw.SwitchRow(title=title, subtitle=subtitle)
            self.server_rows[key] = row
            quality.add(row)
        prefs.add(quality)

        automation = Adw.PreferencesGroup(title="Downloads and playlist automation")
        for key, title, subtitle, low, high, step, digits in SERVER_SPIN:
            row = Adw.SpinRow.new_with_range(low, high, step)
            row.set_title(title)
            if subtitle:
                row.set_subtitle(subtitle)
            row.set_digits(digits)
            self.server_rows[key] = row
            (automation if key not in ("min_mp3_kbps", "min_aac_kbps") else quality).add(row)
        prefs.add(automation)

        apply_group = Adw.PreferencesGroup()
        apply_box = Gtk.Box(spacing=8)
        self.apply_button = Gtk.Button(label="Apply server settings")
        self.apply_button.add_css_class("suggested-action")
        self.apply_button.connect("clicked", lambda *_: self._apply_server())
        revert = Gtk.Button(label="Revert")
        revert.connect("clicked", lambda *_: self._load_server())
        apply_box.append(self.apply_button)
        apply_box.append(revert)
        apply_group.add(apply_box)
        prefs.add(apply_group)

        # Apple Music #
        apple = Adw.PreferencesGroup(
            title="Apple Music",
            description="Without a token, playlists are read from Apple's public web page, which lists only the "
                        "first 300 tracks; SoulSync then marks the import as incomplete. With your own Apple "
                        "Music developer token (needs an Apple Developer Program membership) every track is "
                        "imported, with ISRC codes. The token is kept in your keyring, never in a file or on "
                        "the server. How to create one: docs/APPLE_MUSIC.md.")
        self.storefront_row = Adw.EntryRow(title="Storefront (country code)", text=config.storefront)
        self.apple_status_row = Adw.ActionRow(title="Developer token", subtitle="—")
        self.apple_remove = Gtk.Button(label="Remove", valign=Gtk.Align.CENTER)
        self.apple_remove.connect("clicked", lambda *_: self._remove_apple_token())
        self.apple_status_row.add_suffix(self.apple_remove)
        self.apple_token_row = Adw.PasswordEntryRow(title="Paste a new developer token")
        apple.add(self.storefront_row)
        apple.add(self.apple_status_row)
        apple.add(self.apple_token_row)
        save_apple = Gtk.Button(label="Save", halign=Gtk.Align.START, margin_top=10)
        save_apple.connect("clicked", lambda *_: self._save_apple())
        apple.add(save_apple)
        prefs.add(apple)
        self._show_apple_token()

        # Bridge #
        bridge = Adw.PreferencesGroup(title="SoulSync Bridge")
        self.bridge_row = Adw.ActionRow(title="Bridge status", subtitle="—")
        log_button = Gtk.Button(label="View log", valign=Gtk.Align.CENTER)
        log_button.connect("clicked", lambda *_: self._show_log())
        reload_button = Gtk.Button(label="Reload plugin", valign=Gtk.Align.CENTER)
        reload_button.set_tooltip_text("Restart the bridge inside Nicotine+ (e.g. after an update)")
        reload_button.connect("clicked", lambda *_: self._reload_bridge())
        self.bridge_row.add_suffix(log_button)
        self.bridge_row.add_suffix(reload_button)
        bridge.add(self.bridge_row)
        prefs.add(bridge)

    # Lifecycle #

    def on_show(self):
        self._load_server()

    def on_connection_changed(self, connected):
        if connected and self.window.current == "settings":
            self._load_server()

    # Client settings #

    def _save_connection(self):
        config = self.window.config
        config.connection = "ssh" if self.mode_row.get_selected() == 0 else "direct"
        config.host = self.host_row.get_text().strip()
        config.ssh_user = self.user_row.get_text().strip()
        config.ssh_key = self.key_row.get_text().strip()
        config.ssh_port = int(self.port_row.get_value())
        config.direct_url = self.url_row.get_text().strip()
        token = self.token_row.get_text().strip()
        if token:
            secretstore.store(TOKEN_SECRET, token, "SoulSync Bridge API token")
            self.token_row.set_text("")
        config.save()
        self.window.connection.reconnect()
        self.toast("Connection settings saved")

    def _pair(self):
        connection = self.window.connection

        def done(_token):
            self.toast("Paired with the server")
            connection.reconnect()

        run_async(connection.fetch_token, done, lambda error: self.toast(str(error)))

    def _save_apple(self):
        config = self.window.config
        token = self.apple_token_row.get_text().strip()
        if token:
            info = applemusic.token_info(token)
            if not info["valid_format"]:
                self.toast("That doesn't look like an Apple Music developer token (an ES256 JWT with key ID and "
                           "team ID). Nothing was saved.")
                return
            if info["expires"] and info["expires"] < time.time():
                self.toast("That token has already expired. Nothing was saved.")
                return
            secretstore.store(APPLE_TOKEN_SECRET, token, "SoulSync Apple Music developer token")
            self.apple_token_row.set_text("")
        config.storefront = self.storefront_row.get_text().strip().lower() or "us"
        config.save()
        self._show_apple_token()
        self.toast("Apple Music settings saved")

    def _remove_apple_token(self):
        secretstore.clear(APPLE_TOKEN_SECRET)
        self._show_apple_token()
        self.toast("Apple Music developer token removed")

    def _show_apple_token(self):
        """Whether a token is stored and when it expires — never the token itself."""
        token = secretstore.lookup(APPLE_TOKEN_SECRET)
        self.apple_remove.set_visible(bool(token))
        if not token:
            self.apple_status_row.set_subtitle("Not set — long playlists are imported only up to 300 tracks")
            return
        expires = applemusic.token_info(token)["expires"]
        if not expires:
            self.apple_status_row.set_subtitle("Set")
        elif expires < time.time():
            self.apple_status_row.set_subtitle(f"Expired on {time.strftime('%Y-%m-%d', time.localtime(expires))} "
                                               "— create a new one")
        else:
            days = int((expires - time.time()) // 86400)
            self.apple_status_row.set_subtitle(f"Set, valid until {time.strftime('%Y-%m-%d', time.localtime(expires))}"
                                               + (f" ({days} days left)" if days < 30 else ""))

    # Server settings #

    def _load_server(self):
        def done(payload):
            self.server = payload.get("settings") or {}
            self._fill_server()

        self.call(lambda api: api.settings(), done, quiet=True)
        self.call(lambda api: api.status(), self._fill_bridge, quiet=True)

    def _fill_roots(self):
        for row in self.root_rows:
            self.roots_group.remove(row)
        self.root_rows = []
        roots = self.pending_roots if self.pending_roots is not None else (self.server.get("library_roots") or [])
        for path in roots:
            details = self.root_details.get(path) or {}
            parts = [details.get("location") or ""]
            if details.get("state"):
                parts.append({"online": "available", "offline": "unavailable", "suspect": "check needed",
                              "new": "not scanned yet"}.get(details["state"], details["state"]))
            if details.get("files") is not None and details.get("state"):
                parts.append(f"{details['files']} tracks")
            if path not in (self.server.get("library_roots") or []):
                parts = ["will be added"]
            row = Adw.ActionRow(title=path, subtitle=" · ".join(part for part in parts if part))
            row.set_title_selectable(True)
            remove = Gtk.Button(icon_name="list-remove-symbolic", valign=Gtk.Align.CENTER,
                                tooltip_text="Stop using this folder (nothing on disk is changed)")
            remove.add_css_class("flat")
            remove.connect("clicked", lambda _b, p=path: self._remove_root(p))
            row.add_suffix(remove)
            self.roots_group.add(row)
            self.root_rows.append(row)

    def _add_root(self):
        path = self.root_add_row.get_text().strip().rstrip("/") or "/"
        roots = list(self.pending_roots if self.pending_roots is not None else self.server.get("library_roots") or [])
        if not path.startswith("/"):
            self.toast("Enter the folder's full path on the server, e.g. /mnt/disk/Music")
            return
        if path not in roots:
            roots.append(path)
        self.pending_roots = roots
        self.root_add_row.set_text("")
        self._fill_roots()

    def _remove_root(self, path):
        roots = list(self.pending_roots if self.pending_roots is not None else self.server.get("library_roots") or [])
        self.pending_roots = [root for root in roots if root != path]
        self._fill_roots()

    def _fill_server(self):
        settings = self.server
        self.pending_roots = None
        self._fill_roots()
        self.dest_row.set_text(settings.get("dest_root", ""))
        self.folder_tpl_row.set_text(settings.get("folder_template", ""))
        self.file_tpl_row.set_text(settings.get("file_template", ""))
        for key, row in self.server_rows.items():
            if key not in settings:
                continue
            if isinstance(row, Adw.SwitchRow):
                row.set_active(bool(settings[key]))
            else:
                row.set_value(float(settings[key]))

    def _fill_bridge(self, status):
        library = status.get("library") or {}
        self.root_details = {root["path"]: root for drive in library.get("drives") or []
                             for root in drive.get("roots") or []}
        if self.server:
            self._fill_roots()
        destination = status.get("destination") or {}
        if destination:
            state = "available" if destination.get("online") else f"unavailable — {destination.get('message')}"
            self.dest_row.set_tooltip_text(f"Download drive: {destination.get('label') or 'unknown'} ({state})")
        verify = "verification available" if status.get("verify_available") else "ffmpeg missing: no verification"
        self.bridge_row.set_subtitle(f"v{status.get('version')} in Nicotine+ {status.get('nicotine_version')} · "
                                     f"{verify}")

    def _apply_server(self):
        if not self.server:
            self.toast("Not connected")
            return
        changes = {
            "dest_root": self.dest_row.get_text().strip(),
            "folder_template": self.folder_tpl_row.get_text().strip(),
            "file_template": self.file_tpl_row.get_text().strip(),
        }
        if self.pending_roots is not None:
            changes["library_roots"] = self.pending_roots
        for key, row in self.server_rows.items():
            if isinstance(row, Adw.SwitchRow):
                changes[key] = row.get_active()
            else:
                value = row.get_value()
                changes[key] = int(value) if isinstance(self.server.get(key), int) else float(value)
        changes = {key: value for key, value in changes.items() if self.server.get(key) != value}
        if not changes:
            self.toast("Nothing changed")
            return

        def done(payload):
            self.server = payload.get("settings") or self.server
            self._fill_server()
            self.toast("Server settings applied" + (" · rescanning the library" if "library_roots" in changes
                                                     or "dest_root" in changes else ""))
            self.call(lambda api: api.status(), self._fill_bridge, quiet=True)

        def failed(error):
            self.toast(f"Not applied: {error}")

        self.call(lambda api: api.update_settings(changes), done, failed)

    # Bridge tools #

    def _show_log(self):
        def done(payload):
            view = Gtk.TextView(editable=False, monospace=True, wrap_mode=Gtk.WrapMode.WORD_CHAR)
            view.add_css_class("log-view")
            view.get_buffer().set_text("\n".join(payload.get("lines") or ["(empty)"]))
            scrolled = Gtk.ScrolledWindow(child=view, min_content_height=460, min_content_width=760)
            dialog = Adw.Dialog(title="SoulSync Bridge log", content_width=820, content_height=540)
            toolbar = Adw.ToolbarView()
            toolbar.add_top_bar(Adw.HeaderBar())
            toolbar.set_content(scrolled)
            dialog.set_child(toolbar)
            dialog.present(self.window)

        self.call(lambda api: api.logs(400), done)

    def _reload_bridge(self):
        def done(_payload):
            self.toast("Bridge is reloading…")
            self.window.connection.reconnect()

        self.call(lambda api: api.reload_bridge(), done)
