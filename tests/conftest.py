import os
import shutil
import subprocess
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "server", "soulsync_bridge"))
sys.path.insert(0, os.path.join(ROOT, "client"))

HAVE_FFMPEG = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))


def make_audio(path, seconds=12, source="noise", codec="flac", rate=44100, sample_fmt="s16", tags=None,
               via_mp3=None):
    """Generate a small test audio file with ffmpeg."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    if source == "noise":
        src = f"anoisesrc=color=pink:sample_rate={rate}:amplitude=0.3:duration={seconds}"
    else:
        src = f"sine=frequency=440:sample_rate={rate}:duration={seconds}"
    meta = []
    for key, value in (tags or {}).items():
        meta += ["-metadata", f"{key}={value}"]

    if via_mp3:
        tmp = path + ".tmp.mp3"
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", src, "-ac", "2", "-c:a", "libmp3lame",
                        "-b:a", via_mp3, tmp], check=True)
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", tmp, "-sample_fmt", sample_fmt, *meta, "-c:a", codec,
                        path], check=True)
        os.unlink(tmp)
    else:
        args = ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", src, "-ac", "2"]
        if codec == "flac":
            args += ["-sample_fmt", sample_fmt]
        args += [*meta, "-c:a", codec, path]
        subprocess.run(args, check=True)
    return path


@pytest.fixture
def audio_factory():
    if not HAVE_FFMPEG:
        pytest.skip("ffmpeg not available")
    return make_audio
