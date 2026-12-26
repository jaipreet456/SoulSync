# SoulSync

A Linux desktop app (GTK 4 + libadwaita) that drives **Nicotine+ running on your own server**:

- **Manual Search**: search Soulseek through the server's Nicotine+. Results are sortable and filterable, with format, bitrate, sample rate, bit depth, size, user and slot availability. Select several files and download them.
- **Playlist Sync**: paste a public Apple Music playlist link. SoulSync reads it, checks your whole collection (every drive), and finds the missing tracks in the best available quality (DSD → hi-res → CD lossless → optional MP3 320/AAC). It verifies each download (fake-lossless detection) and falls back to the next source you approved if one fails.
- **Downloads**: live progress, speed and ETA, with pause, resume, retry and cancel. Downloads run **on the server** and continue while the laptop is off.
- **Library**: one combined, read-only library across all your music folders and drives (for example an SSD and an HDD). Each track shows which drive it is on and its full path.
- **Dashboard** and **Settings**: library folders, destination folder, free-space minimum (default 5 GB), quality rules, timeouts.

Everything SoulSync downloads goes into **`<download folder>/Artist/Album/Track.ext`**. By default the download folder is `<Nicotine+ download folder>/SoulSync-Test`; it can be any new folder, including one on another drive. Your existing music is never modified, moved, renamed, deleted or merged into, and files are never overwritten.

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
- **Long playlists:** without setup SoulSync reads Apple's public playlist page, which lists only the first 300 tracks — such an import is marked *Incomplete* and nothing is downloaded from it without your explicit OK. To import every track, add your own Apple Music developer token: see [docs/APPLE_MUSIC.md](docs/APPLE_MUSIC.md). Duplicate entries are flagged and not ticked.
- **Playlist Sync → New Sync:** after loading a playlist, tracks already on any of your library drives are marked *In library · SSD* (or *HDD*), whichever drive downloads go to. Use *Missing only* to sync just the missing ones, then **Analyze**.
- **Playlist Sync → Review:** nothing is downloaded yet. The server searches for the missing tracks (one search at a time, roughly 20 s per track; it continues if you close the app) and shows what it would download: per track the chosen source, quality and size, and in total the download size (exact sizes and "~" estimates shown separately), free space on the download drive now and afterwards, and the 5 GB reserve. Select a track to pick another source or leave it out; use the quality menu to cap the quality for the whole playlist. **Download** starts it after a final check of library and free space on the server; if the reserve would be broken, it explains why and starts nothing. Progress is then under *Sync Jobs*.
- **Possible match:** a track that may be the one you have, but differs in remaster or edition, ISRC or length, is never downloaded automatically. Select it in *Sync Jobs* to see why, then choose *Mark as in library* or *Find a source to review* (*Download anyway* in the review itself). Live, demo, acoustic, remix, radio-edit, re-recorded and *Taylor's Version* tracks are always treated as different recordings; the same recording in another format (MP3, FLAC, DSD) counts as already owned.
- **Search:** the *Library* column marks files you already have (*Have · SSD*) or may have (*Maybe*); downloading one of them asks first.
- **Rejected** downloads (playlist mode) go to `SoulSync-Test/.quarantine/`, with the reason in Downloads → Details. Manual downloads are never rejected, only flagged.
- If free space drops to the minimum, SoulSync pauses its downloads (*Waiting for space*) and resumes them when space is available again. It never deletes anything.

### Music on more than one drive

1. On the server, create a music folder on the new drive, owned by the account that runs Nicotine+ (for example `<mount point>/Music`). SoulSync does not create folders outside its own download folder.
2. In SoulSync, *Settings → Library folders*: add that folder. All folders appear as one library; the *Storage* column shows where each file is.
3. Optionally set *Settings → Download folder* to a new folder inside it (for example `<mount point>/Music/SoulSync-Test`). SoulSync records which drive that is.
4. Optionally share the new folder in Nicotine+ yourself; SoulSync doesn't change Nicotine+'s shares.

If a drive is unplugged or not mounted, its tracks stay in the library (marked unavailable) and still count as "already in library"; downloads to it wait (*Waiting for drive*) and nothing is written to the empty mount point. When the drive returns, SoulSync notices within a minute and rescans it.

## Limitations

- Nicotine+, and therefore the bridge, only runs while its desktop session on the server is logged in.
- A lossless file made from a modern **MP3 V0** can't be detected as fake. Lower-bitrate and 320 kbps transcodes, upsampled "hi-res" and 16-bit-padded files can.
- Apple Music pages may embed only the first ~100 tracks of very long playlists. The app warns you; an Apple MusicKit developer token (Settings → Apple Music) fetches the rest for catalog playlists.
- Soulseek availability varies. A track marked "not found" may succeed with *Retry failed* later; new sources are shown for review before anything is downloaded. "Not checked" means that Soulseek delivered no search results at all: use *Check remaining songs*.
- If every search comes back empty while Nicotine+ shows Online, see [docs/TROUBLESHOOTING.md](docs/TROUBLESHOOTING.md).

## Development

```bash
uv venv --system-site-packages .venv && .venv/bin/pip install nicotine-plus==3.3.10 pytest
.venv/bin/python -m pytest -q tests
```

- `scripts/dev_bridge.py --dir /tmp/x --port 47811` runs the real bridge with a **simulated** Soulseek network. To point the app at it, run this from `client/`:
  `SOULSYNC_TOKEN=<printed token> SOULSYNC_DIRECT_URL=http://127.0.0.1:47811 python3 -m soulsync`. These overrides never touch your saved config or keyring.
- `scripts/rehearse.py` checks a release against the same simulation, in a temporary folder and on its own port: outage, approved sources, follow-up review, cancelling one song and a playlist, free-space reserve. It takes about two minutes.
- `scripts/snapshot_ui.py OUT_DIR` renders each page to PNG against the dev bridge.
- Machine-specific files (generated server script, personal notes) belong in `local/`, which git ignores.
- Branching, releases and the pre-commit secret check: [docs/DEVELOPMENT.md](docs/DEVELOPMENT.md). Changes: [CHANGELOG.md](CHANGELOG.md).
