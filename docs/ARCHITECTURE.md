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
                                                 │      • LibraryIndex (all drives, read-only) │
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
| `ssbridge/jobs.py` | Playlist automation: match the library, search, wait for the review, download from the approved sources. |
| `ssbridge/sources.py` | The sources of a song: ranking, order, and which ones the user approved. |
| `ssbridge/searchhealth.py` | Tells a Soulseek outage from songs nobody shares. |
| `ssbridge/followup.py` | Follow-up reviews for songs of a confirmed playlist that need a new search. |
| `ssbridge/audio.py` | Format classification, quality tiers and candidate matching. |
| `ssbridge/verify.py` | Post-download analysis (see §5). |
| `ssbridge/library.py` | `LibraryIndex`: one read-only index of every library folder on every drive (see §4a), and library matching. |
| `ssbridge/volumes.py` | `VolumeProbe`: which filesystem (UUID, mount point, SSD/HDD) a path is on, from `/proc/self/mountinfo` and `/dev/disk/by-uuid` (no root needed). |
| `ssbridge/textmatch.py` | Title/artist normalisation and the recording-identity parser (base title + version markers). |
| `ssbridge/paths.py` | `SafeRoot`: every write is realpath-checked to be inside the destination root. Validation of library folders. |
| `ssbridge/settings.py` | Bridge settings (own file, validated). |
| `ssbridge/db.py` | SQLite (WAL) tables: downloads, jobs, job_tracks, blocklist, library_roots, library_tracks. |

**Crash safety:** in Nicotine+ 3.3, an exception inside a scheduled or event callback makes Nicotine+ **quit**. Every callback the plugin registers is therefore wrapped in `guard()`, which logs the error to `bridge.log` and swallows it.

### Desktop client (`client/soulsync/`)
- `connection.py` keeps one authenticated SSH master connection (`ControlMaster`; `BatchMode`, `IdentitiesOnly`, `StrictHostKeyChecking=yes`, keepalives, reconnect backoff). It serves a local port on the laptop, and each local connection becomes one `ssh … connect` session over that master. The key's forced command pipes that session to 127.0.0.1:47800 with `nc`. **The key itself has no port forwarding at all** (see SERVER_SETUP.md for why and how this was tested). Pairing runs `ssh … token`, and the token is stored in gnome-keyring.
- `api.py` is a thin JSON client for every bridge route. Errors carry a `kind`: `http` (the server answered), `timeout` (no answer in time; the server may still finish) or `connection` (the connection broke). Library checks go in batches of 200; actions that run on Nicotine+'s main thread wait 45 s, longer than the bridge's own 30 s limit.
- **Connection resilience.** One thread, the supervisor, opens, checks and closes the tunnel; everything else (`request_failed()`, `reconnect()` for changed settings, `stop()` when the app closes, which waits at most 5 s) only leaves it a request, and requests that arrive together are answered once. A failed request never rebuilds the tunnel by itself: the supervisor pings the bridge with a fresh 8 s request (twice) and reconnects only if that fails. Failures of an earlier connection, or while reconnecting, are ignored. If the ping fails only because every SSH session is in use (requests are queued), the connection counts as busy, not broken; a really dead network ends the SSH master through its keepalives within about 45 s, and the connection loop reconnects then. The relay runs at most 8 SSH sessions at once (sshd allows 10 per connection by default); more requests wait for a free one, and a request the app gives up on while it waits is never sent. When the app stops waiting for a request, that request's SSH session ends within 3 s instead of staying open until the server answers.
- `applemusic.py` reads the playlist data that public pages embed (`serialized-server-data`, with an `ld+json` fallback). If you give it your own Apple MusicKit developer token, it uses the official catalog API for complete track lists.
- `pages/*` holds one page per section. `widgets.DataTable` is a virtualised, sortable, filterable `Gtk.ColumnView`.

**Live updates use polling, not Server-Sent Events.** The visible page refreshes once per second; hidden pages don't poll. This is simpler and copes better with tunnel reconnects, and the data per poll is small.

## 4. Safety rules (enforced in code, covered by tests)

