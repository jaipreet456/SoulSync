# Importing Apple Music playlists completely

## Why long playlists need a developer token

SoulSync can read a public Apple Music playlist in two ways:

| | Public web page (no setup) | Apple Music API (developer token) |
|---|---|---|
| Tracks | **only the first 300** | all of them, 100 per request |
| Total known | no — the page says "300 songs" even when there are more | yes (`meta.total`) |
| ISRC codes | no | yes (better duplicate detection and library matching) |
| Needs | nothing | an Apple Developer Program membership |

Apple's public playlist page embeds at most 300 tracks. For a longer playlist it points to the next page of
the official Apple Music API (`/v1/catalog/<country>/playlists/<id>/tracks?offset=300`), which only answers
requests carrying a developer token. Apple's own web player uses a token embedded in its page; SoulSync does
**not** take that token — it uses only a token you create for yourself.

Without a token, SoulSync still imports the first 300 tracks, but it marks the import **incomplete** ("300
tracks imported; the playlist has at least 301"), asks before analysing it, and the review blocks *Download*
until you either retrieve the rest or explicitly accept an incomplete playlist.

## Status

- **Without a token** (the default): tested, including against a real 1,455-track public playlist — SoulSync
  imports the first 300 tracks and reports *Incomplete: 300 tracks imported; the playlist has at least 301*.
  This is a supported way to use SoulSync; a token is optional.
- **With a token:** implemented and covered by automated tests against a simulated Apple Music API, but
  **not yet verified against Apple itself**. It counts as verified only after the real-world test at the end
  of this page has passed.

## Is a token worth it? (deciding on the membership)

- Cost: the Apple Developer Program is a paid yearly membership (US$99 per year; local pricing may differ).
  SoulSync needs nothing else from it than one MusicKit key.
- What you get: complete imports of playlists longer than 300 tracks, with ISRC codes (more reliable
  duplicate detection and library matching).
- Without it: playlists up to 300 tracks import completely; longer ones import their first 300 tracks,
  clearly marked incomplete. You can still analyse and — after explicitly accepting it — download those.
  Splitting a long playlist into playlists of at most 300 tracks in Apple Music also gives complete imports.

## What you need

1. A paid **Apple Developer Program** membership (developer.apple.com/programs).
2. A **MusicKit key**, created once in your developer account:
   1. *Certificates, Identifiers & Profiles → Identifiers → +* → **Media IDs** → describe it (e.g. "SoulSync")
      and enable **MusicKit**.
   2. *Keys → +* → name it, enable **Media Services (MusicKit, ShazamKit, Apple Music Feed)** → *Configure* →
      choose the Media ID from step 1 → *Continue* → *Register*.
   3. **Download** the key file `AuthKey_<KEYID>.p8` (Apple lets you download it only once) and note the
      **Key ID**.
3. Your **Team ID** (*Membership details* in your developer account).

Keep the `.p8` file private, like a password: anyone with it can create tokens for your account. Keep it
outside the SoulSync folder (e.g. in `~/.private/`, readable only by you: `chmod 600`). As a safety net the
repository ignores `*.p8` and `AuthKey_*` files, and `scripts/check-secrets.sh` refuses to commit them or
anything that looks like a token.

**Where the token lives:** only in your desktop keyring (the same place as the bridge token). SoulSync
sends it only to `api.music.apple.com`, in the request header; it never writes it to `config.json`, logs,
error messages or the server, and Settings shows only whether it is set and when it expires.

## Create the token and give it to SoulSync

On the laptop, in the SoulSync folder:

```sh
scripts/apple-music-token.py --team-id TEAMID1234 --key-id KEYID12345 --key ~/path/to/AuthKey_KEYID12345.p8
```

The script signs a token with `openssl` (ES256) valid for 180 days and stores it in your keyring, where the
app reads it. Nothing is printed, nothing is written to disk, and the `.p8` file is only read. Reopen
*Settings → Apple Music*: *Developer token* shows "Set, valid until …".

Alternatively paste a token you created yourself into *Settings → Apple Music → Paste a new developer token*.
SoulSync checks that it looks like an Apple developer token and has not expired, and stores it in the keyring
— never in `config.json`, never on the server. *Remove* deletes it.

When the token expires, Settings says so; run the script again. If Apple rejects the token while importing,
SoulSync falls back to the public page and says why.

## How an import is reported

Every import ends with one of:

- **Complete: all 1455 tracks imported** — Apple reported 1455 and every entry was read.
- **Incomplete: 300 tracks imported; the playlist has at least 301** — the public page without token.
- **Incomplete: 700 of 1455 tracks imported (1 page failed to load)** — a page kept failing after three
  attempts (timeouts, interrupted connections, HTTP 429/5xx are retried with a pause). *Try again* continues
  from the failed page.
- **Incomplete: 1400 of 1455 tracks imported (55 not returned by Apple)** — Apple reported more tracks than
  it returned.

Details in brackets also list **duplicate entries** and entries **unavailable on Apple Music** (listed by
Apple without any song data; they count as accounted for).

**Duplicates** are flagged, never removed: the same Apple Music entry added twice (same Apple ID), or the
same recording from another release (same ISRC). They are not ticked for syncing by default and show
"Duplicate of #n"; you can tick them. Tracks are never treated as duplicates because of their title alone, so
live, remix, remastered or re-recorded versions stay separate.

## In the review

The review shows the import result above the track breakdown. While the import is incomplete:

- **Retrieve missing tracks** imports the playlist again (with your token, if set) and adds every track the
  review doesn't have yet; they are analysed (searched) before you can download, and the totals and storage
  estimate include them.
- **Download** stays disabled until you tick *I understand the playlist is incomplete…*. The confirmation
  repeats it, and the server refuses (HTTP 409) a confirmation that does not explicitly accept an incomplete
  playlist.

## Real-world verification (once you have a token)

The token path counts as verified only when, with your real long playlist:

1. *Settings → Apple Music* shows the token as set, with its expiry date.
2. Loading the playlist under *New Sync* reports **Complete: all N tracks imported**, where N is the number
   of songs Apple Music itself shows for the playlist (e.g. in the Music app), and the track list ends at #N.
3. The import read every page: ⌈N/100⌉ API pages (15 for 1,455 tracks), none failed, `next_offset` empty,
   nothing *not returned* — and if Apple lists entries without song data, they appear as *unavailable*, so
   *retrieved + unavailable = N*.
4. Spot checks: the first track, the tracks around #300/#301 (where the public page stops) and the last track
   match Apple Music, with ISRC codes present.
5. Duplicates reported match the repeats in the playlist (the public page alone already shows 7 among the
   first 300 of the playlist this was developed with).

Loading a playlist only reads Apple Music. Nothing is searched on Soulseek and nothing is downloaded until
you press *Analyze* and later confirm *Download*.
