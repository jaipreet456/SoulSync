"""Post-download verification with ffprobe / ffmpeg (no numpy needed).

* ffprobe gives the real codec, sample rate, bit depth, channels and duration.
* A spectral "band energy" analysis (ffmpeg firequalizer + astats) detects
  hard low-pass cliffs typical of MP3/AAC encoders (fake lossless), and an
  empty ultrasonic range in "hi-res" files (upsampled CD audio).
* astats' effective bit depth detects 16-bit audio padded to 24 bits.
"""

import json
import os
import re
import shutil
import subprocess

FFPROBE = shutil.which("ffprobe")
FFMPEG = shutil.which("ffmpeg")

_ASTATS_RE = re.compile(r"\[Parsed_astats_(\d+) @ [^\]]+\]\s+(RMS level dB|Bit depth):\s*(\S+)")
LOSSLESS_CODECS = {"flac", "alac", "ape", "wavpack", "tak", "tta", "mlp", "truehd"}
DSD_CODEC_PREFIX = "dsd_"


def available():
    return bool(FFPROBE and FFMPEG)


NICE = shutil.which("nice")


def _run(cmd, timeout):
    # Run at low CPU priority so Nicotine+ and the server stay responsive
    if NICE:
        cmd = [NICE, "-n", "10"] + list(cmd)
    return subprocess.run(  # pylint: disable=subprocess-run-check
        cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout, stdin=subprocess.DEVNULL,
    )


def probe(path, timeout=60):
    """Return real stream properties, or {'error': ...}."""
    if not FFPROBE:
        return {"error": "ffprobe not installed"}

    proc = _run([FFPROBE, "-v", "error", "-print_format", "json", "-show_format", "-show_streams",
                 "-select_streams", "a:0", path], timeout)
    if proc.returncode != 0:
        return {"error": proc.stderr.decode("utf-8", "replace").strip()[:300] or "ffprobe failed"}

    data = json.loads(proc.stdout or b"{}")
    streams = data.get("streams") or []
    if not streams:
        return {"error": "no audio stream"}

    stream = streams[0]
    fmt = data.get("format") or {}
    codec = stream.get("codec_name", "")

    def as_int(value):
        try:
            return int(value)
        except (TypeError, ValueError):
            return None

    def as_float(value):
        try:
            return float(value)
        except (TypeError, ValueError):
            return None

    bit_depth = as_int(stream.get("bits_per_raw_sample")) or as_int(stream.get("bits_per_sample")) or None
    if codec.startswith("pcm_") and not bit_depth:
        digits = re.findall(r"\d+", codec)
        bit_depth = int(digits[0]) if digits else None
    if codec.startswith(DSD_CODEC_PREFIX):
        bit_depth = 1

    duration = as_float(stream.get("duration")) or as_float(fmt.get("duration"))
    lossless = codec in LOSSLESS_CODECS or codec.startswith("pcm_") or codec.startswith(DSD_CODEC_PREFIX)

    return {
        "codec": codec,
        "lossless": lossless,
        "dsd": codec.startswith(DSD_CODEC_PREFIX),
        "sample_rate": as_int(stream.get("sample_rate")),
        "bit_depth": bit_depth,
        "channels": as_int(stream.get("channels")),
        "duration": duration,
        "bitrate": as_int(fmt.get("bit_rate")),
        "format_name": fmt.get("format_name"),
    }


def _bands_for(sample_rate):
    """1 kHz-wide analysis bands from 11 kHz up to just below Nyquist."""
    nyquist = sample_rate / 2
    top = min(nyquist - 300, 23_500)
    bands = []
    low = 11_000
    while low + 1000 <= top:
        bands.append((low, low + 1000))
        low += 1000
    if top - low >= 500:
        bands.append((low, int(top)))
    return bands


def _ultrasonic_bands(sample_rate):
    if sample_rate < 88_000:
        return []
    nyquist = sample_rate / 2
    bands = [(25_000, 30_000)]
    if nyquist > 42_000:
        bands.append((30_000, 40_000))
    return bands


