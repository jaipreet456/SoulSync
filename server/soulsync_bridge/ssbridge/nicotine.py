"""Thin adapter over Nicotine+ 3.3 internals.

This is the only module that touches pynicotine objects.  All methods must be
called on Nicotine+'s main thread (see util.MainThreadCaller).

Searches started here are deliberately *not* registered in
``core.search.searches``: the Nicotine+ GUI would otherwise open a hidden tab
for every automated search.  Instead the token is allowed for parsing and our
result callback is placed *before* Nicotine+'s own handler.
"""

import os

from .util import guard, log


class NicotineAdapter:

    def __init__(self, core, events):
        self.core = core
        self.events = events
        self._result_callback = None
        self._wrapped_callback = None
        self._prepended = False

        from pynicotine.slskmessages import FileSearch, increment_token, UserStatus  # pylint: disable=import-error
        from pynicotine.transfers import TransferStatus  # pylint: disable=import-error
        self._FileSearch = FileSearch
        self._increment_token = increment_token
        self.UserStatus = UserStatus
        self.TransferStatus = TransferStatus

    # Lifecycle #

    def connect(self, on_search_result):
        """Register *on_search_result(msg)* for incoming search results."""
        self._result_callback = on_search_result
        self._wrapped_callback = guard(self._on_file_search_response, "search result handler")
        callbacks = getattr(self.events, "_callbacks", None)

        if isinstance(callbacks, dict):
            # Run before Nicotine+'s own handler, which discards unknown tokens
            callbacks["file-search-response"].insert(0, self._wrapped_callback)
            self._prepended = True
        else:  # pragma: no cover - future Nicotine+ versions
            self.events.connect("file-search-response", self._wrapped_callback)

    def disconnect(self):
        if self._wrapped_callback is None:
            return
        try:
            self.events.disconnect("file-search-response", self._wrapped_callback)
        except (ValueError, KeyError):
            pass
        self._wrapped_callback = None

    def _on_file_search_response(self, msg):
        if self._result_callback is not None and msg.token is not None:
            self._result_callback(msg)

    # Status #

    def status(self):
        users = self.core.users
        logged_in = users.login_status != self.UserStatus.OFFLINE
        return {
            "logged_in": logged_in,
            "username": users.login_username if logged_in else None,
            "away": users.login_status == self.UserStatus.AWAY,
        }

    def is_user_ignored(self, username, address=None):
        network_filter = self.core.network_filter
        if network_filter.is_user_ignored(username):
            return True
        if address:
            try:
                return network_filter.is_user_ip_ignored(username, address[0])
            except Exception:  # pylint: disable=broad-except
                return False
        return False

    # Searching #

    def start_search(self, term):
        """Send a global search. Returns (token, included_words, excluded_words)."""
        search = self.core.search
        _sanitized, transmitted, included, excluded = search.sanitize_search_term(term)
        if not transmitted:
            raise ValueError("Empty search term")

        token = self._increment_token(search.token)
        search.token = token
        search.add_allowed_token(token)
        self.core.send_message_to_server(self._FileSearch(token, transmitted))
        log("Search %s started: %s", token, transmitted)
        return token, list(included), list(excluded)

    def stop_search(self, token):
        self.core.search.remove_allowed_token(token)

    # Downloads #

    def download_folder(self):
        """Nicotine+'s configured download folder (read-only), or None."""
        try:
            folder = self.core.config.sections["transfers"]["downloaddir"]
        except Exception:  # pylint: disable=broad-except
            return None
        if not folder:
            return None
        return os.path.normpath(os.path.expandvars(os.path.expanduser(folder)))

    def library_folders(self):
        """Download folder plus shared folders from Nicotine+'s configuration (read-only)."""
        folders = []
        download = self.download_folder()
        if download:
            folders.append(download)
        try:
            transfers = self.core.config.sections["transfers"]
            shares = list(transfers.get("shared") or []) + list(transfers.get("buddyshared") or [])
        except Exception:  # pylint: disable=broad-except
            shares = []
        for share in shares:
            path = share[1] if isinstance(share, (list, tuple)) and len(share) > 1 else share
            if isinstance(path, str) and path:
                path = os.path.normpath(os.path.expandvars(os.path.expanduser(path)))
                if path not in folders:
                    folders.append(path)
        return folders

    def incomplete_folder(self):
        try:
            return self.core.downloads.get_incomplete_download_folder()
        except Exception:  # pylint: disable=broad-except
            return None

    def _transfers(self):
        return self.core.downloads.transfers

    def get_transfer(self, user, vpath):
        return self._transfers().get(user + vpath)

    def enqueue(self, user, vpath, folder_path, size, attrs):
        int_attrs = {}
        for key, value in (attrs or {}).items():
            try:
                int_attrs[int(key)] = int(value)
            except (TypeError, ValueError):
                continue
        self.core.downloads.enqueue_download(user, vpath, folder_path=folder_path, size=size,
                                             file_attributes=int_attrs)
        return self.get_transfer(user, vpath)

    def abort(self, transfer, cancel=True):
        status = self.TransferStatus.CANCELLED if cancel else self.TransferStatus.PAUSED
        self.core.downloads.abort_downloads([transfer], status=status)

    def retry(self, transfer):
        self.core.downloads.retry_downloads([transfer])

    def clear(self, transfer):
        self.core.downloads.clear_downloads(downloads=[transfer])

    def snapshot(self, transfer):
        if transfer is None:
            return None
        size = transfer.size or 0
        done = transfer.current_byte_offset or 0
        return {
            "user": transfer.username,
            "vpath": transfer.virtual_path,
            "folder": transfer.folder_path,
            "status": transfer.status,
            "size": size,
            "bytes_done": done,
            "speed": transfer.speed or 0,
            "eta": transfer.time_left or 0,
            "queue_pos": transfer.queue_position or 0,
        }

    def all_downloads(self, limit=3000):
        result = []
        for transfer in list(self._transfers().values())[-limit:]:
            result.append(self.snapshot(transfer))
        return result

    # Status names #

    def is_finished(self, status):
        return status == self.TransferStatus.FINISHED

    def is_hard_failed(self, status):
        """Terminal failures that Nicotine+ will not retry by itself."""
        names = self.TransferStatus
        return status in {names.CANCELLED, names.FILTERED, names.DOWNLOAD_FOLDER_ERROR, names.LOCAL_FILE_ERROR}

    def is_soft_failed(self, status):
        """Failures Nicotine+ retries automatically (peer offline / connection problems)."""
        names = self.TransferStatus
        return status in {names.USER_LOGGED_OFF, names.CONNECTION_CLOSED, names.CONNECTION_TIMEOUT}

    def is_paused(self, status):
        return status == self.TransferStatus.PAUSED

    def is_transferring(self, status):
        return status == self.TransferStatus.TRANSFERRING

    def is_waiting(self, status):
        names = self.TransferStatus
        return status in {names.QUEUED, names.GETTING_STATUS, None}
