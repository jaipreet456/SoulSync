"""Text normalisation and fuzzy matching for titles, artists and file paths.

Handles Latin and non-Latin scripts (e.g. Devanagari/Urdu titles): accents
are folded only for Latin letters so other scripts keep their vowel signs.
"""

import difflib
import re
import unicodedata

# Words that identify a different *version* of a song.  A candidate containing
# one of these is only acceptable if the wanted title contains it too.
VERSION_WORDS = {
    "live", "remix", "rmx", "acoustic", "instrumental", "inst", "karaoke", "cover", "demo",
    "nightcore", "sped", "slowed", "reverb", "8d", "extended", "acapella", "cappella",
    "tribute", "unplugged", "orchestral", "piano", "lofi", "mashup", "bootleg", "edit",
    "reprise", "rehearsal", "session", "version", "mix", "dub", "vip", "flip",
}

# Annotations that do *not* change which recording it is (for matching purposes)
_NOISE_BRACKET_RE = re.compile(
    r"[\(\[\{][^\)\]\}]*\b(feat|ft|featuring|with|remaster(ed)?|explicit|clean|mono|stereo|deluxe|bonus|"
    r"album version|single version|original mix|radio edit|from|prod|official)\b[^\)\]\}]*[\)\]\}]",
    re.IGNORECASE,
)
_NOISE_DASH_RE = re.compile(
    r"\s+-\s+((\d{4}\s+)?remaster(ed)?(\s+\d{4})?(\s+version)?|explicit|mono|stereo|"
    r"(album|single)\s+version|from\s+.*)\s*$",
    re.IGNORECASE,
)
_FEAT_RE = re.compile(r"\s+(feat\.?|ft\.?|featuring)\s+.*$", re.IGNORECASE)
_ALBUM_SUFFIX_RE = re.compile(r"\s+-\s+(single|ep)\s*$", re.IGNORECASE)

_TRACKNUM_RE = re.compile(r"^\s*(?:(?:cd|disc)\s*\d+\s*[-_.]?\s*)?(\d{1,3})(?:\s*[-_.)]\s*|\s+)(?=\S)", re.IGNORECASE)
_YEAR_RE = re.compile(r"[\(\[]\s*(19|20)\d{2}\s*[\)\]]")
_TAG_BRACKET_RE = re.compile(
    r"[\(\[\{][^\)\]\}]*\b(flac|mp3|320|v0|web|cd|vinyl|24bit|16bit|24-|16-|khz|hi-?res|lossless|dsd|sacd|"
    r"wav|alac|aiff|deluxe|remaster(ed)?|\d{2,3}(\.\d)?\s?k?hz)\b[^\)\]\}]*[\)\]\}]",
    re.IGNORECASE,
)


def fold(text):
    """Lower-case, NFKD-normalise and strip accents from Latin letters only."""
    text = unicodedata.normalize("NFKD", str(text or "")).lower()
    out = []

    for char in text:
        if unicodedata.category(char) == "Mn" and out and out[-1] < "ɐ":
            continue  # accent on a Latin letter
        out.append(char)

    folded = "".join(out)
    return folded.replace("&", " and ").replace("’", "'").replace("‘", "'")


def tokens(text):
    """Split folded *text* into word tokens (letters/digits/combining marks)."""
    words = []
    current = []

    for char in fold(text).replace("'", ""):
        category = unicodedata.category(char)
        if category[0] in ("L", "N", "M"):
            current.append(char)
        elif current:
            words.append("".join(current))
            current = []

    if current:
        words.append("".join(current))

    return words


def clean_title(title):
    """Remove annotations that don't identify a different recording."""
    title = str(title or "")
    previous = None

    while previous != title:
        previous = title
        title = _NOISE_BRACKET_RE.sub("", title)
        title = _NOISE_DASH_RE.sub("", title)

    title = _FEAT_RE.sub("", title)
    return re.sub(r"\s+", " ", title).strip() or str(previous or "").strip()


def clean_album(album):
    album = _ALBUM_SUFFIX_RE.sub("", str(album or "")).strip()
    return clean_title(album) if album else album


def norm(text):
    return " ".join(tokens(text))


def version_words(text):
    return {word for word in tokens(text) if word in VERSION_WORDS}


def similarity(text_a, text_b):
    """0..1 similarity between two strings (token-set and sequence based)."""
    norm_a, norm_b = norm(text_a), norm(text_b)

    if not norm_a or not norm_b:
        return 0.0
    if norm_a == norm_b:
        return 1.0

    set_a, set_b = set(norm_a.split()), set(norm_b.split())
    jaccard = len(set_a & set_b) / len(set_a | set_b)
    sequence = difflib.SequenceMatcher(None, norm_a, norm_b).ratio()
    return max(jaccard, sequence)


