"""Audio format classification, plausibility checks and quality scoring.

Peer-supplied metadata (bitrate / sample rate / bit depth / duration) is
self-reported and frequently missing or wrong, so every claim is cross-checked
against the file size where possible.  The largest file is *not* assumed to be
the best one: size only matters relative to what the claimed format implies.
"""

import math

from . import textmatch

DSD_EXTS = {"dsf", "dff"}
LOSSLESS_EXTS = {"flac", "wav", "aiff", "aif", "aifc", "ape", "wv", "tak", "tta", "alac"}
AMBIGUOUS_EXTS = {"m4a"}  # ALAC (lossless) or AAC (lossy)
LOSSY_EXTS = {"mp3", "aac", "ogg", "oga", "opus", "wma", "mpc", "mp2"}
AUDIO_EXTS = DSD_EXTS | LOSSLESS_EXTS | AMBIGUOUS_EXTS | LOSSY_EXTS
VIDEO_EXTS = {
    "mp4", "m4v", "mkv", "avi", "mov", "webm", "wmv", "flv", "mpg", "mpeg", "ts", "m2ts", "mts", "3gp",
    "vob", "ogv", "rm", "rmvb", "divx", "asf", "f4v",
}

# Peer file attribute codes (pynicotine.slskmessages.FileAttribute)
ATTR_BITRATE, ATTR_DURATION, ATTR_VBR, ATTR_ENCODER, ATTR_SAMPLE_RATE, ATTR_BIT_DEPTH = 0, 1, 2, 3, 4, 5

DSD64_RATE = 2_822_400

STRONG_VERSION_WORDS = {
    "live", "remix", "rmx", "acoustic", "instrumental", "inst", "karaoke", "cover", "demo", "nightcore",
    "sped", "slowed", "reverb", "8d", "acapella", "cappella", "tribute", "unplugged", "mashup", "bootleg",
    "lofi", "rehearsal",
}


def extension(path):
    name = str(path).replace("\\", "/").rsplit("/", 1)[-1]
    return name.rsplit(".", 1)[-1].lower() if "." in name else ""


def is_video(path):
    return extension(path) in VIDEO_EXTS


def is_audio(path):
    return extension(path) in AUDIO_EXTS


def normalize_attrs(attrs):
    """Peer attrs dict (int or str keys) -> named dict with ints or None."""
    attrs = attrs or {}

    def get(code):
        value = attrs.get(code, attrs.get(str(code)))
        try:
            return int(value) if value is not None else None
        except (TypeError, ValueError):
            return None

    return {
        "bitrate": get(ATTR_BITRATE) or None,
        "duration": get(ATTR_DURATION) or None,
        "vbr": bool(get(ATTR_VBR)),
        "sample_rate": get(ATTR_SAMPLE_RATE) or None,
        "bit_depth": get(ATTR_BIT_DEPTH) or None,
    }


def _dsd_label(sample_rate):
    if not sample_rate:
        return "DSD"
    multiple = round(sample_rate / (DSD64_RATE / 64))
    for nominal in (64, 128, 256, 512, 1024):
        if abs(multiple - nominal) <= nominal * 0.1:
            return f"DSD{nominal}"
    # Some clients report the PCM-converted rate (e.g. 88200 / 176400)
    return "DSD"


def _dsd_multiple(sample_rate, eff_kbps):
    if sample_rate and sample_rate >= DSD64_RATE * 0.9:
        return max(1, round(sample_rate / DSD64_RATE))
    if eff_kbps:
        # DSD64 stereo ~ 5645 kbps
        return max(1, round(eff_kbps / 5645))
    return 1


