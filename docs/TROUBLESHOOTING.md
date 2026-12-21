# Troubleshooting

Problems seen with real deployments, how they were diagnosed, and what fixed them. Every check here is read-only unless it says otherwise.

## Searches return nothing although Nicotine+ shows "Online"

### Symptoms

All of these appear together:

- Global searches return **zero results**, in SoulSync and in Nicotine+ itself, even for very common terms.
- Downloads stay **Queued**, or end as *File not shared*. Nothing starts transferring.
- Upload and download speeds in the Nicotine+ status bar stay at **0 B/s**.
- Users' shares you browsed earlier still display, but those tabs show the listing received when they were opened, not a fresh one.
- The status bar still says **Online**, and SoulSync's dashboard shows Soulseek online.

The common thread: everything **your client starts** works (logging in, sending searches, opening connections to other users), but nothing **another user starts** reaches you. Search results, a queued download starting, and someone downloading from you all depend on the other user contacting you.

### What SoulSync does

When three searches in a row receive nothing at all, SoulSync assumes Soulseek isn't delivering results rather than that the songs are unavailable. Searching pauses (1, 2, 5, then 10 minutes), with one test search after each pause, and the playlist review says: *The last N Soulseek searches returned no results at all…*. As soon as anything arrives, searching continues and the affected songs are searched again. If the test search after the last pause is empty too, the analysis stops and the remaining songs are marked *Not checked*, not *Not found*. Songs that were already found stay ready to download.

### Diagnosis

1. **Rule out SoulSync.** In SoulSync, a search with no results also shows zero *dropped* results (video, non-audio, filtered). If the same search is empty in Nicotine+'s own Search tab, the problem is not in the bridge. The bridge only reads result messages that Nicotine+ has already received.
2. **Ask the server how it lists you.** Open a private chat with your own username and type `/ip <your username>`. This is a built-in Nicotine+ command, so nothing is sent as a chat message. Nicotine+ asks the Soulseek server for your address, the same lookup other users make before contacting you.
   - `IP address of user …: <your public IP>, port <your listening port>`: the server's record is fine.
   - `Cannot retrieve the IP of user …, since this user is offline`: the server returned `0.0.0.0`, meaning it tells other users you are offline. In Nicotine+ 3.3.10 that message is printed only for a `0.0.0.0` reply. The client code expects a real address when you look up your own name.
3. **Optional: watch the connection log.** Right-click the Log pane → *Log Categories*, tick **[Debug] Connections** and **[Debug] Messages**, run one search, wait 30–40 seconds, then untick both again. That restores the previous setting.
   - A healthy client logs `Received indirect connection request … from user …` and/or `Incoming connection from address …`, followed by `IN: <P - FileSearchResponse>`.
   - In this failure, none of those lines appear, while lines about your client sending its own results to other people (`Sending message of type … FileSearchResponse to user …`) continue normally.
   - The log contains other users' names and IP addresses. Treat it as private.
4. **Rule out the connection cap.** The number next to the network icon in the Nicotine+ status bar is its internal socket count. Nicotine+ 3.3.10 behaves badly near its cap of 3072 (fixed in 3.3.11). A small number rules this out.

### Cause

**Hypothesis, supported by the fix:** after a very long-lived server session (in the observed case about eight weeks without a reconnect), the Soulseek server's record of the account went stale. It reported the account as offline (`0.0.0.0`) to other users while the client's own connection kept working. Other clients stop as soon as the server says a user is offline: they don't connect directly, and they don't ask the server to relay a connection.

It hits hardest when the listening port is **closed** (no port forwarding and no working UPnP). Then every connection from another user has to come through the server's relay, and the relay depends on the server listing you correctly. Why the server lost the record isn't known; a fresh login cleared it.

### Check first, without searching

`/ip <your username>` (step 2 above) sends no search and changes nothing. It is the quickest way to tell this problem apart from songs that are simply not shared at the moment.

### Fix: reconnect to the server (no restart)

1. **Recommended:** in the Downloads tab, select all → **Pause**. After a reconnect, Nicotine+ automatically retries every download marked *User logged off*. That includes queued items and ones that ended as *File not shared*. Paused downloads are left alone.
2. Nicotine+ main menu → **Disconnect**. Wait until the status bar shows Offline.
3. Main menu → **Connect**.

What this does in Nicotine+ 3.3.10:

