# Changelog

All notable changes to SoulSync are recorded here. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses [semantic versioning](https://semver.org/).

## [Unreleased]

### Documentation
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
