"""Filesystem safety layer.

Every write SoulSync performs goes through :class:`SafeRoot`, which guarantees
that the target resolves (after following symlinks) to a location *inside* the
SoulSync destination root.  Nothing outside that root is ever created, moved,
renamed or deleted, and existing files are never overwritten.
"""

import errno
import os
import re
import shutil
import unicodedata

MARKER_NAME = ".soulsync-root"
INCOMING_DIR = ".incoming"
QUARANTINE_DIR = ".quarantine"
MAX_COMPONENT_BYTES = 180

_FORBIDDEN = {
    "/": "-", "\\": "-", ":": " -", "*": "_", "?": "", '"': "'", "<": "(", ">": ")", "|": "-",
}
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_SPACES_RE = re.compile(r"\s+")


class UnsafePathError(Exception):
    """Raised when an operation would touch anything outside the SoulSync root."""


def sanitize_component(name, fallback="Unknown"):
    """Make *name* safe as a single path component (Linux + Samba/Windows clients)."""
    name = unicodedata.normalize("NFC", str(name or ""))
    name = _CONTROL_RE.sub("", name)

    for char, replacement in _FORBIDDEN.items():
        name = name.replace(char, replacement)

    name = _SPACES_RE.sub(" ", name).strip()
    # No hidden files, no "." / "..", no trailing dots or spaces (Windows/Samba)
    name = name.lstrip(".").rstrip(". ").strip()

    if not name:
        name = fallback

    # Respect filesystem byte limits without cutting a UTF-8 sequence in half
    encoded = name.encode("utf-8")
    if len(encoded) > MAX_COMPONENT_BYTES:
        name = encoded[:MAX_COMPONENT_BYTES].decode("utf-8", "ignore").rstrip(". ").strip() or fallback

    return name


def is_within(path, root):
    path = os.path.realpath(path)
    root = os.path.realpath(root)
    return path == root or path.startswith(root.rstrip(os.sep) + os.sep)


def free_bytes(path):
    """Free bytes available to unprivileged users on the filesystem holding *path*."""
    probe = os.path.abspath(path)

    while not os.path.exists(probe):
        parent = os.path.dirname(probe)
        if parent == probe:
            break
        probe = parent

    stats = os.statvfs(probe)
    return stats.f_bavail * stats.f_frsize


def validate_destination_root(dest_root, library_roots):
    """Return a list of problems with *dest_root* (empty list means OK).

    Rules:
    * absolute path, not "/" and not equal to (or a parent of) a library root;
    * if it already exists it must be a directory that SoulSync created
      (contains the marker file) or be completely empty;
    * its parent directory must exist.
    """
    problems = []

    if not dest_root or not os.path.isabs(dest_root):
        return ["Destination must be an absolute path."]

    real = os.path.realpath(dest_root)

    if real == "/":
        problems.append("Destination cannot be the filesystem root.")

    for root in library_roots or []:
        real_lib = os.path.realpath(root)
        if real == real_lib:
            problems.append("Destination cannot be the music library folder itself.")
        elif is_within(real_lib, real):
            problems.append("Destination cannot contain the music library.")

    if not os.path.isdir(os.path.dirname(real)):
        problems.append("Parent folder of the destination does not exist.")

    if os.path.exists(real):
        if not os.path.isdir(real):
            problems.append("Destination exists and is not a folder.")
        elif not os.path.exists(os.path.join(real, MARKER_NAME)) and os.listdir(real):
            problems.append("Destination already exists, is not empty and was not created by SoulSync; "
                            "refusing to write into an existing folder.")

    return problems


_SYSTEM_DIRS = ("/proc", "/sys", "/dev", "/etc", "/boot")


