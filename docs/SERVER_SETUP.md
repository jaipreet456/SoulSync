# Server setup, access and revocation

SoulSync needs **no sudo, no `sshd_config` changes, no new open ports and no OS changes** on the server. Every server-side step below is done by you, as the account that runs Nicotine+.

Placeholders used below:

| Placeholder | Meaning |
|---|---|
| `<server>` | The server's address as seen from the laptop, e.g. its Tailscale IP |
| `<nicotine-user>` | The server account that runs Nicotine+ |
| `<admin-user>` | Your normal SSH account on the server (only used to copy one file) |
| `<download-folder>` | Nicotine+'s download folder (*Preferences → Downloads*) |

## Requirements

- Server: Nicotine+ 3.3.x with plugins enabled, Python 3, `ffmpeg`/`ffprobe`, `rsync` (for `/usr/bin/rrsync`), OpenBSD `nc` (`netcat-openbsd`), OpenSSH ≥ 8.x.
- Laptop: Python 3 with PyGObject, GTK 4 and libadwaita, OpenSSH client, rsync, and a Secret Service keyring (e.g. gnome-keyring).
- The laptop can reach the server over SSH. A private network such as Tailscale is recommended; the keys are bound to the laptop's addresses.

## What changes on the server, in full

| Change | Where | Who |
|---|---|---|
| Two lines added to `<nicotine-user>`'s `authorized_keys` (a timestamped backup is made first) | `~<nicotine-user>/.ssh/authorized_keys` | You, with the generated `server-authorize-keys.sh` |
| An empty plugin folder | `~<nicotine-user>/.local/share/nicotine/plugins/soulsync_bridge/` | Same script |
| The plugin's code copied into that folder | same | `scripts/deploy.sh` (deploy key) |
| "SoulSync Bridge" ticked in Nicotine+ → Preferences → Plugins. Nicotine+ itself adds `soulsync_bridge` to its enabled-plugins list. **This is the only change to Nicotine+'s config**, made by Nicotine+'s own dialog. | Nicotine+ config | You |
| The bridge's own data: settings, token (0600), SQLite DB, library cache, log | `~<nicotine-user>/.local/share/soulsync/` | The plugin |
| SoulSync's download folder with a `.soulsync-root` marker | `<download-folder>/SoulSync-Test/` | The plugin |

On first start the plugin reads (never writes) Nicotine+'s configuration. Your **download folder and shared folders** become the "existing collection", which SoulSync only reads, and `<download-folder>/SoulSync-Test` becomes its destination. Both are saved in the bridge's own `settings.json`. Both can be changed later in the app's *Settings* (library folders: *Settings → Library folders*); library folders on other drives can be added there, and SoulSync shows all of them as one library. SoulSync records which drive (filesystem UUID) each folder is on and never scans or writes to a folder whose drive is unavailable. Nothing outside the destination folder is ever written to, and SoulSync never creates folders outside it: a music folder on a new drive must be created by you (owned by the Nicotine+ account).

## The two dedicated SSH keys

Both are created on the laptop by `scripts/make-server-script.sh`, for SoulSync only. Your general-purpose key is not used.

| Key (laptop) | Allowed to do | Not allowed |
|---|---|---|
| `~/.ssh/soulsync_tunnel` | Exactly two things: `ssh … token` prints the bridge token; any other request connects the SSH session's input/output to **127.0.0.1:47800** (the bridge API) through `nc`. | Shell, PTY, **all** port forwarding (`-L`, `-R`, `-D`, Unix sockets), agent/X11, SFTP |
| `~/.ssh/soulsync_deploy` | `rsync` into the plugin folder only (`/usr/bin/rrsync -munge`) | Shell, PTY, forwarding, any other folder, working symlinks |

The lines that get added (`<laptop-addresses>` is filled in by the generator):

