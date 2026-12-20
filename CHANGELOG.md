# Changelog

All notable changes to SoulSync are recorded here. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses [semantic versioning](https://semver.org/).

## [Unreleased]

### Fixed
- **Long Apple Music playlists were silently cut to 300 tracks.** Apple's public playlist page embeds only the first 300 tracks and reports "300 songs" everywhere on the page, so SoulSync showed 300 tracks as a complete playlist. The page's pointer to the next page is now recognised and such an import is marked incomplete ("300 tracks imported; the playlist has at least 301").
- With a developer token, public user playlists (`pl.u-…`) are now read through the Apple Music API too (they were always read from the page).
- The review no longer sends every track's candidate list with each refresh (6 MB per refresh for a 1,455-track playlist); the list is loaded for the selected track only.

### Added
- **Complete playlist import** through the Apple Music API with your own (optional) developer token — tested against a simulated API; to be verified against Apple once a token is available: pages of 100 until Apple's reported total is reached (also when Apple leaves out the `next` link), three attempts per page for timeouts, interrupted connections and HTTP 429/5xx, ISRC, track and disc numbers.
- **Import report** for every playlist: tracks reported by Apple, imported, duplicate entries, entries unavailable on Apple Music, entries Apple did not return, pages that failed to load. Shown under the playlist and in the review; *Try again* continues an interrupted import from the failed page.
- **Duplicates** across the whole playlist are flagged (same Apple ID, or same ISRC from another release), not ticked by default and never removed; titles alone never make a duplicate.
- **Review of incomplete playlists:** analysing one asks first; the review shows what is missing, *Retrieve missing tracks* adds the rest to the review (analysed before downloading), and *Download* stays disabled until the missing tracks are there or you tick that you accept an incomplete playlist. The server refuses an unaccepted confirmation (409).
- Settings → Apple Music shows whether a developer token is stored and when it expires (never the token), checks a pasted token, and can remove it. `scripts/apple-music-token.py` creates a token from your MusicKit key with `openssl` and stores it in the keyring. Guide: `docs/APPLE_MUSIC.md`. `*.p8` / `AuthKey_*` files are git-ignored and, like anything that looks like a token, refused by `scripts/check-secrets.sh`.
- API: `POST /api/jobs/<id>/tracks` (add tracks to a job under review), `GET /api/jobs/<id>/tracks/<track>/candidates`; `confirm` takes `accept_incomplete`; the review plan carries `import`. `API_VERSION` is now 4.

- **Pre-download review for playlists.** *Analyze* replaces *Start sync*: the server checks every track against the whole library (all drives), searches Soulseek for the missing ones and ranks the sources as before (DSD → hi-res → CD lossless → optional MP3/AAC, no videos) — but downloads nothing. The new *Review* tab shows analysis progress (it continues on the server when the app is closed), then the breakdown (already available, to download, not found, possible matches, left out), each track's chosen source with quality, user and size, and a storage summary: download size split into exact sizes (reported by the source) and estimates (from length and format, marked "~"), the size if fallback sources are needed, the download drive, free space now and afterwards, and the 5 GB reserve. Pick another source per track, set a quality limit for the playlist (*Best quality*, *Up to hi-res*, *Up to CD*, *MP3/AAC only*; totals update immediately), leave tracks out, and decide possible matches. *Download* asks for confirmation; the server then re-checks the library and the free space (using the size with fallbacks) and refuses with an explanation if the reserve would be broken. *Cancel* ends the playlist with nothing downloaded. Reviews and choices are stored on the server and survive app and server restarts.
- The space check for a whole playlist counts the full size against the download drive and, if Nicotine+'s incomplete-downloads folder is on another drive, only the files downloading at the same time against that drive.
- API: `GET /api/jobs/<id>/review`, `POST /api/jobs/<id>/quality`, `POST /api/jobs/<id>/confirm`; `POST /api/jobs` takes `review`; track actions `choose` (with `candidate`), `skip`, `include`. Jobs created without `review` behave exactly as before. The app refuses to *Analyze* against an older bridge (which would ignore `review` and start downloading).
- **Unified library across drives.** Any number of library folders, on any number of drives (e.g. the existing collection on an SSD and a music folder on an HDD), form one library: one artist list, one album list, one track list, combined statistics and one search. Every track keeps its real location — drive (SSD / HDD, detected from the kernel; renameable) and full path — shown in the Library's new *Storage* column and track details panel.
- **Drive identity.** Every library folder and the download destination are tied to the filesystem UUID they were configured on. A folder on an unavailable drive is never scanned or written to: an unmounted drive's empty mount point is recognised as "drive unavailable", downloads wait (*Waiting for drive*; transfers already in Nicotine+ are paused and resumed) and the drive's tracks keep their records, stay visible and still count as already in the library.
- **Library index in SQLite** (`library_roots`, `library_tracks` tables, added alongside the existing ones). Rescans read tags only for new or changed files; removed files are marked missing (forgotten after 30 days); files moved between folders or drives keep their record; a folder that suddenly looks (almost) empty is flagged *check needed* and nothing is marked removed until a rescan is accepted. Drives are re-checked every 30 s and rescanned when they come back; full rescans every 6 h (setting `rescan_interval_h`).
- **Cross-drive duplicate detection** for playlists and manual search: every check covers all drives, whatever the download destination. ISRC (read from tags and from Apple Music) is a strong signal. Results are *Already in library · SSD/HDD*, *Possible match* (shown with the reason; never downloaded automatically — *Download anyway* or *Mark as in library*), or missing. Manual search shows a *Library* column and asks before downloading a file you already have.
- A recording that is already being searched for or downloaded (another playlist, a manual download) is not started a second time.
- Settings → *Library folders*: add or remove library folders from the app (validated; folders are only ever read).
- API: `GET /api/library/albums`, `GET /api/library/track/<id>`, `POST /api/jobs/<id>/tracks/<track>/action`; library endpoints take `artist`, `album`, `q`, `location`. `API_VERSION` is now 2 (app and bridge must be updated together).

### Changed
- **Version-aware matching.** Titles are split into a base title and version markers. Live, demo, acoustic, remix, radio edit, extended, instrumental, re-recorded, *Taylor's Version* and similar are different recordings and never match each other. Remasters and editions are now kept apart too: a different remaster (or remaster year) or edition is a *Possible match*, not a duplicate. Markers are read only from bracketed / " - " annotations, so a song called "Live Forever" has none. ISRC and duration never override a conflicting marker. Different formats of the same recording (MP3 / FLAC / DSD) still count as the same track.
- Download candidates are checked with the same markers (e.g. the original is never downloaded for a *Taylor's Version* track; a radio edit is not taken for the album version).
- The Library page no longer switches between "My collection" and "SoulSync-Test": it shows everything together, with an Artists / Albums sidebar. The Dashboard shows combined totals and each drive's state and free space.
- The destination folder is created only if its parent exists (a missing parent usually means an unmounted drive).
- `library-cache.json` is no longer used (left in place, untouched).

### Fixed
- "Song (Remastered Version)" no longer counts as a different song from "Song" only because of the word *version*; "Song (Re-Recorded)" is no longer treated as the original.

### Documentation
- `server-authorize-keys.sh --deploy-only` re-adds just the deploy key for updates, leaving the tunnel key line untouched. SERVER_SETUP.md: update procedure uses it and backs up the database first.
- Added `docs/TROUBLESHOOTING.md`: diagnosing and fixing "Online but zero search results" (stale Soulseek server registration; fixed by Disconnect → Connect, no restart). Linked from the README and the architecture notes.

### Fixed
- Desktop launcher failed with `Failed to execute child process "soulsync"` when the graphical session's PATH does not include `~/.local/bin` (e.g. Hyprland started without a login shell). `packaging/install.sh` now writes the wrapper's absolute path into the desktop entry's `Exec` and `TryExec`. Re-run the installer to apply.
- The SSH connection is now closed cleanly when the app is ended by SIGTERM, SIGHUP or SIGINT (logout, shutdown, `kill`, Ctrl+C); before, the SSH master and its control socket could be left running.

## [1.0.0] — release candidate, not yet released

First complete version: deployed to the reference server and connection-tested; awaiting real-world testing before release.

### Added
- **SoulSync Bridge** Nicotine+ 3.3 plugin with a token-protected JSON API on `127.0.0.1:47800`.
  - Manual search (hidden from the Nicotine+ GUI), downloads into a dedicated folder via per-download `folder_path`.
  - Playlist engine: library matching, quality ranking (DSD → hi-res → CD lossless → optional lossy), candidate fallback, permanent blocklist for failed sources, queue/stall timeouts.
  - Post-download verification with ffprobe/ffmpeg: spectral-cliff transcode detection, upsampled and 16-bit-padded hi-res detection; quarantine in playlist mode.
  - Safety: all writes confined to the destination root (realpath checks, marker file), never overwrites, free-space guard (default 5 GB) that pauses and resumes downloads, read-only library index.
  - First start takes the library and destination folders from Nicotine+'s own configuration (read-only).
- **Desktop app** (GTK 4 + libadwaita): Dashboard, Search, Playlist Sync, Downloads, Library, Settings.
  - Apple Music public-playlist parser, with an optional official MusicKit catalog fallback.
  - Connection over a restricted SSH key with no port forwarding: the forced command prints the token or relays to the bridge; one `ControlMaster` connection carries all requests.
  - Token kept in the desktop keyring.
- Deployment tooling: `make-server-script.sh` (generates the key-authorisation script), `deploy.sh` (rrsync-confined deploy), `packaging/install.sh` (per-user install with desktop entry).
- Tests for the plugin (fake Nicotine+ core built from real pynicotine classes), the client, the SSH relay and the API contract; a simulated-network dev bridge and a UI snapshot tool.
- Secret/personal-data check with git hooks, and a CI workflow.
