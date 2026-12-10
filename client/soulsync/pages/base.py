"""Base class for pages."""


class Page:
    title = ""
    subtitle = ""

    def __init__(self, window):
        self.window = window
        self.widget = None

    def header_widgets(self):
        return []

    def on_show(self):
        pass

    def on_hide(self):
        pass

    def on_tick(self):
        """Called every second while visible and connected."""

    def on_connection_changed(self, connected):
        pass

    # Shortcuts #

    @property
    def api(self):
        return self.window.api

    def call(self, func, on_done=None, on_error=None, quiet=False):
        self.window.call(func, on_done, on_error, quiet)

    def toast(self, message):
        self.window.toast(message)
