"""Simulated drives for tests: no real disks, mounts or root rights needed."""

import os
import shutil

from ssbridge.volumes import VolumeProbe

SYSTEM = "uuid:system-ssd"


class FakeProbe(VolumeProbe):
    """Maps folders to drive identities.

    ``mounts`` maps a mount-point folder to (volume id, kind).  Everything
    else is on the system SSD.  ``unmount()`` reproduces what really happens
    when a drive goes away: its files disappear and the mount point is left
    behind as an empty folder on the system disk.
    """

    def __init__(self, mounts=None, system_kind="ssd"):
        super().__init__()
        self.mounts = {os.path.realpath(path): value for path, value in (mounts or {}).items()}
        self.system_kind = system_kind
        self._parked = {}

    def identify(self, path):
        if not os.path.exists(path):
            return None
        real = os.path.realpath(path)
        for mount, (volume_id, kind) in sorted(self.mounts.items(), key=lambda item: -len(item[0])):
            if real == mount or real.startswith(mount + os.sep):
                return {"id": volume_id, "uuid": volume_id.split(":", 1)[-1], "mount_point": mount,
                        "fstype": "ext4", "device": f"/dev/{kind}1", "kind": kind, "dev": hash(volume_id)}
        return {"id": SYSTEM, "uuid": "system-ssd", "mount_point": "/", "fstype": "ext4", "device": "/dev/sda1",
                "kind": self.system_kind, "dev": 1}

    def unmount(self, mount):
        mount = os.path.realpath(mount)
        parked = mount + ".unplugged"
        shutil.move(mount, parked)
        os.mkdir(mount)                       # the empty mount point on the system disk
        self._parked[mount] = (parked, self.mounts.pop(mount))

    def mount(self, mount):
        mount = os.path.realpath(mount)
        parked, value = self._parked.pop(mount)
        os.rmdir(mount)
        shutil.move(parked, mount)
        self.mounts[mount] = value


def add_track(db, root_path, relpath, **fields):
    """Insert an index record directly (matching tests without audio files)."""
    import time
    root = db.query_one("SELECT * FROM library_roots WHERE path = ?", (root_path,))
    now = time.time()
    record = {"root_id": root["id"], "path": os.path.join(root_path, relpath), "relpath": relpath,
              "size": fields.pop("size", 1000), "mtime_ns": 1, "ext": relpath.rsplit(".", 1)[-1],
              "first_seen": now, "last_seen": now, "status": "present"}
    record.update(fields)
    return db.insert("library_tracks", record)