def classify(path, size=0, attrs=None, settings=None):
    """Return a quality description of a (remote or local) file.

    Keys: format, kind (dsd|hires|lossless|lossy|video|other), label, score,
    eligible (for automatic selection), flags (list of warnings),
    bitrate, sample_rate, bit_depth, duration, eff_kbps.
    """
    settings = settings or {}
    ext = extension(path)
    info = normalize_attrs(attrs) if not (attrs and "sample_rate" in attrs) else dict(attrs)
    bitrate, duration = info.get("bitrate"), info.get("duration")
    sample_rate, bit_depth = info.get("sample_rate"), info.get("bit_depth")
    flags = []
    eff_kbps = (size * 8 / duration / 1000) if size and duration else None

    result = {
        "format": ext.upper() or "?", "kind": "other", "label": ext.upper() or "?", "score": 0.0,
        "eligible": False, "flags": flags, "bitrate": bitrate, "sample_rate": sample_rate,
        "bit_depth": bit_depth, "duration": duration, "eff_kbps": round(eff_kbps) if eff_kbps else None,
        "vbr": info.get("vbr", False),
    }

    if ext in VIDEO_EXTS:
        result.update(kind="video", label="Video")
        return result

    if ext not in AUDIO_EXTS:
        return result

    kind = None
    if ext == "m4a":
        # ALAC reports high bitrates / bit depth; AAC tops out around 320 kbps
        reference = bitrate or eff_kbps or 0
        if bit_depth or reference >= 500:
            kind, result["format"] = "lossless", "ALAC"
        else:
            kind, result["format"] = "lossy", "AAC"
    elif ext in DSD_EXTS:
        kind = "dsd"
    elif ext in LOSSLESS_EXTS:
        kind = "lossless"
    else:
        kind = "lossy"

    if kind == "dsd":
        multiple = _dsd_multiple(sample_rate, eff_kbps)
        label = _dsd_label(sample_rate) if sample_rate else f"DSD{64 * multiple}"
        base = 900 if settings.get("prefer_dsd", True) else 760
        score = base + 15 * math.log2(max(1, multiple))
        if eff_kbps and eff_kbps < 4000:
            flags.append("Too small for DSD")
            score -= 400
        result.update(kind="dsd", label=label, score=score, eligible=True)
        return result

    if kind == "lossless":
        channels = 2
        claimed_hires = bool((bit_depth and bit_depth >= 24) or (sample_rate and sample_rate > 48000))
        score = 700.0

        if claimed_hires:
            sr_khz = (sample_rate or 44100) / 1000
            depth = bit_depth or 16
            score = 800 + min(sr_khz, 384) * 0.4 + (20 if depth >= 24 else 0)
            label = f"{depth}/{sr_khz:g}"
            kind_out = "hires"
        elif sample_rate or bit_depth:
            label = f"{bit_depth or 16}/{(sample_rate or 44100) / 1000:g}"
            kind_out = "lossless"
        else:
            label = "Lossless"
            kind_out = "lossless"

        # Plausibility from size vs duration
        if eff_kbps:
            if ext in ("wav", "aiff", "aif", "aifc") and sample_rate and bit_depth:
                expected = sample_rate * bit_depth * channels / 1000
                if abs(eff_kbps - expected) / expected > 0.15 and abs(eff_kbps - expected / 2) / expected > 0.1:
                    flags.append("Size doesn't match claimed format")
                    score -= 250
            elif eff_kbps < 320:
                flags.append("Too small for lossless (likely transcode)")
                score -= 450
            elif claimed_hires and eff_kbps < 900:
                flags.append("Small for hi-res (possible upsample)")
                score -= 120
            elif not claimed_hires and eff_kbps > 1600:
                # Unreported properties but hi-res sized: probably genuine hi-res
                label = "Lossless (hi-res size)"
                score += 40

        if bitrate and not eff_kbps and bitrate < 320:
            flags.append("Reported bitrate too low for lossless")
            score -= 300

        result.update(kind=kind_out, label=f"{result['format']} {label}", score=score, eligible=True)
        return result

    # Lossy
    reference = bitrate or (round(eff_kbps) if eff_kbps else None)
    fmt = result["format"]
    score = 200.0
    eligible = False

    if reference:
        if fmt == "MP3":
            min_mp3 = settings.get("min_mp3_kbps", 320)
            is_v0 = result["vbr"] and 220 <= reference < 315
            if reference >= 315:
                score, label = (400, "MP3 320") if not result["vbr"] else (390, f"MP3 {reference} VBR")
            elif is_v0:
                score, label = 380, "MP3 V0"
            else:
                score, label = 150 + reference / 4, f"MP3 {reference}"
            # V0 (~245 kbps average) is accepted when the minimum is <= 256
            eligible = reference >= min_mp3 or (is_v0 and min_mp3 <= 256)
        elif fmt in ("AAC", "M4A"):
            score = 390 if reference >= 256 else 150 + reference / 4
            eligible = reference >= settings.get("min_aac_kbps", 256)
            label = f"AAC {reference}"
        elif fmt in ("OGG", "OGA", "OPUS"):
            score = 370 if reference >= 256 else 150 + reference / 4
            eligible = reference >= settings.get("min_aac_kbps", 256)
            label = f"{fmt} {reference}"
        else:
            score = 100 + reference / 5
            label = f"{fmt} {reference}"
    else:
        label = fmt

    if not settings.get("allow_lossy", True):
        eligible = False

    result.update(kind="lossy", label=label, score=score, eligible=eligible)
    return result


