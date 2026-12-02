"""Test audio fixtures made by ffmpeg, and audio stream hashing to verify tag writes never alter audio."""
import shutil
import subprocess
import unittest
from pathlib import Path

FFMPEG = shutil.which("ffmpeg")
ENCODERS = {
    ".aac": ["-c:a", "aac", "-f", "adts"],
    ".flac": ["-c:a", "flac"],
    ".m4a": ["-c:a", "aac"],
    ".mp3": ["-c:a", "libmp3lame"],
    ".mp4": ["-c:a", "aac"],
    ".ogg": ["-ac", "2", "-c:a", "vorbis", "-strict", "-2"],
    ".opus": ["-c:a", "libopus"],
    ".wav": ["-c:a", "pcm_s16le"],
}


def make_audio(path, tags=None, seconds=0.5, extra_args=()):
    """Create a short sine tone in the format implied by `path`'s suffix. Skips if ffmpeg cannot encode it."""
    path = Path(path)
    if not FFMPEG:
        raise unittest.SkipTest("ffmpeg not installed")
    meta = [arg for k, vs in (tags or {}).items() for v in vs for arg in ("-metadata", f"{k}={v}")]
    result = subprocess.run(
        [
            FFMPEG, "-nostdin", "-v", "error", "-y",
            "-f", "lavfi", "-i", f"sine=duration={seconds}",
            *ENCODERS[path.suffix.lower()], *meta, *extra_args, str(path),
        ],
        capture_output=True,
    )
    if result.returncode:
        raise unittest.SkipTest(
            f"ffmpeg can't make {path.suffix}: {result.stderr.decode(errors='replace')[-200:]}"
        )
    return path


def audio_md5(path, ffmpeg=FFMPEG):
    """Return the MD5 of the stored compressed/PCM audio packets, ignoring container metadata."""
    result = subprocess.run(
        [ffmpeg, "-nostdin", "-v", "error", "-i", str(path), "-map", "0:a:0", "-c:a", "copy", "-f", "md5", "-"],
        capture_output=True,
        check=True,
    )
    return result.stdout.decode().strip()