- It closes the session with the Soulseek server and every peer connection, then logs in again with the saved credentials. The configuration is not changed.
- It re-opens the listening port and re-registers it with the server (`SetWaitPort`). The public IP shown in Preferences → Network is refreshed from the new login.
- Uploads in progress end as *User logged off*; other users re-request them. Chat rooms are rejoined, and private messages received while offline are delivered after login.
- The UPnP warning (*No UPnP devices found*) appears again if UPnP is unavailable. It is harmless.
- **SoulSync Bridge is unaffected.** The plugin stays loaded, its API keeps running, and its token and settings are untouched. The desktop app briefly shows Soulseek as offline. A bridge search running at that moment is lost.

### Verify

- `/ip <your username>` now returns your public IP and listening port.
- A global search for a common term returns results within about 30 seconds, in Nicotine+ and in SoulSync.
- The paused downloads are still paused. Resume them yourself when you want them.

### Ruled out in the observed case

- **SoulSync Bridge:** its only hook reads incoming result messages. It does not change outgoing searches, filters or Nicotine+ settings, and the native Nicotine+ search failed the same way.
- **Search filters, ignored users, excluded phrases:** these act on results that arrive, and none arrived.
- **The server connection itself:** traffic kept flowing both ways, and other users' searches kept reaching the client.
- **Outbound network, firewall, connection tracking:** outbound TCP to arbitrary ports worked, and connections the client opened succeeded.
- **The Nicotine+ 3.3.10 socket-cap bug:** the status-bar count was about 5.
- **The distributed-network fixes in Nicotine+ 3.3.11:** they concern relaying *other people's* searches, not receiving your own results.

### Prevention

- If searches suddenly come back empty after weeks of uptime, run the `/ip` check first. A Disconnect → Connect is quick and leaves the configuration untouched.
- Opening the listening port on the router lets other users connect directly. That makes the client less dependent on the server's relay, but it is a router change and is up to the server's owner.

## A library drive shows "unavailable" or downloads say "Waiting for drive"

### Symptoms

- The Library page shows a banner such as *HDD: Folder not found (drive not mounted?)*, and that drive's tracks are marked *(offline)*.
- Downloads to that drive are *Waiting for drive*.

### What SoulSync does

Nothing is lost or written. Tracks on the drive stay in the library and still count as *Already in library*. Downloads wait, and any transfer already in Nicotine+ is paused. SoulSync checks again every 30 s. When the drive is back, it resumes the downloads and rescans the drive.

SoulSync recognises a drive by its filesystem UUID, not by its folder name. When a drive isn't mounted, its mount point is just an empty folder on the system disk. SoulSync treats that as "drive unavailable" and never writes into it.

### Diagnose (read-only, on the server)

```sh
findmnt <mount point>             # nothing printed = not mounted
lsblk -f                          # is the disk detected? which UUID?
grep <mount point> /etc/fstab     # how it is meant to be mounted
```

### Fix

Mount the drive the way it is normally mounted, for example `sudo mount <mount point>` if it is in fstab. This is a system change; SoulSync never mounts anything. If the disk isn't detected at all, check its cable and power.

### "Check needed" (suspect folder)

If a scan suddenly finds no files, or less than half of the previous count, the folder is marked *check needed*, and no track is marked as removed. Common causes are a drive that was mounted only partly, wrong permissions, or a folder that was renamed. Fix the cause, then press *Rescan* (top right of the Library). If the files really were removed on purpose, press *Accept…* in the banner and confirm; only then are the tracks marked as removed.

### A drive was replaced or reformatted

A new filesystem has a new UUID, so SoulSync reports the folder as being "on a different drive than expected". Remove the folder in *Settings → Library folders* and add it again. If it is the download folder, set it again in Settings. SoulSync then records the new drive.

## "Request timed out" or "Connection problem" in the app

- **Request timed out**: the server did not answer one request in time. The connection is usually fine, and the server may still finish the request (for example a *Download* or *Cancel*). The app checks the connection in the background with a short ping and keeps it if the ping answers. Other requests are not affected.
- **Connection problem**: the connection broke during a request. The app checks the connection; only if the bridge does not answer is the SSH connection rebuilt ("Connection to the server lost — reconnecting…" in the status bar).
- **Cancel** is shown as done only after the server confirms that nothing of the playlist is searching or downloading. If the connection is interrupted, the app keeps asking (up to 2 minutes, also across a reconnect). *Cancel not confirmed* means exactly that: the playlist may still be running on the server. Open the playlist's job and cancel again once connected.

The bridge log (`~/.local/share/soulsync/bridge.log` on the server, or Settings → *View log* in the app) records requests that took 5 s or more, and requests the app had stopped waiting for, one line each.
