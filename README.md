# SoulSync

A Linux desktop app (GTK 4 + libadwaita) that drives **Nicotine+ running on your own server**:

- **Manual Search**: search Soulseek through the server's Nicotine+. Results are sortable and filterable, with format, bitrate, sample rate, bit depth, size, user and slot availability. Select several files and download them.
- **Playlist Sync**: paste a public Apple Music playlist link. SoulSync reads it, checks your existing collection, and finds the missing tracks in the best available quality (DSD → hi-res → CD lossless → optional MP3 320/AAC). It verifies each download (fake-lossless detection) and falls back to the next candidate if one fails.
- **Downloads**: live progress, speed and ETA, with pause, resume, retry and cancel. Downloads run **on the server** and continue while the laptop is off.
- **Library**: read-only browser for your collection and for SoulSync's own folder.
- **Dashboard** and **Settings**: destination folder, free-space minimum (default 5 GB), quality rules, timeouts.

Everything SoulSync downloads goes into **`<Nicotine+ download folder>/SoulSync-Test/Artist/Album/Track.ext`**. Your existing music is never modified, moved, renamed, deleted or merged into, and files are never overwritten.

## How it fits together

```
laptop: SoulSync app ──SSH (dedicated key: no shell, no forwarding)──► server: Nicotine+ ── SoulSync Bridge plugin
```

The server part is a Nicotine+ plugin (`server/soulsync_bridge`). It uses Nicotine+'s own Soulseek connection and gives every download its own destination folder, so Nicotine+'s settings are never changed. Its API listens on `127.0.0.1` only. The laptop reaches it through a restricted SSH key whose forced command can do nothing but relay to that port. See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

## Setup

**[docs/SERVER_SETUP.md](docs/SERVER_SETUP.md)** explains every server-side step, exactly what it changes, and how to revoke it. In short:

1. Laptop: `packaging/install.sh`, then set *Settings → Connection* (server address and the account that runs Nicotine+).
2. Laptop: `scripts/make-server-script.sh` creates the two dedicated SSH keys and writes `local/server-authorize-keys.sh`.
3. Server, as the Nicotine+ account: run that script (adds the two restricted keys).
4. Laptop: `scripts/deploy.sh --no-reload` copies the plugin. Afterwards remove the deploy key again with `--remove-deploy`.
5. Nicotine+: *Preferences → Plugins →* tick **SoulSync Bridge**.
6. Start **SoulSync**. It pairs on its own.

**Requirements.** Server: Nicotine+ 3.3.x, Python 3, ffmpeg, rsync, OpenBSD netcat. Laptop: Python 3 with PyGObject, GTK 4, libadwaita, OpenSSH, rsync, and a Secret Service keyring.

## Using it

- **Ctrl+F** jumps to Search; **Alt+1…6** switches pages.
- **Search:** results arrive over about 15–60 s. *Select best per file name* picks the highest-quality copy of each distinct file. Hover a quality badge to see why a file was scored that way. Red badges mean the size doesn't fit the claimed format.
- **Playlist Sync → New Sync:** after loading a playlist, tracks already in your collection are marked *In library*. Use *Missing only* to sync just the missing ones. Progress is under *Sync Jobs*, and you can close the app while a job runs.
- **Rejected** downloads (playlist mode) go to `SoulSync-Test/.quarantine/`, with the reason in Downloads → Details. Manual downloads are never rejected, only flagged.
- If free space drops to the minimum, SoulSync pauses its downloads (*Waiting for space*) and resumes them when space is available again. It never deletes anything.

## Limitations

- Nicotine+, and therefore the bridge, only runs while its desktop session on the server is logged in.
- A lossless file made from a modern **MP3 V0** can't be detected as fake. Lower-bitrate and 320 kbps transcodes, upsampled "hi-res" and 16-bit-padded files can.
- Apple Music pages may embed only the first ~100 tracks of very long playlists. The app warns you; an Apple MusicKit developer token (Settings → Apple Music) fetches the rest for catalog playlists.
- Soulseek availability varies. A track marked "not found" may succeed with *Retry failed* later.
- If every search comes back empty while Nicotine+ shows Online, see [docs/TROUBLESHOOTING.md](docs/TROUBLESHOOTING.md).

## Development

```bash
uv venv --system-site-packages .venv && .venv/bin/pip install nicotine-plus==3.3.10 pytest
.venv/bin/python -m pytest -q tests
```

- `scripts/dev_bridge.py --dir /tmp/x --port 47811` runs the real bridge with a **simulated** Soulseek network. To point the app at it, run this from `client/`:
  `SOULSYNC_TOKEN=<printed token> SOULSYNC_DIRECT_URL=http://127.0.0.1:47811 python3 -m soulsync`. These overrides never touch your saved config or keyring.
- `scripts/snapshot_ui.py OUT_DIR` renders each page to PNG against the dev bridge.
- Machine-specific files (generated server script, personal notes) belong in `local/`, which git ignores.
- Branching, releases and the pre-commit secret check: [docs/DEVELOPMENT.md](docs/DEVELOPMENT.md). Changes: [CHANGELOG.md](CHANGELOG.md).