1. **All writes are confined to the destination root**, which defaults to `<Nicotine+ download folder>/SoulSync-Test`. Every path is resolved with `realpath` and checked before any mkdir, move or delete, so symlinks and `..` can't escape it.
2. The destination root must be a new or empty folder, or one SoulSync created (it contains `.soulsync-root`). It can never *be* or *contain* the library root. Changing it in Settings runs the same validation.
3. Library scanning is **read-only**: `scandir` plus tag reads. It never crosses into another filesystem, never follows symlinks and visits each directory once.
4. Files are never overwritten. Moves use `link()` and then `unlink()`, which fails on an existing name, and a collision gets ` (2)`, ` (3)` and so on.
5. Downloads never go into existing artist or album folders, only into `SoulSync-Test/Artist/Album/`.
6. **Free-space guard:** a download starts only if free space minus space reserved for active downloads, minus the file size, stays ≥ the minimum (default 5 GB). Both the destination filesystem and Nicotine+'s incomplete folder are checked. If space drops, active SoulSync downloads are paused, and they resume when space is back. Nothing is ever deleted to make room.
7. **Drive identity:** the destination is tied to the filesystem it was configured on (`dest_volume`, a UUID). If that drive is missing — including the case where an unmounted drive leaves an empty mount-point directory on the system disk — nothing is created or written, and downloads wait (`waiting_drive`). The destination root is only created with `mkdir` (never `makedirs`), so a missing parent is never recreated on the wrong disk.
8. The plugin never writes Nicotine+'s configuration. It only *reads* the download and shared folders from it on first start. Its own settings, database, token and log live in `~/.local/share/soulsync/` of the Nicotine+ account.
9. Downloads that already exist in Nicotine+ outside SoulSync are never adopted or altered.

## 4a. Unified library

**Folders and drives.** `library_roots` (settings) lists any number of folders; the destination is indexed too. Each folder gets a `library_roots` row with the volume identity it was first seen on (`uuid:<filesystem UUID>`), a state (`online`, `offline`, `suspect`, `error`) and counts. Drive labels are `SSD`/`HDD` from `/sys/dev/block/…/queue/rotational` (overridable with `volume_labels`). Folders may be nested (e.g. the destination inside a music folder): every file belongs to the deepest folder only, so nothing is indexed twice. A `.soulsync-root` marker makes the folder the base for SoulSync's `Artist/Album` layout.

**Scanning.** `os.scandir` within one filesystem; unchanged files (same size and mtime) reuse their row without reading tags. A first scan of ~1,400 files takes a few seconds, rescans well under that. Scans run in a background thread, at start, after settings changes, every `rescan_interval_h` hours (default 6), when a drive comes back, and on *Rescan*. Records live in SQLite (`library_tracks`, absolute path unique), so the library is available instantly after a restart.

**Unavailable drives.** Every 30 s each folder's drive identity is checked. A folder on a drive that is missing or different is `offline`: it isn't scanned, its records stay (shown as unavailable, still used for duplicate checks), and nothing is marked removed. A scan that finds no files, or under half of the previous count (≥10), marks the folder `suspect` and leaves every record alone until the user accepts a rescan. Files gone in a normal scan become `missing` and are forgotten after 30 days; a file found under a new path with the same size and identity keeps its record.

**Matching** (`LibraryIndex.match`, used by playlist jobs, the playlist pre-check, manual search annotations and `POST /api/library/match`). Each title is parsed into a base title and version markers taken only from bracketed or " - " annotations:
- *strong* markers name a different recording: live, demo, acoustic, remix/mix, radio edit, extended, instrumental, a cappella, re-recorded, Taylor's Version, sped up, slowed, …;
- *soft* markers name another master or release: remaster (with year), edition (deluxe, anniversary…), mono, stereo.

Result is `existing`, `possible` or `missing`:

| Situation | Result |
|---|---|
| Same artist + base title, same markers, duration within tolerance (or unknown); or same ISRC with same markers | existing |
| Strong markers differ | missing — except same ISRC → possible (metadata disagrees, user decides) |
| Soft markers differ, different ISRC, or duration out of tolerance | possible |
| Artist differs but exact title and duration within 1.5 s | possible |