def validate_library_roots(roots, previous=()):
    """Problems with a list of library folders (empty list means OK).

    Library folders are only ever read.  New folders must exist; folders that
    were already configured may be temporarily unavailable (drive offline).
    """
    problems, seen = [], set()
    previous_real = {os.path.realpath(path) for path in previous or []}
    for root in roots:
        if not root or not os.path.isabs(root):
            problems.append(f"Library folders must be absolute paths: {root!r}")
            continue
        real = os.path.realpath(root)
        if real == "/" or any(is_within(real, system) for system in _SYSTEM_DIRS):
            problems.append(f"Not a music folder: {root}")
        elif real in seen:
            problems.append(f"Folder listed twice: {root}")
        elif real not in previous_real and not os.path.isdir(real):
            problems.append(f"Folder not found: {root}")
        seen.add(real)
    return problems


class SafeRoot:
    """All write operations, confined to one root directory."""

    def __init__(self, root):
        self.root = os.path.realpath(root)

    # Path checks #

    def check(self, path):
        real = os.path.realpath(path)
        if not is_within(real, self.root):
            raise UnsafePathError(f"Refusing to touch path outside SoulSync root: {path}")
        return real

    def path(self, *components):
        """Join sanitized components below the root and verify the result."""
        parts = [sanitize_component(component) for component in components]
        return self.check(os.path.join(self.root, *parts))

    # Creation #

    def ensure_root(self):
        """Create the root (with marker) if missing.

        Only the root folder itself is created; its parent must already exist.
        (A missing parent usually means a drive that is not mounted.)
        """
        if not os.path.isdir(self.root):
            os.mkdir(self.root)

        marker = os.path.join(self.root, MARKER_NAME)
        if not os.path.exists(marker):
            with open(marker, "w", encoding="utf-8") as file_handle:
                file_handle.write("This folder is managed by SoulSync. Downloads made through SoulSync go here.\n")

    def ensure_dir(self, path):
        path = self.check(path)
        os.makedirs(path, exist_ok=True)
        # Re-check after creation in case a component was a symlink
        return self.check(path)

    def internal_dir(self, name, *sub):
        """Paths for SoulSync's own hidden folders (.incoming, .quarantine)."""
        return self.check(os.path.join(self.root, name, *[sanitize_component(s) for s in sub]))

    # Moving without overwriting #

    @staticmethod
    def _split_ext(filename):
        stem, ext = os.path.splitext(filename)
        return stem, ext

    def unique_target(self, directory, filename):
        directory = self.check(directory)
        stem, ext = self._split_ext(filename)
        candidate = os.path.join(directory, filename)
        counter = 2

        while os.path.lexists(candidate):
            candidate = os.path.join(directory, f"{stem} ({counter}){ext}")
            counter += 1

        return self.check(candidate)

    def move_file(self, src, directory, filename):
        """Move *src* (inside root) to directory/filename (inside root), never overwriting.

        Returns the final path.
        """
        src = self.check(src)
        if not os.path.isfile(src):
            raise FileNotFoundError(src)

        directory = self.ensure_dir(directory)

        for _attempt in range(50):
            target = self.unique_target(directory, filename)
            try:
                # link() fails with EEXIST instead of overwriting: race-free no-clobber
                os.link(src, target)
            except FileExistsError:
                continue
            except OSError as error:
                if error.errno not in (errno.EXDEV, errno.EPERM, errno.ENOTSUP, errno.EMLINK):
                    raise
                # Fallback (different filesystem / no hardlinks): copy then remove
                if os.path.lexists(target):
                    continue
                shutil.copy2(src, target)
                os.unlink(src)
                return target

            os.unlink(src)
            return target

        raise OSError(f"Could not find a free filename for {filename}")

    def remove_empty_dirs(self, directory, stop_at=None):
        """Remove *directory* and empty parents (inside root only, never the root itself)."""
        stop = os.path.realpath(stop_at) if stop_at else self.root
        current = self.check(directory)

        while current != self.root and current != stop and is_within(current, self.root):
            try:
                os.rmdir(current)  # only succeeds when empty
            except OSError:
                break
            current = os.path.dirname(current)
