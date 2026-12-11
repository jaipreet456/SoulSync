# SoulSync — Architecture

SoulSync has two parts: a **Nicotine+ plugin** ("SoulSync Bridge") on the machine that runs Nicotine+, and a **GTK desktop app** on the laptop. Setup and access control are described in [SERVER_SETUP.md](SERVER_SETUP.md).

## 1. Target environment

- **Server:** a Linux machine (developed against Ubuntu) running **Nicotine+ 3.3.x** in a desktop session, with Python 3, ffmpeg/ffprobe, rsync and OpenBSD netcat. It may be small: the reference machine has 4 cores and under 3 GB of RAM. The music collection may share the root disk, so the free-space guard is mandatory.
- **Laptop:** Linux with GTK 4, libadwaita and PyGObject (developed on Arch/Hyprland, Wayland), OpenSSH and a Secret Service keyring.
- **Network:** the laptop reaches the server over SSH. A private overlay such as Tailscale is recommended; the SSH keys are bound to the laptop's addresses.
- Nicotine+'s download folder often *is* the music collection. That is why every SoulSync download gets its own destination folder instead of changing Nicotine+'s settings.

## 2. Integration choice

| Option | Verdict |
|---|---|
| **Nicotine+ plugin exposing a private API ("SoulSync Bridge")** | **Chosen.** Runs inside the existing Nicotine+ process, with the same account, shares and queue. Every download gets its own `folder_path`, so the global download folder is never changed. Downloads keep running when the laptop is off. |
| slskd / a second headless Nicotine+ | Rejected: a second Soulseek login kicks Nicotine+ off, and the RAM cost is high. |
| Remote-controlling the GUI or editing Nicotine+ files | Rejected as fragile and unsafe. |

## 3. Components

```
 Laptop (Linux, GTK 4)                            Server (Nicotine+ account)  
┌──────────────────────────────┐  ssh (key with  ┌────────────────────────────────────────────┐
│ SoulSync (GTK4 + libadwaita) │  no forwarding; │ Nicotine+ 3.3.10                            │
│  Dashboard · Search ·        │  forced command │  └─ plugin soulsync_bridge                  │
│  Playlist Sync · Downloads · │  relays to      │      • HTTP JSON API on 127.0.0.1:47800     │
│  Library · Settings          │  127.0.0.1:47800│        (bearer token, localhost only)       │
│  • Apple Music page parser   │                 │      • SearchManager (hidden from the GUI)  │
│  • polls the API (1 s)       │                 │      • DownloadManager + space guard        │
│  • token in gnome-keyring    │                 │      • PlaylistEngine (jobs, fallbacks)     │
└──────────────────────────────┘                 │      • Verifier (ffprobe/ffmpeg, niced)     │
                                                 │      • LibraryIndex (read-only scan)        │
                                                 │      • SQLite + settings in                 │
                                                 │        ~/.local/share/soulsync/             │
                                                 └────────────────────────────────────────────┘
```

### Server plugin (`server/soulsync_bridge/`)
| Module | Role |
|---|---|
| `__init__.py` | Nicotine+ `BasePlugin`. Starts and stops the service; forwards `download_finished_notification`. |
| `ssbridge/service.py` | Wires everything up: 1 s guarded tick, HTTP routes, token creation (0600). |
| `ssbridge/api.py` | `ThreadingHTTPServer` bound to 127.0.0.1. It refuses to bind to anything but localhost, and uses a constant-time token check and an 8 MB body cap. |
| `ssbridge/nicotine.py` | The only module that calls Nicotine+ internals: search, enqueue, abort, retry, clear and status mapping. |
| `ssbridge/searches.py` | Searches are **not** registered in `core.search.searches`, so no hidden tabs or history appear in the Nicotine+ GUI. Results are filtered (no video) and quality-classified. |
| `ssbridge/downloads.py` | SoulSync's own download records, staging under `<dest>/.incoming/<id>`, verification, moving into `Artist/Album/`, the free-space guard, timeouts and the blocklist. |
| `ssbridge/jobs.py` | Playlist automation: match the library, search, rank, try candidates one by one, and fall back to the next on failure. |
| `ssbridge/audio.py` | Format classification, quality tiers and candidate matching. |
| `ssbridge/verify.py` | Post-download analysis (see §5). |
| `ssbridge/library.py` | Read-only index of the existing collection and SoulSync-Test, with mtime-based cache reuse. |
| `ssbridge/paths.py` | `SafeRoot`: every write is realpath-checked to be inside the destination root. |
| `ssbridge/settings.py` | Bridge settings (own file, validated). |
| `ssbridge/db.py` | SQLite (WAL) tables: downloads, jobs, job_tracks, blocklist. |