def band_levels(path, sample_rate, duration=None, is_dsd=False, timeout=180):
    """Return ({(lo,hi): rms_db}, effective_bit_depth or None) for one 30 s excerpt."""
    if not FFMPEG:
        raise RuntimeError("ffmpeg not installed")

    analysis_rate = sample_rate
    pre = "pan=mono|c0=c0"
    if is_dsd:
        analysis_rate = 88_200
        pre = f"aresample={analysis_rate},pan=mono|c0=c0"

    bands = _bands_for(min(analysis_rate, 48_000) if is_dsd else analysis_rate) + _ultrasonic_bands(analysis_rate)
    if is_dsd:
        bands = [band for band in bands if band[1] <= 21_000]  # DSD noise-shaping dominates above

    length = 12 if is_dsd else 30  # DSD decoding is CPU-heavy on small servers
    start = 0.0
    if duration and duration > 60:
        start = duration / 2 - length / 2

    branches = len(bands) + 1
    labels = [f"s{i}" for i in range(branches)]
    # The last branch measures the untouched stream (true sample format) for bit depth
    graph = [f"[0:a]asplit=2[raw][mix]",
             f"[mix]{pre},asplit={len(bands)}" + "".join(f"[{label}]" for label in labels[:-1])]

    for index, (low, high) in enumerate(bands):
        graph.append(
            f"[{labels[index]}]firequalizer=gain='if(between(f,{low},{high}),0,-200)':delay=0.02,"
            f"astats=measure_perchannel=none:measure_overall=RMS_level[o{index}]"
        )
    graph.append(f"[raw]astats=measure_perchannel=none:measure_overall=RMS_level+Bit_depth[o{len(bands)}]")

    cmd = [FFMPEG, "-hide_banner", "-nostats", "-ss", f"{start:.2f}", "-t", str(length), "-i", path,
           "-filter_complex", ";".join(graph)]
    for index in range(branches):
        cmd += ["-map", f"[o{index}]", "-f", "null", "-"]

    proc = _run(cmd, timeout)
    output = proc.stderr.decode("utf-8", "replace")
    if proc.returncode != 0:
        raise RuntimeError(output.strip().splitlines()[-1] if output.strip() else "ffmpeg failed")

    rms_by_instance = {}
    depth_by_instance = {}
    for instance, key, value in _ASTATS_RE.findall(output):
        if key == "RMS level dB":
            try:
                rms_by_instance[int(instance)] = float(value)
            except ValueError:
                rms_by_instance[int(instance)] = -200.0  # "-inf"
        else:
            depth_by_instance[int(instance)] = value

    ordered = [rms_by_instance[key] for key in sorted(rms_by_instance)]
    if len(ordered) != branches:
        raise RuntimeError("could not parse ffmpeg analysis output")

    levels = {band: max(-200.0, ordered[index]) for index, band in enumerate(bands)}
    full_level = ordered[-1]
    eff_depth = None
    if depth_by_instance:
        depth_text = depth_by_instance[max(depth_by_instance)]
        try:
            eff_depth = int(depth_text.split("/")[0])
        except ValueError:
            eff_depth = None

    return levels, eff_depth, full_level


def find_cliff(levels, min_drop=20.0, floor=-95.0):
    """Return the frequency (Hz) of a brick-wall low-pass, or None."""
    audible = sorted((band, level) for band, level in levels.items() if band[1] <= 24_000)

    for index in range(len(audible) - 1):
        (_low, high), level = audible[index]
        if level < floor:
            return None  # not enough high-frequency content to judge
        rest = [lvl for _band, lvl in audible[index + 1:]]
        if rest and level - rest[0] >= min_drop and max(rest) <= level - min_drop:
            return high

    return None


def analyse(path, probe_info=None):
    """Full verification. Returns a dict with verdict 'ok' | 'suspect' | 'unknown'."""
    info = probe_info or probe(path)
    result = {"probe": info, "verdict": "unknown", "notes": [], "cutoff_hz": None}

    if info.get("error"):
        result["notes"].append(info["error"])
        return result

    if not info.get("lossless"):
        result["verdict"] = "ok"
        result["notes"].append(f"Lossy file ({info.get('codec')})")
        return result

    sample_rate = info.get("sample_rate") or 44_100
    try:
        levels, eff_depth, full_level = band_levels(path, sample_rate, info.get("duration"), info.get("dsd"))
    except Exception as error:  # pylint: disable=broad-except
        result["notes"].append(f"Spectral analysis failed: {error}")
        return result

    result["levels"] = {f"{low // 1000}-{high / 1000:g}k": round(level, 1) for (low, high), level in levels.items()}
    result["effective_bit_depth"] = eff_depth

    if full_level < -60:
        result["notes"].append("Very quiet excerpt; analysis inconclusive")
        return result

    cliff = find_cliff(levels)
    result["cutoff_hz"] = cliff
    verdict = "ok"

    if cliff is not None and cliff <= 19_500:
        verdict = "suspect"
        result["notes"].append(f"Hard frequency cut-off at ~{cliff / 1000:g} kHz: likely transcoded from a lossy source")
    elif cliff is not None and cliff <= 21_000:
        result["notes"].append(f"Cut-off at ~{cliff / 1000:g} kHz: possibly from a 320 kbps lossy source")
        result["possible_lossy_320"] = True

    if sample_rate >= 88_000 and not info.get("dsd"):
        ultra = [level for (low, _high), level in levels.items() if low >= 25_000]
        audible_top = [level for (low, high), level in levels.items() if 17_000 <= low and high <= 21_000]
        if ultra and audible_top and max(ultra) < -88 and max(audible_top) - max(ultra) > 35:
            result["notes"].append("No content above ~22 kHz: probably upsampled from CD-quality audio")
            result["fake_hires"] = True

    claimed_depth = info.get("bit_depth") or 0
    if claimed_depth >= 24 and eff_depth and eff_depth <= 16:
        result["notes"].append(f"Only {eff_depth} of {claimed_depth} bits used: padded 16-bit audio")
        result["fake_hires"] = True

    result["verdict"] = verdict
    return result
