"""SoulSync Bridge - Nicotine+ plugin entry point.

Nicotine+ loads this file as module ``soulsync_bridge`` and adds this folder to
sys.path, so the implementation lives in the ``ssbridge`` package next to it.

Every callback here is wrapped in try/except: an exception escaping a plugin
callback must never be able to disturb Nicotine+ itself.
"""

import sys
import traceback

from pynicotine.pluginsystem import BasePlugin  # pylint: disable=import-error


def _purge_modules():
    # Make plugin reloads pick up newly deployed code
    for name in list(sys.modules):
        if name == "ssbridge" or name.startswith("ssbridge."):
            del sys.modules[name]


class Plugin(BasePlugin):

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.service = None

    def _log_error(self, context):
        try:
            self.log("SoulSync Bridge: %s failed: %s", (context, traceback.format_exc().strip().splitlines()[-1]))
        except Exception:  # pylint: disable=broad-except
            pass

    def loaded_notification(self):
        try:
            _purge_modules()
            from pynicotine.events import events  # pylint: disable=import-error
            from ssbridge.service import Service  # pylint: disable=import-error

            self.service = Service(self.core, events, plugin_name=self.internal_name or "soulsync_bridge",
                                   nicotine_log=lambda text: self.log(text))
            self.service.start()
        except Exception:  # pylint: disable=broad-except
            self._log_error("startup")
            self._stop_service()

    def _stop_service(self):
        service, self.service = self.service, None
        if service is not None:
            try:
                service.stop()
            except Exception:  # pylint: disable=broad-except
                self._log_error("shutdown")

    def disable(self):
        self._stop_service()

    def shutdown_notification(self):
        self._stop_service()

    def download_finished_notification(self, user, virtual_path, real_path):
        if self.service is None:
            return
        try:
            self.service.on_download_finished(user, virtual_path, real_path)
        except Exception:  # pylint: disable=broad-except
            self._log_error("download finished handler")