```
restrict,from="<laptop-addresses>",command="if [ \"$SSH_ORIGINAL_COMMAND\" = token ]; then exec /bin/cat ~/.local/share/soulsync/token; else exec /usr/bin/nc -N -w 120 127.0.0.1 47800; fi" ssh-ed25519 AAAA… soulsync-tunnel@<laptop>
restrict,from="<laptop-addresses>",command="/usr/bin/rrsync -munge ~/.local/share/nicotine/plugins/soulsync_bridge" ssh-ed25519 AAAA… soulsync-deploy@<laptop>
```

(The real lines contain the absolute home path rather than `~`.)

| Option | Effect |
|---|---|
| `restrict` (both) | Turns off every SSH feature: PTY, all port forwarding, agent and X11 forwarding, `~/.ssh/rc`. **Neither line turns any of them back on.** |
| `from="…"` (both) | Only the laptop's addresses may use the key. A copied key file is useless from anywhere else. |
| tunnel `command="…"` | Whatever the client asks to run, only this runs, via the account's login shell. The requested text is only *compared* with `token` and never executed, so it can't inject commands. `nc -N` relays to the bridge and exits when the session ends; `-w 120` ends a relay idle for 2 minutes, so none pile up. |
| deploy `command="/usr/bin/rrsync -munge …"` | rsync confined to the plugin folder. `..` is rejected, absolute paths are anchored inside the folder, and real paths are checked. `-munge` stores any uploaded symlink in a form that points nowhere, so nothing can be read or written through one. |

### Why the tunnel key has no port forwarding

`port-forwarding,permitopen="127.0.0.1:47800"` looks sufficient, but `permitopen` only limits **local** forwards (`-L`). With it, OpenSSH still allows `-R` (listening on the server) and remote Unix-socket forwarding. Forwarding can't be narrowed further per key: `permitlisten="none"` is rejected in `authorized_keys`, and Unix-socket forwarding has no per-key limit. So the key has **no forwarding**, and its forced command makes the one connection itself.

The app keeps one SSH connection open and runs each request as a short session over it (OpenSSH `ControlMaster`), at about 30 ms per request.

### Verification

These checks ran against a throwaway `sshd` (OpenSSH 10.x, default forwarding settings), using the lines **generated by the script itself**:

| Attempt with the tunnel key | Result |
|---|---|
| `ssh … token` | prints the token |
| `ssh … id`, `ssh … 'token; id'`, quote-injection attempts | treated as a relay request: nothing executed |
| interactive shell / PTY, SFTP | refused |
| `-L` to 127.0.0.1:47800, to another port, to a Unix socket | refused |
| `-R` TCP listen, `-R` Unix socket, `-D` SOCKS | refused |
| key used from a non-allowed address | refused |

| Attempt with the deploy key | Result |
|---|---|
| normal deploy into the plugin folder | works |
| write or read `../../outside` | refused (`do not use ..`) |
| write to an absolute path such as `/tmp/x` | lands *inside* the plugin folder |
| upload a symlink to a folder outside | stored munged (`/rsyncd-munged/…`), so it points nowhere |
| write or read through that symlink, including a crafted `--relative --no-implied-dirs` transfer | refused |
| shell command, `-L`, `-R` | refused |

### Risk notes
- **The tunnel key equals control of SoulSync.** Anyone holding it, from an allowed address, can use the SoulSync API: search, download into the destination folder, and change bridge settings. Nothing else is reachable through it.
- **The deploy key can only write inside the plugin folder, but that is still code execution as `<nicotine-user>`.** Plugin code runs inside Nicotine+ the next time the plugin loads. Keep this key installed only while updating SoulSync (`--remove-deploy` afterwards), or give it a passphrase: `ssh-keygen -p -f ~/.ssh/soulsync_deploy`.
- The tunnel key has no passphrase, so the app can connect unattended. It is mode 0600. The bridge token is stored in the desktop keyring.

## Install steps (in order)

1. **Configure the app's connection** (laptop). Either install the app first (`packaging/install.sh`) and fill in *Settings → Connection*, or create `~/.config/soulsync/config.json`:
   ```json
   {"host": "<server>", "ssh_user": "<nicotine-user>"}
   ```