**Crash safety:** in Nicotine+ 3.3, an exception inside a scheduled or event callback makes Nicotine+ **quit**. Every callback the plugin registers is therefore wrapped in `guard()`, which logs the error to `bridge.log` and swallows it.

### Desktop client (`client/soulsync/`)
- `connection.py` keeps one authenticated SSH master connection (`ControlMaster`; `BatchMode`, `IdentitiesOnly`, `StrictHostKeyChecking=yes`, keepalives, reconnect backoff). It serves a local port on the laptop, and each local connection becomes one `ssh … connect` session over that master. The key's forced command pipes that session to 127.0.0.1:47800 with `nc`. **The key itself has no port forwarding at all** (see SERVER_SETUP.md for why and how this was tested). Pairing runs `ssh … token`, and the token is stored in gnome-keyring.
- `api.py` is a thin JSON client for every bridge route.
- `applemusic.py` reads the playlist data that public pages embed (`serialized-server-data`, with an `ld+json` fallback). If you give it your own Apple MusicKit developer token, it uses the official catalog API for complete track lists.
- `pages/*` holds one page per section. `widgets.DataTable` is a virtualised, sortable, filterable `Gtk.ColumnView`.

**Live updates use polling, not Server-Sent Events.** The visible page refreshes once per second; hidden pages don't poll. This is simpler and copes better with tunnel reconnects, and the data per poll is small.

## 4. Safety rules (enforced in code, covered by tests)

1. **All writes are confined to the destination root**, which defaults to `<Nicotine+ download folder>/SoulSync-Test`. Every path is resolved with `realpath` and checked before any mkdir, move or delete, so symlinks and `..` can't escape it.
2. The destination root must be a new or empty folder, or one SoulSync created (it contains `.soulsync-root`). It can never *be* or *contain* the library root. Changing it in Settings runs the same validation.
3. Library scanning is **read-only**: `scandir` plus tag reads.
4. Files are never overwritten. Moves use `link()` and then `unlink()`, which fails on an existing name, and a collision gets ` (2)`, ` (3)` and so on.
5. Downloads never go into existing artist or album folders, only into `SoulSync-Test/Artist/Album/`.
6. **Free-space guard:** a download starts only if free space minus space reserved for active downloads, minus the file size, stays ≥ the minimum (default 5 GB). Both the destination filesystem and Nicotine+'s incomplete folder are checked. If space drops, active SoulSync downloads are paused, and they resume when space is back. Nothing is ever deleted to make room.
7. The plugin never writes Nicotine+'s configuration. It only *reads* the download and shared folders from it on first start. Its own settings, database, token and log live in `~/.local/share/soulsync/` of the Nicotine+ account.
8. Downloads that already exist in Nicotine+ outside SoulSync are never adopted or altered.

## 5. Audio quality engine

**Excluded:** video (mp4, mkv, webm, …), non-audio files, locked files.

