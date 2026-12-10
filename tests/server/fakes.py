"""A fake Nicotine+ core built from the real pynicotine 3.3.10 classes."""

import os
import shutil
from collections import defaultdict

from pynicotine.slskmessages import FileSearchResponse, UserStatus
from pynicotine.transfers import Transfer, TransferStatus


class FakeEvents:

    def __init__(self):
        self._callbacks = defaultdict(list)
        self.scheduled = []

    def connect(self, name, func):
        self._callbacks[name].append(func)

    def disconnect(self, name, func):
        self._callbacks[name].remove(func)

    def emit(self, name, *args):
        for func in list(self._callbacks[name]):
            func(*args)

    def invoke_main_thread(self, callback, *args, **kwargs):
        callback(*args, **kwargs)  # tests run "main thread" work inline

    def schedule(self, delay, callback, callback_args=None, repeat=False):
        self.scheduled.append(callback)
        return len(self.scheduled)

    def cancel_scheduled(self, event_id):
        pass


class FakeSearch:

    def __init__(self):
        self.token = 1000
        self.allowed = set()
        self.searches = {}

    @staticmethod
    def sanitize_search_term(term):
        return term, term, [], []

    def add_allowed_token(self, token):
        self.allowed.add(token)

    def remove_allowed_token(self, token):
        self.allowed.discard(token)


class FakeDownloads:

    def __init__(self, incomplete):
        self.transfers = {}
        self.incomplete = incomplete

    def enqueue_download(self, username, virtual_path, folder_path=None, size=0, file_attributes=None):
        existing = self.transfers.get(username + virtual_path)
        if existing is not None and existing.status != TransferStatus.FINISHED:
            return
        transfer = Transfer(username, virtual_path, folder_path, size, file_attributes)
        transfer.status = TransferStatus.QUEUED
        self.transfers[username + virtual_path] = transfer

    def abort_downloads(self, downloads, status=TransferStatus.PAUSED):
        for transfer in downloads:
            if transfer.status != TransferStatus.FINISHED:
                transfer.status = status

    def retry_downloads(self, downloads):
        for transfer in downloads:
            transfer.status = TransferStatus.QUEUED

    def clear_downloads(self, downloads=None, statuses=None, clear_deleted=False):
        for transfer in list(downloads or []):
            self.transfers.pop(transfer.username + transfer.virtual_path, None)

    def get_incomplete_download_folder(self):
        return self.incomplete

    # Test helpers #

    def progress(self, username, virtual_path, done, speed=500_000):
        transfer = self.transfers[username + virtual_path]
        transfer.status = TransferStatus.TRANSFERRING
        transfer.current_byte_offset = done
        transfer.speed = speed
        transfer.time_left = 3

    def finish(self, username, virtual_path, source_file, plugin_hook=None):
        """Simulate Nicotine+ moving a completed file into the transfer's folder."""
        transfer = self.transfers[username + virtual_path]
        os.makedirs(transfer.folder_path, exist_ok=True)
        basename = virtual_path.split("\\")[-1]
        target = os.path.join(transfer.folder_path, basename)
        shutil.copy(source_file, target)
        transfer.status = TransferStatus.FINISHED
        transfer.current_byte_offset = transfer.size
        if plugin_hook:
            plugin_hook(username, virtual_path, target)
        return target

    def fail(self, username, virtual_path, status=TransferStatus.CONNECTION_TIMEOUT):
        self.transfers[username + virtual_path].status = status


class FakeUsers:
    login_status = UserStatus.ONLINE
    login_username = "tester"


class FakeNetworkFilter:

    def __init__(self):
        self.ignored = set()

    def is_user_ignored(self, user):
        return user in self.ignored

    def is_user_ip_ignored(self, user, ip_address):
        return False


class FakeCore:

    def __init__(self, incomplete):
        self.search = FakeSearch()
        self.downloads = FakeDownloads(incomplete)
        self.users = FakeUsers()
        self.network_filter = FakeNetworkFilter()
        self.sent = []

    def send_message_to_server(self, msg):
        self.sent.append(msg)


def search_response(token, username, files, free=True, speed=2_000_000, queue=0, locked_files=None):
    """files: list of (virtual_path, size, attrs_dict)."""
    shares = [(1, path, size, "", attrs) for path, size, attrs in files]
    private = [(1, path, size, "", attrs) for path, size, attrs in (locked_files or [])]
    msg = FileSearchResponse(search_username=username, token=token, shares=shares, freeulslots=free,
                             ulspeed=speed, inqueue=queue, private_shares=private)
    msg.username = username
    msg.addr = ("10.0.0.1", 2234)
    return msg