def availability_bonus(free_slot, speed, queue):
    """Small tie-breaker for peers likely to deliver quickly (0..60)."""
    bonus = 0.0
    if free_slot:
        bonus += 30
    if speed:
        bonus += min(20.0, math.log10(max(speed, 1)) * 4)
    if queue:
        bonus -= min(30.0, queue * 0.5)
    return bonus


def match_candidate(track, result, settings):
    """Score a search *result* (dict) for a wanted playlist *track*.

    Returns (total_score, reasons) or (None, reason) if unacceptable.
    track: {title, artists: [..], album, duration_ms}
    result: {path, size, quality (classify output), free_slot, speed, queue, locked}
    """
    quality = result["quality"]

    if result.get("locked"):
        return None, "locked"
    if quality["kind"] in ("video", "other"):
        return None, "not audio"
    if not quality["eligible"]:
        return None, "format not eligible"

    path = result["path"]
    parts = path.replace("/", "\\").split("\\")
    filename = parts[-1]
    stem = filename.rsplit(".", 1)[0]
    stem_tokens = set(textmatch.tokens(stem))
    path_tokens = set(textmatch.tokens(" ".join(parts[-4:])))

    wanted_title = textmatch.clean_title(track.get("title", ""))
    title_cov = textmatch.token_coverage(wanted_title, stem_tokens)
    if title_cov < 0.75:
        # Some files are named only by track number; allow folder+stem coverage
        title_cov = max(title_cov * 0.9, textmatch.token_coverage(wanted_title, path_tokens) * 0.8)
    if title_cov < 0.7:
        return None, "title mismatch"

    score = quality["score"]
    reasons = []
    artists = track.get("artists") or ([track["artist"]] if track.get("artist") else [])
    artist_ok = textmatch.artist_matches(artists, " ".join(parts[-4:])) if artists else True

    # Version markers (live, demo, radio edit, Taylor's Version, …) must agree.  A marker
    # the file name lacks may still be given by its folder ("Live at Wembley/03 Song.flac").
    _base, wanted_strong, wanted_soft = textmatch.parse_title(track.get("title", ""))
    _base, have_strong, have_soft = textmatch.parse_title(stem)
    unexpected = have_strong - wanted_strong
    if unexpected:
        return None, f"different version ({', '.join(sorted(unexpected))})"
    folder_tokens = set(textmatch.tokens(" ".join(parts[-3:])))
    lacking = [marker for marker in wanted_strong - have_strong
               if not all(word in folder_tokens for word in marker.split())]
    if lacking:
        return None, f"not the wanted version ({', '.join(sorted(lacking))})"

    wanted_versions = textmatch.version_words(track.get("title", ""))
    extra_versions = textmatch.version_words(stem) - wanted_versions
    strong = extra_versions & STRONG_VERSION_WORDS
    if strong:
        return None, f"different version ({', '.join(sorted(strong))})"
    if extra_versions:
        score -= 80
        reasons.append("version words: " + ", ".join(sorted(extra_versions)))
    missing_versions = wanted_versions - set(textmatch.tokens(stem)) - set(textmatch.tokens(" ".join(parts[-3:])))
    if missing_versions & STRONG_VERSION_WORDS:
        return None, "missing version words"

    if have_soft != wanted_soft and have_soft:
        score -= 40
        reasons.append(f"other master/edition: {textmatch.describe_markers(have_soft)}")

    tolerance = float(settings.get("duration_tolerance_s", 4.0))
    wanted_duration = (track.get("duration_ms") or 0) / 1000
    have_duration = quality.get("duration")
    duration_ok = None
    if wanted_duration and have_duration:
        diff = abs(wanted_duration - have_duration)
        if diff > max(tolerance * 3, 15):
            return None, f"duration differs by {diff:.0f}s"
        duration_ok = diff <= tolerance
        score += 60 if duration_ok else -150
        if not duration_ok:
            reasons.append(f"duration off by {diff:.0f}s")

    if not artist_ok:
        if not duration_ok:
            return None, "artist mismatch"
        score -= 120
        reasons.append("artist not in path")

    score += (title_cov - 1.0) * 200
    score += availability_bonus(result.get("free_slot"), result.get("speed"), result.get("queue"))
    if quality["flags"]:
        reasons.extend(quality["flags"])

    return score, reasons


