"""SoulSync GTK application."""

import os
import signal
import sys

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk  # noqa: E402

from . import APP_ID, __version__  # noqa: E402
from .config import ClientConfig  # noqa: E402


class SoulSyncApp(Adw.Application):

    def __init__(self):
        super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.DEFAULT_FLAGS)
        self.window = None
        self.config = None

    def do_startup(self):  # pylint: disable=arguments-differ
        Adw.Application.do_startup(self)
        Adw.StyleManager.get_default().set_color_scheme(Adw.ColorScheme.DEFAULT)
        provider = Gtk.CssProvider()
        provider.load_from_path(os.path.join(os.path.dirname(__file__), "style.css"))
        Gtk.StyleContext.add_provider_for_display(Gdk.Display.get_default(), provider,
                                                  Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        about = Gio.SimpleAction.new("about", None)
        about.connect("activate", self._on_about)
        self.add_action(about)
        quit_action = Gio.SimpleAction.new("quit", None)
        quit_action.connect("activate", lambda *_: self.quit())
        self.add_action(quit_action)
        self.set_accels_for_action("app.quit", ["<Control>q"])

    def do_activate(self):  # pylint: disable=arguments-differ
        if self.window is None:
            from .window import MainWindow  # pylint: disable=import-outside-toplevel
            self.config = ClientConfig.load()
            self.window = MainWindow(self, self.config)
        self.window.present()

    def _on_about(self, *_args):
        dialog = Adw.AboutDialog(
            application_name="SoulSync", version=__version__, application_icon="io.github.soulsync.SoulSync",
            comments="Search, download and sync music through your server's Nicotine+.",
            license_type=Gtk.License.GPL_3_0)
        dialog.present(self.window)


def main():
    app = SoulSyncApp()
    # Quit through the main loop on SIGTERM/SIGHUP/SIGINT (logout, shutdown, kill, Ctrl+C) so that
    # sys.exit() runs the atexit hooks that stop the SSH connection. The default handlers would end
    # the process at once and leave the SSH master and its control socket behind.
    for sig in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
        GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, sig, _quit_on_signal, app)
    return app.run(sys.argv)


def _quit_on_signal(app):
    app.quit()
    return GLib.SOURCE_REMOVE
