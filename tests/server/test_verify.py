from ssbridge import verify


def test_genuine_cd_flac_passes(tmp_path, audio_factory):
    path = audio_factory(str(tmp_path / "g.flac"), seconds=12)
    result = verify.analyse(path)
    assert result["verdict"] == "ok"
    assert result["probe"]["codec"] == "flac" and result["probe"]["bit_depth"] == 16


def test_mp3_128_transcode_is_suspect(tmp_path, audio_factory):
    path = audio_factory(str(tmp_path / "f.flac"), seconds=12, via_mp3="128k")
    result = verify.analyse(path)
    assert result["verdict"] == "suspect"
    assert result["cutoff_hz"] and result["cutoff_hz"] <= 17500


def test_mp3_192_transcode_is_suspect(tmp_path, audio_factory):
    path = audio_factory(str(tmp_path / "f.flac"), seconds=12, via_mp3="192k")
    assert verify.analyse(path)["verdict"] == "suspect"


def test_mp3_320_transcode_is_noted(tmp_path, audio_factory):
    path = audio_factory(str(tmp_path / "f.flac"), seconds=12, via_mp3="320k")
    result = verify.analyse(path)
    assert result.get("possible_lossy_320")


def test_upsampled_and_padded_hires_flagged(tmp_path, audio_factory):
    genuine = audio_factory(str(tmp_path / "hr.flac"), seconds=12, rate=96000, sample_fmt="s32")
    assert not verify.analyse(genuine).get("fake_hires")

    cd = audio_factory(str(tmp_path / "cd.flac"), seconds=12)
    import subprocess
    upsampled = str(tmp_path / "up.flac")
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", cd, "-ar", "96000", "-sample_fmt", "s32", upsampled],
                   check=True)
    assert verify.analyse(upsampled).get("fake_hires")

    padded = str(tmp_path / "pad.flac")
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", cd, "-sample_fmt", "s32", padded], check=True)
    result = verify.analyse(padded)
    assert result.get("fake_hires") and result["effective_bit_depth"] <= 16


def test_lossy_files_are_not_spectrally_judged(tmp_path, audio_factory):
    path = audio_factory(str(tmp_path / "a.mp3"), seconds=5, codec="libmp3lame")
    result = verify.analyse(path)
    assert result["verdict"] == "ok" and not result["probe"]["lossless"]
