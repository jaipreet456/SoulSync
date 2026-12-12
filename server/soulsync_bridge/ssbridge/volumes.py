"""Which drive (filesystem) holds a folder, and is it the drive we expect?

A configured folder is only trusted when it sits on the filesystem whose
identity was recorded when the folder was first configured.  The identity is
the filesystem UUID (from ``/dev/disk/by-uuid``), resolved without root
privileges from ``/proc/self/mountinfo``.

Why this matters: when a drive mounted at e.g. ``/mnt/data`` is disconnected,
``/mnt/data`` is still there — as an empty folder on the system disk.  Without
this check, "HDD" downloads would silently be written to the SSD and an
unavailable drive would look like a drive whose music had been deleted.
"""

import os
import re
import stat

_ESCAPE_RE = re.compile(r"\\([0-7]{3})")


def _unescape(value):
    return _ESCAPE_RE.sub(lambda match: chr(int(match.group(1), 8)), value)


def parse_mountinfo(text):
    """Parse /proc/self/mountinfo into a list of dicts."""
    mounts = []
    for line in text.splitlines():
        fields = line.split()
        if "-" not in fields or len(fields) < 7:
            continue
        sep = fields.index("-")
        try:
            major, minor = (int(part) for part in fields[2].split(":"))
        except ValueError:
            continue
        mounts.append({
            "major": major, "minor": minor,
            "root": _unescape(fields[3]),
            "mount_point": _unescape(fields[4]),
            "fstype": fields[sep + 1] if len(fields) > sep + 1 else "",
            "source": _unescape(fields[sep + 2]) if len(fields) > sep + 2 else "",
        })
    return mounts


def nearest_existing(path):
    """*path* or its closest existing ancestor."""
    probe = os.path.abspath(path)
    while not os.path.exists(probe):
        parent = os.path.dirname(probe)
        if parent == probe:
            break
        probe = parent
    return probe


def _within(path, mount_point):
    return path == mount_point or mount_point == "/" or path.startswith(mount_point.rstrip("/") + "/")


class VolumeProbe:
    """Identifies the filesystem holding a path (read-only, no root needed)."""

    def __init__(self, mountinfo="/proc/self/mountinfo", by_uuid="/dev/disk/by-uuid", sys_dev="/sys/dev/block"):
        self.mountinfo = mountinfo
        self.by_uuid = by_uuid
        self.sys_dev = sys_dev

    def _mounts(self):
        try:
            with open(self.mountinfo, encoding="utf-8", errors="replace") as handle:
                return parse_mountinfo(handle.read())
        except OSError:
            return []

    def _uuid(self, major, minor):
        try:
            names = os.listdir(self.by_uuid)
        except OSError:
            return None
        wanted = os.makedev(major, minor)
        for name in sorted(names):
            try:
                info = os.stat(os.path.join(self.by_uuid, name))
            except OSError:
                continue
            if stat.S_ISBLK(info.st_mode) and info.st_rdev == wanted:
                return name
        return None

    def _kind(self, major, minor):
        """'ssd' / 'hdd' from the kernel's rotational flag, or None."""
        device = os.path.realpath(os.path.join(self.sys_dev, f"{major}:{minor}"))
        for candidate in (device, os.path.dirname(device)):
            try:
                with open(os.path.join(candidate, "queue", "rotational"), encoding="ascii") as handle:
                    return "hdd" if handle.read().strip() == "1" else "ssd"
            except OSError:
                continue
        return None

    def identify(self, path):
        """Identity of the filesystem holding the existing *path*, or None if it does not exist."""
        try:
            info = os.stat(path)
        except OSError:
            return None
        real = os.path.realpath(path)
        major, minor = os.major(info.st_dev), os.minor(info.st_dev)
        matches = [mount for mount in self._mounts()
                   if (mount["major"], mount["minor"]) == (major, minor) and _within(real, mount["mount_point"])]
        mount = max(matches, key=lambda item: len(item["mount_point"]), default=None)
        uuid = self._uuid(major, minor)
        if uuid:
            volume_id = f"uuid:{uuid}"
        elif mount is not None:
            volume_id = f"{mount['fstype']}:{mount['source']}:{mount['mount_point']}"
        else:
            volume_id = f"dev:{major}:{minor}"
        return {
            "id": volume_id,
            "uuid": uuid,
            "mount_point": mount["mount_point"] if mount else None,
            "fstype": mount["fstype"] if mount else None,
            "device": mount["source"] if mount else None,
            "kind": self._kind(major, minor),
            "dev": info.st_dev,
        }

    def check(self, path, expected_id, allow_missing=False):
        """(online, identity, message) for a folder expected on volume *expected_id*.

        The folder must be on the expected filesystem.  With *allow_missing*
        (a download destination that SoulSync has not created yet) its closest
        existing parent must be.
        """
        target = path if os.path.isdir(path) else None
        identity = self.identify(target) if target else None
        if identity is None:
            parent = nearest_existing(path)
            parent_identity = self.identify(parent)
            if allow_missing and expected_id and parent_identity and parent_identity["id"] == expected_id \
                    and parent != "/":
                return True, parent_identity, None
            return False, parent_identity, "Folder not found (drive not mounted?)"
        if expected_id and identity["id"] != expected_id:
            return False, identity, "Folder is on a different drive than expected (drive not mounted?)"
        return True, identity, None
