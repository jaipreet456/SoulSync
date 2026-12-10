"""Client configuration (~/.config/soulsync/config.json). Secrets live in the keyring."""

import json
import os
from dataclasses import asdict, dataclass, field, fields

CONFIG_DIR = os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"), "soulsync")
CONFIG_PATH = os.path.join(CONFIG_DIR, "config.json")


@dataclass
class ClientConfig:
    # How to reach the bridge
    connection: str = "ssh"            # "ssh" (tunnel) or "direct" (developer use: an existing local URL)
    host: str = ""                     # server address (e.g. its Tailscale IP) — set in Settings
    ssh_user: str = ""                 # account that runs Nicotine+ on the server
    ssh_key: str = "~/.ssh/soulsync_tunnel"
    ssh_port: int = 22
    ssh_options: list = field(default_factory=list)   # extra "-o" options; config file only
    direct_url: str = "http://127.0.0.1:47800"
    # Apple Music
    storefront: str = "us"
    # UI
    window_width: int = 1280
    window_height: int = 820
    last_page: str = "dashboard"
    search_hide_locked: bool = True

    @property
    def needs_setup(self):
        return self.connection == "ssh" and not (self.host and self.ssh_user)

    @property
    def ssh_key_path(self):
        return os.path.expanduser(self.ssh_key)

    @classmethod
    def load(cls):
        try:
            with open(CONFIG_PATH, encoding="utf-8") as handle:
                data = json.load(handle)
        except (OSError, ValueError):
            data = {}
        known = {field.name for field in fields(cls)}
        config = cls(**{key: value for key, value in data.items() if key in known})
        # Developer override (e.g. scripts/dev_bridge.py); never persisted
        if os.environ.get("SOULSYNC_DIRECT_URL"):
            config.connection = "direct"
            config.direct_url = os.environ["SOULSYNC_DIRECT_URL"]
            config._transient = True
        return config

    def save(self):
        if getattr(self, "_transient", False):
            return
        os.makedirs(CONFIG_DIR, mode=0o700, exist_ok=True)
        tmp = CONFIG_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(asdict(self), handle, indent=2)
        os.replace(tmp, CONFIG_PATH)
