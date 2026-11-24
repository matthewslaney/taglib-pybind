"""Test files made by ffmpeg, and the hash of their audio, which saving tags must never change."""
import shutil
import subprocess
import unittest
from pathlib import Path

FFMPEG = shutil.which("ffmpeg")
ENCODERS = {".flac": ["-c:a", "flac"], ".mp3": ["-c:a", "libmp3lame"], ".m4a": ["-c:a", "aac"],
            ".ogg": ["-ac", "2", "-c:a", "vorbis", "-strict", "-2"], ".opus": ["-c:a", "libopus"], ".wav": ["-c:a", "pcm_s16le"]}


def make_audio(path, tags=None, seconds=0.5, extra_args=()):
    """A short sine tone in the format the extension names. Skips the test where ffmpeg can't make one."""
    path = Path(path)
    if not FFMPEG:
        raise unittest.SkipTest("ffmpeg not installed")
    meta = [a for k, vs in (tags or {}).items() for v in vs for a in ("-metadata", f"{k}={v}")]
    r = subprocess.run([FFMPEG, "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i", f"sine=duration={seconds}",
                        *ENCODERS[path.suffix.lower()], *meta, *extra_args, str(path)], capture_output=True)
    if r.returncode:
        raise unittest.SkipTest(f"ffmpeg can't make {path.suffix}: {r.stderr.decode(errors='replace')[-200:]}")
    return path


def audio_md5(path, ffmpeg=FFMPEG):
    """The MD5 of the file's stored audio, ignoring its tags."""
    r = subprocess.run([ffmpeg, "-nostdin", "-v", "error", "-i", str(path), "-map", "0:a:0", "-c:a", "copy", "-f",
                        "md5", "-"], capture_output=True, check=True)
    return r.stdout.decode().strip()