**Ranking (playlist mode and "Select best"):**
1. DSD (`.dsf`/`.dff`). Rate decides order within the tier. It can be turned off in Settings.
2. Hi-res lossless: ≥24-bit or >48 kHz.
3. CD-quality lossless.
4. Optional fallback: MP3 320 CBR, MP3 V0 (only when the minimum MP3 bitrate is set to 256 or lower), AAC ≥256.

Peer metadata is self-reported. Plausibility is checked from size ÷ duration (for example, a "24/96 FLAC" at 700 kbps is penalised). In playlist mode, a candidate must also match the title, a version word must be present in both titles or neither (live, remix, instrumental, sped up, …), and the duration must be close.

**Post-download verification** (on the server, `nice -n 10`):
- `ffprobe` reports the real codec, rate, depth and duration.
- `ffmpeg` measures band energy (1 kHz bands from 11 kHz to Nyquist) to find a **spectral cliff**. A cliff at or below 19.5 kHz → *suspect lossy transcode*. Below 21 kHz → note "possibly from a 320 kbps source".
- For hi-res: if there's no energy above ~25 kHz while the audible band is loud, the file is flagged *upsampled*. If the samples only ever use 16 bits, it is flagged *padded to 24-bit*.
- Playlist mode moves suspect files to `SoulSync-Test/.quarantine/` and tries the next candidate. Manual mode keeps the file and shows the flag.
- **Known limit:** a FLAC made from a modern LAME **V0** MP3 has no lowpass cliff and cannot be detected this way. No spectral check can catch it reliably.

On the reference server, genuine 24/44.1, 24/48 and 24/96 FLAC and DSF files all verified **ok**. Analysis takes 2–6 s per FLAC and about 10 s per DSD file on a low-power CPU.

## 6. Failure handling (playlist mode)

Track states: `pending → have (already in the library) | searching → downloading → done | next candidate | not found | failed | skipped`.
- A candidate fails on any of these: a Nicotine+ error status; staying queued longer than the timeout (default 10 min); stalling (default 3 min); the user going offline; failed verification; a duration mismatch.
- A failed `(user, file)` is blocklisted permanently and never retried. A user with three or more failures is deprioritised. At most 2 candidates per user.
- Up to `max_candidates` (default 5) are tried per track. Automated searches run one at a time, spaced 6 s apart, to respect Soulseek's rate limits.
- Job state is in SQLite, so after a Nicotine+ restart the job continues where it stopped.

## 7. Known limitations

- **Nicotine+ (and so the bridge) only runs while its desktop session is alive**, for example an xrdp login. After a reboot with no login, neither Nicotine+ nor SoulSync runs.
- Apple Music public pages may embed only the first ~100 tracks of very long playlists. The app warns about this, and an official MusicKit developer token (Settings → Apple Music) fetches the whole list. Personal `pl.u-` playlists can only be read from the page.
- Soulseek availability changes from minute to minute. "Not found" often succeeds on a retry later.
- The bridge reports Soulseek as online from Nicotine+'s own login state. It can't detect a stale server-side registration, where searches return nothing although Nicotine+ shows Online. See [TROUBLESHOOTING.md](TROUBLESHOOTING.md).
- Tag data from peers is unreliable. Playlist downloads are named from Apple's metadata; manual downloads from the file's tags, falling back to the remote folder names.

## 8. Development and tests

- `tests/server` covers the plugin against a fake Nicotine+ core built from the real `pynicotine` 3.3.10 classes: path safety, the space guard, no-overwrite, search → download → organise, playlist jobs with transcode rejection and fallback, and timeouts.
- `tests/client` covers Apple Music parsing, formatting and the SSH stdio relay, plus an API contract test that runs the real client against the real bridge.
- `scripts/dev_bridge.py` runs the bridge with a simulated Soulseek network (fake peers, slow queues, stalls, a transcoder) for UI work without touching a real Soulseek account. `scripts/snapshot_ui.py` renders every page to PNG.
- Workflow, branching, releases and the secret check are described in [DEVELOPMENT.md](DEVELOPMENT.md).
