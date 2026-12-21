"""Main window: sidebar navigation + pages."""

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, GLib, Gtk  # noqa: E402

from . import connection as conn  # noqa: E402
from . import jobcontrol  # noqa: E402
from .api import API_VERSION, ApiError  # noqa: E402
from .widgets import run_async  # noqa: E402

PAGES = [
    ("dashboard", "Dashboard", "user-home-symbolic"),
    ("search", "Search", "system-search-symbolic"),
    ("playlist", "Playlist Sync", "media-playlist-shuffle-symbolic"),
    ("downloads", "Downloads", "folder-download-symbolic"),
    ("library", "Library", "folder-music-symbolic"),
    ("settings", "Settings", "emblem-system-symbolic"),
]


class MainWindow(Adw.ApplicationWindow):

    def __init__(self, app, config):
        super().__init__(application=app, title="SoulSync")
        self.config = config
        self.set_default_size(config.window_width, config.window_height)
        self.set_size_request(760, 520)
        self.connection = conn.Connection(config, on_change=self._on_connection_change_thread)
        self._cancelling = set()      # job ids with a cancel waiting for the server's confirmation
        self.pages = {}
        self.current = None

        # Content side
        self.toasts = Adw.ToastOverlay()
        self.stack = Gtk.Stack(transition_type=Gtk.StackTransitionType.CROSSFADE, transition_duration=150,
                               hhomogeneous=False, vhomogeneous=False, vexpand=True)
        self.banner = Adw.Banner(title="Not connected", button_label="Retry")
        self.banner.connect("button-clicked", lambda *_: self.connection.reconnect())

        content_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        content_box.append(self.banner)
        content_box.append(self.stack)
        self.toasts.set_child(content_box)

        self.content_header = Adw.HeaderBar()
        self.content_title = Adw.WindowTitle(title="SoulSync")
        self.content_header.set_title_widget(self.content_title)
        self.header_end = Gtk.Box(spacing=6)
        self.content_header.pack_end(self.header_end)

        content_view = Adw.ToolbarView()
        content_view.add_top_bar(self.content_header)
        content_view.set_content(self.toasts)
        self.content_page = Adw.NavigationPage(title="SoulSync", child=content_view)

        # Sidebar
        self.sidebar_list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.SINGLE)
        self.sidebar_list.add_css_class("navigation-sidebar")
        self._sidebar_rows = {}
        for name, label, icon in PAGES:
            row = Gtk.ListBoxRow()
            box = Gtk.Box(spacing=12)
            box.append(Gtk.Image.new_from_icon_name(icon))
            box.append(Gtk.Label(label=label, xalign=0))
            row.set_child(box)
            row.page_name = name
            self.sidebar_list.append(row)
            self._sidebar_rows[name] = row
        self.sidebar_list.connect("row-selected", self._on_row_selected)

        brand = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        title = Gtk.Label(label="SoulSync", xalign=0)
        title.add_css_class("sidebar-brand")
        subtitle = Gtk.Label(label="Remote Nicotine+ library", xalign=0)
        subtitle.add_css_class("sidebar-subtitle")
        brand.append(title)
        brand.append(subtitle)
        sidebar_header = Adw.HeaderBar(show_title=False)
        sidebar_header.pack_start(brand)

        self.conn_dot = Gtk.Box(valign=Gtk.Align.CENTER)
        self.conn_dot.add_css_class("conn-dot")
        self.conn_label = Gtk.Label(label="Not connected", xalign=0, wrap=True, hexpand=True)
        self.conn_label.add_css_class("dim-label")
        footer = Gtk.Box(spacing=8)
        footer.add_css_class("conn-footer")
        footer.append(self.conn_dot)
        footer.append(self.conn_label)

        sidebar_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        scrolled = Gtk.ScrolledWindow(vexpand=True, hscrollbar_policy=Gtk.PolicyType.NEVER)
        scrolled.set_child(self.sidebar_list)
        sidebar_box.append(scrolled)
        sidebar_box.append(footer)
        sidebar_view = Adw.ToolbarView()
        sidebar_view.add_top_bar(sidebar_header)
        sidebar_view.set_content(sidebar_box)
        sidebar_page = Adw.NavigationPage(title="SoulSync", child=sidebar_view)

        self.split = Adw.NavigationSplitView(sidebar=sidebar_page, content=self.content_page)
        self.split.set_min_sidebar_width(210)
        self.split.set_max_sidebar_width(250)
        breakpoint_ = Adw.Breakpoint.new(Adw.BreakpointCondition.parse("max-width: 720sp"))
        breakpoint_.add_setter(self.split, "collapsed", True)
        self.add_breakpoint(breakpoint_)
        self.set_content(self.split)

        self._build_pages()
        self._install_shortcuts()
        self.connect("close-request", self._on_close)

        self.navigate(config.last_page if config.last_page in self._sidebar_rows else "dashboard")
        self.connection.start()
        GLib.timeout_add_seconds(1, self._tick)

    # Pages #

    def _build_pages(self):
        from .pages.dashboard import DashboardPage  # pylint: disable=import-outside-toplevel
        from .pages.downloads import DownloadsPage  # pylint: disable=import-outside-toplevel
        from .pages.library import LibraryPage  # pylint: disable=import-outside-toplevel
        from .pages.playlist import PlaylistPage  # pylint: disable=import-outside-toplevel
        from .pages.search import SearchPage  # pylint: disable=import-outside-toplevel
        from .pages.settings import SettingsPage  # pylint: disable=import-outside-toplevel

        for name, cls in (("dashboard", DashboardPage), ("search", SearchPage), ("playlist", PlaylistPage),
                          ("downloads", DownloadsPage), ("library", LibraryPage), ("settings", SettingsPage)):
            page = cls(self)
            self.pages[name] = page
            self.stack.add_named(page.widget, name)

    def navigate(self, name):
        row = self._sidebar_rows.get(name)
        if row is not None and self.sidebar_list.get_selected_row() is not row:
            self.sidebar_list.select_row(row)
        else:
            self._show_page(name)
        return self.pages.get(name)

    def _on_row_selected(self, _listbox, row):
        if row is not None:
            self._show_page(row.page_name)
            self.split.set_show_content(True)

    def _show_page(self, name):
        if self.current == name:
            return
        previous = self.pages.get(self.current)
        if previous is not None:
            previous.on_hide()
        self.current = name
        page = self.pages[name]
        self.stack.set_visible_child_name(name)
        self.content_title.set_title(page.title)
        self.content_title.set_subtitle(page.subtitle or "")
        self.content_page.set_title(page.title)
        child = self.header_end.get_first_child()
        while child is not None:
            next_child = child.get_next_sibling()
            self.header_end.remove(child)
            child = next_child
        for widget in page.header_widgets():
            self.header_end.append(widget)
        page.on_show()
        self.config.last_page = name

    def _tick(self):
        page = self.pages.get(self.current)
        if page is not None and self.connection.connected:
            try:
                page.on_tick()
            except Exception as error:  # pylint: disable=broad-except
                print("tick error:", error)
        return True

    # Connection #

    def _on_connection_change_thread(self, state, message):
        GLib.idle_add(self._on_connection_change, state, message)

    def _on_connection_change(self, state, message):
        for css in ("connected", "connecting", "error"):
            self.conn_dot.remove_css_class(css)
        if state in ("connected", "connecting", "error"):
            self.conn_dot.add_css_class(state)
        self.conn_label.set_text(message)
        self.conn_label.set_tooltip_text(message)
        connected = state == conn.CONNECTED
        self.banner.set_revealed(not connected and state != conn.CONNECTING or state == conn.ERROR)
        self.banner.set_title(message if not connected else "")
        if connected:
            self.call(lambda api: api.ping(), self._check_bridge_version, quiet=True)
        for page in self.pages.values():
            try:
                page.on_connection_changed(connected)
            except Exception as error:  # pylint: disable=broad-except
                print("connection change error:", error)
        return False

    def _check_bridge_version(self, info):
        bridge = (info or {}).get("api")
        if isinstance(bridge, int) and bridge != API_VERSION:
            which = "older" if bridge < API_VERSION else "newer"
            self.banner.set_title(f"The SoulSync Bridge on the server is {which} than this app (API {bridge}, "
                                  f"app needs {API_VERSION}). Update both so they match; some pages won't work "
                                  "until then.")
            self.banner.set_revealed(True)
        return False

    @property
    def api(self):
        return self.connection.api

    def current_api(self):
        """The API client of the current connection, or None while (re)connecting.  Safe in any thread."""
        connection = self.connection
        return connection.api if connection.connected else None

    def call(self, func, on_done=None, on_error=None, quiet=False):
        """Run func(api) in a thread. Errors become toasts unless handled."""
        api = self.api
        if api is None:
            if not quiet:
                self.toast("Not connected to the server")
            if on_error:
                on_error(ApiError(0, "Not connected"))
            return

        def error_handler(error):
            if on_error is not None:
                on_error(error)
            elif not quiet:
                self.toast(self.describe_error(error))
            if isinstance(error, ApiError):
                if error.status == 401:
                    self.connection.reconnect()          # token changed on the server: pair again
                elif error.kind in ("timeout", "connection"):
                    # Only a failed health check rebuilds the tunnel; one slow or broken request never does
                    self.connection.check_health()

        run_async(lambda: func(api), on_done, error_handler)

    def cancel_job(self, job_id, on_done=None):
        """Cancel a playlist job and report it only once the server confirms nothing of it is still running.

        Keeps asking (cancel is idempotent on the server) through timeouts, lost
        replies and reconnects.  *on_done(answer)* gets the server's answer, or
        None if the cancel could not be confirmed.
        """
        if job_id in self._cancelling:
            self.toast("Already cancelling this playlist…")
            return
        self._cancelling.add(job_id)
        status = Adw.Toast(title="Cancelling…", timeout=0)
        self.toasts.add_toast(status)

        def progress(text):
            GLib.idle_add(lambda: status.set_title(GLib.markup_escape_text(text)) and False)

        def finish(answer, error=None):
            self._cancelling.discard(job_id)
            status.dismiss()
            if error is None:
                self.toast(jobcontrol.confirmed_text(answer), timeout=6)
            else:
                dialog = Adw.AlertDialog(heading="Cancel not confirmed", body=self.describe_error(error))
                dialog.add_response("ok", "OK")
                dialog.present(self)
            if on_done is not None:
                on_done(answer)

        run_async(lambda: jobcontrol.confirm_cancel(self.current_api, job_id, on_progress=progress),
                  finish, lambda error: finish(None, error))

    @staticmethod
    def describe_error(error):
        """Error text that says whether one request failed or the connection to the server is in trouble."""
        if isinstance(error, ApiError) and error.kind == "timeout":
            return f"Request timed out: {error}"
        if isinstance(error, ApiError) and error.kind == "connection":
            return f"Connection problem: {error} Checking the connection…"
        return str(error)

    def toast(self, message, timeout=4):
        toast = Adw.Toast(title=GLib.markup_escape_text(str(message)), timeout=timeout)
        self.toasts.add_toast(toast)

    # Misc #

    def _install_shortcuts(self):
        controller = Gtk.ShortcutController(scope=Gtk.ShortcutScope.GLOBAL)
        for index, (name, _label, _icon) in enumerate(PAGES, start=1):
            controller.add_shortcut(Gtk.Shortcut(
                trigger=Gtk.ShortcutTrigger.parse_string(f"<Alt>{index}"),
                action=Gtk.CallbackAction.new(lambda *_args, n=name: self.navigate(n) is None or True)))
        controller.add_shortcut(Gtk.Shortcut(
            trigger=Gtk.ShortcutTrigger.parse_string("<Control>f"),
            action=Gtk.CallbackAction.new(lambda *_args: self._focus_search() or True)))
        self.add_controller(controller)

    def _focus_search(self):
        page = self.navigate("search")
        page.focus_entry()

    def _on_close(self, *_args):
        width, height = self.get_default_size()
        self.config.window_width, self.config.window_height = width, height
        try:
            self.config.save()
        except OSError:
            pass
        self.connection.stop()
        return False