2. **Generate the server script** (laptop):
   ```bash
   scripts/make-server-script.sh        # uses `tailscale ip` and the ssh_user above; or pass --from / --user
   scp local/server-authorize-keys.sh <admin-user>@<server>:/tmp/soulsync-keys.sh
   ```
   It prints the generated script's SHA-256. Check it on the server before running.
3. **Authorise the keys** (server, as `<nicotine-user>`, e.g. in its desktop session, or `sudo -u <nicotine-user> -H bash …`):
   ```bash
   sha256sum /tmp/soulsync-keys.sh                   # compare with the printed value
   bash /tmp/soulsync-keys.sh
   ```
   Keep the file until step 5. `--tunnel-only` skips the deploy key; you would then copy the plugin folder yourself.
4. **Copy the plugin** (laptop): `scripts/deploy.sh --no-reload`
5. **Remove the deploy key again** (server, as `<nicotine-user>`): `bash /tmp/soulsync-keys.sh --remove-deploy`. Then `<admin-user>` deletes `/tmp/soulsync-keys.sh`.
6. **Enable it**: Nicotine+ → *Preferences → Plugins →* tick **SoulSync Bridge**. The log shows `SoulSync Bridge … started`.
7. **Start the app** (laptop). It pairs automatically through the tunnel key.

**Updating the plugin later:** re-add only the deploy key (`bash server-authorize-keys.sh --deploy-only`; the tunnel key is left untouched), run `scripts/deploy.sh`, then remove the key again (step 5). Before updating, back up the bridge's database with SQLite's online backup (it is in WAL mode, so don't copy the open file), e.g. as `<nicotine-user>`: `python3 -c 'import sqlite3,os; d=os.path.expanduser("~/.local/share/soulsync/"); sqlite3.connect(d+"soulsync.db").backup(sqlite3.connect(d+"soulsync-backup.db"))'`. `deploy.sh` asks the running bridge to reload itself; Nicotine+ is not restarted. To try a new version on the server first, without touching the installed plugin, Nicotine+ or any music, copy the repository to a temporary folder as `<admin-user>` and run `python3 scripts/rehearse.py`.

## Revoking access

| Goal | Do this |
|---|---|
| Remove only the deploy key | as `<nicotine-user>`: `bash server-authorize-keys.sh --remove-deploy` |
| Remove all SoulSync SSH access | as `<nicotine-user>`: `bash server-authorize-keys.sh --revoke`. Or delete the lines containing `soulsync-tunnel@` / `soulsync-deploy@` from `~/.ssh/authorized_keys` by hand. |
| Invalidate the API token | delete `~/.local/share/soulsync/token` on the server, then disable and re-enable the plugin. The app re-pairs automatically. |
| Stop the bridge | untick "SoulSync Bridge" in Nicotine+ → Preferences → Plugins |
| Uninstall the bridge completely | untick it, then delete `~/.local/share/nicotine/plugins/soulsync_bridge/` and (optionally) `~/.local/share/soulsync/`. `SoulSync-Test/` holds your music; it is never deleted automatically. |
| Clean the laptop | `packaging/install.sh --uninstall`, `rm ~/.ssh/soulsync_tunnel* ~/.ssh/soulsync_deploy*`, `secret-tool clear name bridge-token`, `rm -r ~/.config/soulsync` |

Removing a key stops **new** connections immediately. An already-open SoulSync connection stays up until it drops, so close the app as well.

## Things to know

- If the Nicotine+ account's session sets a non-default `XDG_DATA_HOME`, the token path in the tunnel line must match `$XDG_DATA_HOME/soulsync/token`.
- If the laptop's addresses change, run `scripts/make-server-script.sh` again and re-run the generated script on the server. It replaces the old SoulSync lines.
- The bridge listens on `127.0.0.1:47800` only. It is not reachable from the network; the only way in from outside is the tunnel key's relay.
