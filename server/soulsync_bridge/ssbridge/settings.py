"""SoulSync Bridge settings, stored in SoulSync's own data folder.

Nicotine+'s configuration file is never read for writing nor modified.
"""

import copy
import json
import os
import threading

from .paths import validate_destination_root, validate_library_roots

DEFAULTS = {
    # Storage
    # Empty = derived on first start from Nicotine+'s own (read-only) configuration:
    # library_roots = its download folder + shared folders, dest_root = <download folder>/SoulSync-Test
    "dest_root": "",
    "library_roots": [],
    # Identity of the drive the destination is on (recorded when the destination is set;
    # downloads wait while that drive is unavailable)
    "dest_volume": "",
    # Display names for drives, by drive identity ("" = automatic: SSD / HDD)
    "volume_labels": {},
    "rescan_interval_h": 6.0,
    "min_free_gb": 5.0,
    "folder_template": "{artist}/{album}",
    "file_template": "{title}",
    # Quality
    "prefer_dsd": True,
    "allow_lossy": True,
    "min_mp3_kbps": 320,
    "min_aac_kbps": 256,
    "verify_downloads": True,
    "reject_suspect_lossless": True,
    # Playlist automation
    "max_candidates": 5,
    "queue_timeout_min": 10.0,
    "stall_timeout_min": 3.0,
    "search_wait_s": 15.0,
    "search_interval_s": 6.0,
    "max_parallel_downloads": 3,
    "duration_tolerance_s": 4.0,
    # API
    "api_port": 47800,
}

_TYPES = {
    "dest_root": str, "library_roots": list, "dest_volume": str, "volume_labels": dict,
    "rescan_interval_h": float, "min_free_gb": float, "folder_template": str,
    "file_template": str, "prefer_dsd": bool, "allow_lossy": bool, "min_mp3_kbps": int,
    "min_aac_kbps": int, "verify_downloads": bool, "reject_suspect_lossless": bool,
    "max_candidates": int, "queue_timeout_min": float, "stall_timeout_min": float,
    "search_wait_s": float, "search_interval_s": float, "max_parallel_downloads": int,
    "duration_tolerance_s": float, "api_port": int,
}

_LIMITS = {
    "min_free_gb": (5.0, 1000.0),          # 5 GB is the agreed hard minimum
    "rescan_interval_h": (0.0, 168.0),     # 0 = only on start, on demand and when a drive returns
    "min_mp3_kbps": (128, 320),
    "min_aac_kbps": (128, 512),
    "max_candidates": (1, 20),
    "queue_timeout_min": (1.0, 240.0),
    "stall_timeout_min": (1.0, 120.0),
    "search_wait_s": (5.0, 120.0),
    "search_interval_s": (3.0, 120.0),
    "max_parallel_downloads": (1, 10),
    "duration_tolerance_s": (1.0, 30.0),
    "api_port": (1024, 65535),
}

# Settings that can only be changed by editing settings.json on the server
READ_ONLY_VIA_API = {"api_port", "dest_volume"}

_TEMPLATE_FIELDS = {"artist", "album", "title", "track", "year", "ext_upper"}


class SettingsError(ValueError):
    pass


def _check_template(template, allow_slash):
    import string  # pylint: disable=import-outside-toplevel

    try:
        fields = [field for _lit, field, _spec, _conv in string.Formatter().parse(template) if field]
    except ValueError as error:
        raise SettingsError(f"Invalid template: {error}") from error

    unknown = set(fields) - _TEMPLATE_FIELDS
    if unknown:
        raise SettingsError(f"Unknown template field(s): {', '.join(sorted(unknown))}")
    if not allow_slash and "/" in template:
        raise SettingsError("File name template cannot contain '/'.")
    if ".." in template:
        raise SettingsError("Templates cannot contain '..'.")


class Settings:

    def __init__(self, data_dir):
        self.path = os.path.join(data_dir, "settings.json")
        self._lock = threading.Lock()
        self._values = copy.deepcopy(DEFAULTS)
        self.load()

    def load(self):
        if not os.path.exists(self.path):
            self.save()
            return

        try:
            with open(self.path, encoding="utf-8") as file_handle:
                stored = json.load(file_handle)
        except (OSError, ValueError):
            stored = {}

        with self._lock:
            for key, value in stored.items():
                if key in DEFAULTS:
                    try:
                        self._values[key] = self._coerce(key, value)
                    except SettingsError:
                        pass

    def save(self):
        with self._lock:
            data = json.dumps(self._values, indent=2, sort_keys=True)

        tmp_path = self.path + ".tmp"
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        with open(tmp_path, "w", encoding="utf-8") as file_handle:
            file_handle.write(data)
        os.replace(tmp_path, self.path)

    def get(self, key):
        with self._lock:
            return copy.deepcopy(self._values[key])

    def __getitem__(self, key):
        return self.get(key)

    def as_dict(self):
        with self._lock:
            return copy.deepcopy(self._values)

    @staticmethod
    def _coerce(key, value):
        expected = _TYPES[key]

        try:
            if expected is bool:
                if not isinstance(value, bool):
                    raise SettingsError(f"{key} must be true/false")
            elif expected is dict:
                if not isinstance(value, dict) or not all(isinstance(k, str) and isinstance(v, str) and len(v) <= 40
                                                          for k, v in value.items()):
                    raise SettingsError(f"{key} must map names to short labels")
                value = {k: v.strip() for k, v in value.items() if v.strip()}
            elif expected is list:
                if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
                    raise SettingsError(f"{key} must be a list of paths")
            elif expected is str:
                if not isinstance(value, str):
                    raise SettingsError(f"{key} must be text")
                value = value.strip()
            else:
                if isinstance(value, bool):
                    raise SettingsError(f"{key} must be a number")
                value = expected(value)
        except (TypeError, ValueError) as error:
            raise SettingsError(f"Invalid value for {key}: {value!r}") from error

        if key in _LIMITS:
            low, high = _LIMITS[key]
            if not low <= value <= high:
                raise SettingsError(f"{key} must be between {low} and {high}")

        if key == "folder_template":
            _check_template(value, allow_slash=True)
        elif key == "file_template":
            _check_template(value, allow_slash=False)

        return value

    def update(self, changes, from_api=True):
        """Validate and apply *changes*. Raises SettingsError; returns new dict."""
        if not isinstance(changes, dict):
            raise SettingsError("Settings must be an object")

        with self._lock:
            new_values = copy.deepcopy(self._values)

        for key, value in changes.items():
            if key not in DEFAULTS:
                raise SettingsError(f"Unknown setting: {key}")
            if from_api and key in READ_ONLY_VIA_API:
                if value != new_values[key]:
                    raise SettingsError(f"{key} can only be changed on the server")
                continue
            new_values[key] = self._coerce(key, value)

        if new_values["library_roots"] != self.get("library_roots"):
            problems = validate_library_roots(new_values["library_roots"], self.get("library_roots"))
            if problems:
                raise SettingsError(" ".join(problems))
        roots_changed = new_values["library_roots"] != self.get("library_roots")
        if new_values["dest_root"] != self.get("dest_root") or (roots_changed and new_values["dest_root"]):
            problems = validate_destination_root(new_values["dest_root"], new_values["library_roots"])
            if problems:
                raise SettingsError(" ".join(problems))

        with self._lock:
            self._values = new_values

        self.save()
        return self.as_dict()