**Speed.** Candidates come from the exact base title and the ISRC. Only when neither finds anything are titles compared fuzzily (similarity ≥ 0.88), and then not with every library title: `textmatch.TitleIndex` (built with the index) returns the titles that *can* reach the threshold — those sharing enough words, or enough character pairs for their lengths — and only those are compared with the same `similarity()`. The proof that nothing is missed is in the class docstring; tests compare every result with the exhaustive comparison on a realistic two-drive library. About 0.5 ms per track for a ~1,500-track library (laptop). Matching reads a consistent snapshot of the index and holds no lock while it works, so a long check on an API thread never blocks Nicotine+'s main thread.

Formats are ignored (a FLAC and an MP3 of one recording are the same track). Records on unavailable drives still count. *Possible* tracks are never downloaded automatically: the user chooses *Mark as in library* (`have`) or asks for a source (`download`, which skips the library check for that track): *Download anyway* in a review, *Find a source to review* once the playlist is confirmed. A recording that is already being searched for or downloaded by another job or a manual download is not started twice.

**Download candidates** use the same markers: a file whose name carries a strong marker the wanted track lacks (or lacks one it has, unless the folder names supply it) is rejected; a differing remaster/edition is ranked lower.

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

## 5a. Apple Music import

`client/soulsync/applemusic.py`. With the user's developer token (keyring), the playlist is read from the Apple Music API: playlist attributes, then `tracks?limit=100&offset=N` until `meta.total` is reached or Apple gives no `next` and no total says otherwise; each page gets three attempts for transient errors (timeouts, interrupted reads, 429 with `Retry-After`, 5xx). Without a token, or if Apple rejects it, the public page is parsed (`serialized-server-data`): at most 300 tracks, and its `nextIntent` (`PlaylistPaginationIntent`) is the only sign that there are more — the page's `trackCount` then equals the number embedded, so the total is unknown.

Every result has an `import` report: `source`, `complete`, `reported_total` (or `at_least` when unknown), `retrieved`, `duplicates`, `unavailable` (entries without song data), `not_returned` (reported but never returned, counted only after all pages loaded), `failed_pages`, `next_offset` (resume point), `message`, `note`. `complete` is true only when every page loaded and every reported entry is accounted for. Duplicates: same Apple ID (`same_entry`) or same ISRC under another ID (`same_recording`); flagged with `duplicate_of`, not removed.