def token_coverage(needle, haystack_tokens):
    """Fraction of tokens of *needle* present in *haystack_tokens* (a set)."""
    wanted = [word for word in tokens(needle) if word]
    if not wanted:
        return 0.0
    return sum(1 for word in wanted if word in haystack_tokens) / len(wanted)


def split_artists(artist):
    """'A & B feat. C' -> ['A', 'B', 'C'] (keeps the full string too)."""
    artist = str(artist or "").strip()
    if not artist:
        return []

    parts = re.split(r"\s*(?:,|&|\band\b|\bx\b|\bfeat\.?|\bft\.?|\bfeaturing|\bwith|/|;)\s*", artist,
                     flags=re.IGNORECASE)
    result = [artist]
    result.extend(part.strip() for part in parts if part and part.strip() and part.strip() != artist)
    return result


def artist_matches(wanted_artists, candidate_text, threshold=0.85):
    """True if any wanted artist appears in *candidate_text* (tag or path)."""
    candidate_tokens = set(tokens(candidate_text))
    candidate_norm = norm(candidate_text)

    for artist in wanted_artists:
        for variant in split_artists(artist):
            variant_norm = norm(variant)
            if not variant_norm:
                continue
            if token_coverage(variant, candidate_tokens) >= 1.0:
                return True
            if similarity(variant, candidate_text) >= threshold:
                return True
            if len(variant_norm) >= 4 and variant_norm.replace(" ", "") in candidate_norm.replace(" ", ""):
                return True

    return False


def strip_tracknumber(stem):
    match = _TRACKNUM_RE.match(stem)
    if match and not re.match(r"^\d+$", stem.strip()):
        return stem[match.end():], int(match.group(1))
    return stem, None


def clean_folder_name(name):
    name = _TAG_BRACKET_RE.sub("", name)
    name = _YEAR_RE.sub("", name)
    return re.sub(r"\s+", " ", name).strip(" -_.")


def parse_remote_path(virtual_path):
    """Guess artist / album / title / track from a Soulseek virtual path.

    Typical shapes:
      Music\\Artist\\Album (2019) [FLAC]\\01 - Title.flac
      Music\\Artist - Album\\01. Artist - Title.flac
      Downloads\\Artist - Title.mp3
    """
    parts = [part for part in str(virtual_path).replace("/", "\\").split("\\") if part]
    filename = parts[-1] if parts else ""
    stem = filename.rsplit(".", 1)[0] if "." in filename else filename
    folders = parts[:-1]

    title_part, track = strip_tracknumber(stem)
    artist = album = None

    # "Artist - Title" inside the file name
    pieces = [piece.strip() for piece in re.split(r"\s+[-–]\s+", title_part) if piece.strip()]
    if len(pieces) >= 2:
        artist = pieces[0]
        title = " - ".join(pieces[1:])
        # "01 - Artist - Title" -> second strip
        maybe_title, maybe_track = strip_tracknumber(artist)
        if maybe_track is not None and track is None:
            track = maybe_track
            artist = maybe_title
    else:
        title = title_part.strip()

    if folders:
        parent = folders[-1]
        if re.match(r"^(cd|disc|disk)\s*\d+$", parent.strip(), re.IGNORECASE) and len(folders) >= 2:
            folders = folders[:-1]
            parent = folders[-1]

        parent_clean = clean_folder_name(parent)
        parent_pieces = [piece.strip() for piece in re.split(r"\s+[-–]\s+", parent_clean) if piece.strip()]

        if len(parent_pieces) >= 2:
            # "Artist - Album"
            if artist is None:
                artist = parent_pieces[0]
            album = " - ".join(parent_pieces[1:])
        else:
            album = parent_clean or None
            if len(folders) >= 2 and artist is None:
                grand = clean_folder_name(folders[-2])
                if grand.lower() not in {"music", "musik", "musique", "downloads", "shared", "audio", "mp3",
                                         "flac", "complete", "albums", "soulseek", "share"}:
                    artist = grand

    return {
        "artist": artist or None,
        "album": album or None,
        "title": title or stem,
        "track": track,
    }


def search_query(artist, title, include_artist=True):
    """Build a Soulseek-friendly search string (no special characters)."""
    words = []

    if include_artist and artist:
        primary = split_artists(artist)
        primary_artist = primary[1] if len(primary) > 1 else (primary[0] if primary else "")
        words.extend(re.findall(r"[^\W_]+", unicodedata.normalize("NFC", primary_artist), re.UNICODE))

    words.extend(re.findall(r"[^\W_]+", unicodedata.normalize("NFC", clean_title(title)), re.UNICODE))

    seen = set()
    result = []
    for word in words:
        key = word.lower()
        # Soulseek ignores 1-character words; skip duplicates
        if len(word) < 2 or key in seen:
            continue
        seen.add(key)
        result.append(word)

    return " ".join(result)