# Download size (pre-download review) #

QUALITY_RANK = {"dsd": 3, "hires": 2, "lossless": 1, "lossy": 0}
QUALITY_CEILINGS = {"best": 3, "hires": 2, "lossless": 1, "lossy": 0}

# Typical compressed size of lossless audio relative to raw PCM (FLAC/ALAC); WAV/AIFF are uncompressed
_LOSSLESS_RATIO = 0.6
_UNCOMPRESSED_EXTS = {"wav", "aiff", "aif", "aifc"}


def within_ceiling(quality, ceiling):
    """Is a candidate's quality level at or below the chosen ceiling ("best" allows everything)?"""
    limit = QUALITY_CEILINGS.get(ceiling or "best", 3)
    return QUALITY_RANK.get((quality or {}).get("kind"), 0) <= limit


def candidate_size(candidate, track_duration_ms=None):
    """(bytes, exact) for a download candidate.

    ``exact`` is True when the source reported the file's size (that is the
    file Nicotine+ will fetch).  Otherwise the size is estimated from the
    length (the candidate's own, else the playlist's) and the audio format,
    and ``exact`` is False.  Returns (None, False) if nothing is known.
    """
    size = int(candidate.get("size") or 0)
    if size > 0:
        return size, True
    quality = candidate.get("quality") or {}
    duration = quality.get("duration") or ((track_duration_ms or 0) / 1000.0)
    if not duration:
        return None, False
    kind = quality.get("kind")
    ext = extension(candidate.get("path") or "")
    rate, depth, bitrate = quality.get("sample_rate"), quality.get("bit_depth"), quality.get("bitrate")
    if kind == "dsd":
        bits_per_second = (rate or 2_822_400) * 2                       # 1 bit per sample, stereo
    elif kind in ("hires", "lossless"):
        pcm = (rate or (96_000 if kind == "hires" else 44_100)) * (depth or (24 if kind == "hires" else 16)) * 2
        bits_per_second = pcm if ext in _UNCOMPRESSED_EXTS else pcm * _LOSSLESS_RATIO
    else:
        bits_per_second = (bitrate or 320) * 1000
    return int(bits_per_second * duration / 8), False