The report travels with the job (`meta.import`, reduced to known fields; a report that doesn't say `complete` is treated as incomplete). Jobs created without a report (older apps, manual API use) are not restricted.

## 6. Playlist jobs: review, then download

Every playlist job starts with a **pre-download review**; there is no mode without one.

**Approved sources.** `confirm` stores each song's listed sources (the chosen one and its fallbacks, at most `max_candidates`) as `meta.approved`. `sources.next_approved()`, called just before each download, picks the next source that is on this list and not blocklisted; there is no other way to start a playlist download. A confirmed job never searches: when no approved source is left the song is `failed`. Only a *failed* or *rejected* download leads to the next source. A download the user cancels (in the app or in Nicotine+) makes the song `cancelled`; its source isn't blocklisted, and *Retry failed* starts it again. A song that needs a new search moves to a follow-up review: *Check remaining songs*, *Find a source to review*, and *Retry failed* for songs without a usable approved source. So does a song confirmed by an older bridge, which recorded no list. In a song's candidate list (`GET …/candidates`), `order` is 0 for the chosen source, 1, 2, … for the fallbacks and `null` for sources that won't be used.

Job status: `analyzing → review → (confirm) running → completed`, or `cancelled` from any of them. While *analyzing*, tracks go through the normal matching, searching and ranking (same code, same one-search-at-a-time pacing) but a *ready* track is never started. When no track is left to analyse the job is *review*.

**Candidates.** Ranking keeps the best `max_candidates` (as always) plus the best two of every other quality level (`pool`), so a quality limit chosen in review has sources without searching again. The candidates the download engine tries, in order, are derived from the pool: only those at or below the job's quality limit, the user's pick first, the rest in ranking order.

**Sizes** (`plan()` → `GET /api/jobs/<id>/review`). A candidate's size is *exact* when the source reported it (the file Nicotine+ will fetch); otherwise it is estimated from the length (the source's, else Apple's) and the format (PCM rate × depth × channels × 0.6 for FLAC/ALAC, ×1 for WAV/AIFF; DSD rate × 2 bits; lossy bitrate). `total` uses each track's chosen source; `max_total` uses each track's largest fallback.

**Confirm** (`POST /api/jobs/<id>/confirm`, on the Nicotine+ main thread): every *ready* track is matched against the library again (tracks that arrived meanwhile are not downloaded; the check runs on the API thread, so the main thread only stores the result); tracks without a source under the quality limit become *not found*; then `DownloadManager.plan_space(max_total, in_flight)` must pass, otherwise HTTP 409 with the reason and nothing changes. It reads free space fresh: destination free − space still owed to running downloads − `max_total` ≥ the reserve; if Nicotine+'s incomplete folder is on another filesystem, its free space must also hold the largest files that download at the same time (`max_parallel_downloads`). The per-file guard (§4.6) stays in force afterwards.

**Incomplete imports.** `confirm` refuses (409) when `meta.import.complete` is false unless the request carries `accept_incomplete: true` (the app sends it only after the user ticked the acknowledgement; it is recorded as `meta.accepted_incomplete_import`). `POST /api/jobs/<id>/tracks` adds tracks to a job under review — the app sends the whole re-imported playlist; entries already present are recognised by Apple ID (or title and artists), counting repeats — and puts the job back into *analyzing*.

**Payload size.** `plan()` returns per track only the chosen source and `pool_size`; the candidate list of one track comes from `GET /api/jobs/<id>/tracks/<track>/candidates`. For 1,455 tracks with 13 candidates each that is ~0.8 MB instead of ~6 MB per refresh.

**Cancelling** during analysis or review stops the running search and marks the tracks cancelled; no download record exists before confirmation, so nothing can be left behind. Cancel is idempotent: every call stops the job's searches (late results are dropped) and transfers, and answers with `cancel`: `{downloading, complete}`, taken in the same step on the main thread. The app (`jobcontrol.confirm_cancel`) reports a cancel only when `complete` is true and otherwise asks again — after a timeout, a lost reply, a 503 from a busy main thread or a reconnect — for up to 2 minutes in total, then says the cancel is not confirmed. An answer without the report is never treated as a confirmation. A file being verified or moved (*processing*) can't be interrupted; the report counts it until it is done. *Retry failed* on a cancelled job starts a new analysis, which is reviewed and confirmed again. A track waiting in review does not count as "in flight" for other playlists; that is what the re-match on confirm is for.

## 7. Failure handling (playlist mode)

Track states: `pending → existing (already in the library) | possible (user decides) | missing → searching → ready (→ waits for confirmation in review) → downloading → done | next candidate | not found | not checked | failed | cancelled | skipped`. Downloads add `waiting_space` and `waiting_drive`.
- A candidate fails on any of these: a Nicotine+ error status; staying queued longer than the timeout (default 10 min); stalling (default 3 min); the user going offline; failed verification; a duration mismatch.
- A failed `(user, file)` is blocklisted permanently and never retried. A user with three or more failures is deprioritised. At most 2 candidates per user.
- Up to `max_candidates` (default 5) are tried per track. Automated searches run one at a time, spaced 6 s apart, to respect Soulseek's rate limits.
- **Searches that receive nothing.** One `SearchHealth` (`ssbridge/searchhealth.py`) for the whole Soulseek connection counts searches in a row that received no response at all. Any response resets the count, also one that SoulSync filters out or one to a manual search. *Not found* means that Soulseek works and nobody shares the song; *not checked* means that Soulseek delivered nothing, so nobody knows.
  - A song whose search got nothing is `not_checked` until the next searches decide: `not_found` once anything arrives, or if the analysis ends with fewer than 3 empty searches in a row.
  - 3 in a row are an outage: every song of the run becomes `not_checked` (also in a playlist already waiting for review) and searching pauses for 1, 2, 5, then 10 minutes. After each pause one search probes the connection: a query that got a response before, if there is one, otherwise the next song.
  - If results arrive again, the songs of the run are searched once more. If the probe after the last pause is empty too, all songs still to be searched become `not_checked` and the analysis finishes. Found songs and library matches are never changed.
  - *Check remaining songs* (job action `check_remaining`) searches only for the `not_checked` songs of a review, each from its first query. Once the playlist is confirmed, the same action moves these songs, in one database transaction, to a follow-up review (`ssbridge/followup.py`): a normal review job with `meta.follow_up_of`, the same quality limit and the original playlist positions. The playlist's open follow-up review is reused if there is one. The reply carries its id as `follow_up`. The action is separate from *Search again* (`retry_failed`), which is for `not_found` and `failed` songs.
  - The count is not stored. After a restart, an unfinished analysis searches its undecided songs again. Cancelled playlists are never changed.
- **Engine tick** (every second, on Nicotine+'s main thread): reads only track states (`db.job_track_states`, no candidate lists), loads full rows for the few tracks it works on, and checks new tracks against the library for at most 50 ms per tick.
- Job state is in SQLite, so after a Nicotine+ restart the job continues where it stopped.

## 8. Known limitations

- **Nicotine+ (and so the bridge) only runs while its desktop session is alive**, for example an xrdp login. After a reboot with no login, neither Nicotine+ nor SoulSync runs.
- Apple Music public pages may embed only the first ~100 tracks of very long playlists. The app warns about this, and an official MusicKit developer token (Settings → Apple Music) fetches the whole list. Personal `pl.u-` playlists can only be read from the page.
- Soulseek availability changes from minute to minute. "Not found" often succeeds on a retry later.
- The bridge reports Soulseek as online from Nicotine+'s own login state. It can't tell *why* searches return nothing (for example a stale server-side registration while Nicotine+ shows Online); it notices runs of searches that receive nothing at all, pauses, and avoids marking songs not found (§7). See [TROUBLESHOOTING.md](TROUBLESHOOTING.md).
- Duplicate detection relies on tags (or `Artist/Album/Track` folder names when tags are missing). Untagged files with unusual names may not be recognised; such tracks show as missing or *Possible match* rather than being silently skipped.
- Tag data from peers is unreliable. Playlist downloads are named from Apple's metadata; manual downloads from the file's tags, falling back to the remote folder names.

## 9. Development and tests

- `tests/server` covers the plugin against a fake Nicotine+ core built from the real `pynicotine` 3.3.10 classes: path safety, the space guard, no-overwrite, search → download → organise, playlist jobs with transcode rejection and fallback, and timeouts. `test_search_outage.py` covers outages, *not checked* songs and follow-up reviews, `test_approved_sources.py` that only confirmed sources are downloaded. `test_review.py` covers the pre-download review (no download before confirmation, sizes, choices, quality limits, the reserve check on confirm, cancelling, restarts). `test_library.py`, `test_matching.py` and `test_unified_service.py` cover the multi-drive index with simulated drives (`drives.FakeProbe`): unplugging and replugging, suspect folders, nested folders, moved files, version-aware matching and the waiting-for-drive path.
- `tests/client` covers Apple Music parsing, formatting and the SSH stdio relay, plus an API contract test that runs the real client against the real bridge. `test_connection_supervisor.py` covers the tunnel's supervisor, `test_start_outcome.py` lost replies to *Download*. `test_connection_resilience.py` covers timeouts versus broken connections, concurrent requests, abandoned sessions, the health check and confirmed cancelling.
- `tests/server/realistic.py` generates a realistic library (~1,500 tracks on an SSD and an HDD, cross-drive copies, same titles by other artists, version annotations, non-Latin titles) and playlists of any size. `test_match_performance.py` checks that fast matching returns exactly what comparing with every title returns, the matching rules on 1,455 tracks, and speed. `test_resilience.py` covers cancelling during library matching, during searching, with a transfer running, while another request is slow, across a dropped connection and reconnect, and while the bridge API restarts; Nicotine+ main-thread responsiveness; and runs of empty searches. `scripts/bench_match.py` measures matching speed.
- `scripts/dev_bridge.py` runs the bridge with a simulated Soulseek network and two simulated drives (fake peers, slow queues, stalls, a transcoder) for UI work without touching a real Soulseek account. `scripts/snapshot_ui.py` renders every page to PNG.
- `scripts/rehearse.py` starts that bridge with shortened waiting times (`--fast`) and drives it through the API, including a Soulseek outage (`SIGUSR2` switches it on and off). It reports each check, the peak memory and how long the simulated Nicotine+ main thread was busy. It never contacts Soulseek and doesn't use an installed bridge.
- Workflow, branching, releases and the secret check are described in [DEVELOPMENT.md](DEVELOPMENT.md).
