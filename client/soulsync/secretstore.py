"""Secret storage via the desktop keyring (libsecret / gnome-keyring).

Falls back to a 0600 file in the config folder only if no Secret Service is available.
"""

import os

from .config import CONFIG_DIR

try:
    import gi
    gi.require_version("Secret", "1")
    from gi.repository import Secret
except (ImportError, ValueError):  # pragma: no cover
    Secret = None

_SCHEMA = None


def _schema():
    global _SCHEMA  # pylint: disable=global-statement
    if _SCHEMA is None and Secret is not None:
        _SCHEMA = Secret.Schema.new("io.github.soulsync.Secret", Secret.SchemaFlags.NONE,
                                    {"name": Secret.SchemaAttributeType.STRING})
    return _SCHEMA


def _fallback_path(name):
    return os.path.join(CONFIG_DIR, f".{name}.secret")


def store(name, value, label=None):
    if Secret is not None:
        try:
            Secret.password_store_sync(_schema(), {"name": name}, Secret.COLLECTION_DEFAULT,
                                       label or f"SoulSync {name}", value, None)
            return
        except Exception:  # pylint: disable=broad-except
            pass
    os.makedirs(CONFIG_DIR, mode=0o700, exist_ok=True)
    fd = os.open(_fallback_path(name), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(value)


def lookup(name):
    if Secret is not None:
        try:
            value = Secret.password_lookup_sync(_schema(), {"name": name}, None)
            if value:
                return value
        except Exception:  # pylint: disable=broad-except
            pass
    try:
        with open(_fallback_path(name), encoding="utf-8") as handle:
            return handle.read().strip() or None
    except OSError:
        return None


def clear(name):
    if Secret is not None:
        try:
            Secret.password_clear_sync(_schema(), {"name": name}, None)
        except Exception:  # pylint: disable=broad-except
            pass
    try:
        os.unlink(_fallback_path(name))
    except OSError:
        pass
