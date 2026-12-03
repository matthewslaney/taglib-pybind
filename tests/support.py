"""Test fixtures made by ffmpeg, audio checks that don't depend on taglib_pybind, and raw Ogg and ID3v2 helpers."""
import functools
import random
import shutil
import struct
import subprocess
import unittest
import zlib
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


@functools.lru_cache(maxsize=None)
def _ffmpeg_encoders():
    out = subprocess.run([FFMPEG, "-hide_banner", "-encoders"], capture_output=True, check=True).stdout.decode()
    return {line.split()[1] for line in out.splitlines() if line.startswith(" ") and len(line.split()) > 1}


def require_ffmpeg(encoder=None):
    """Skip the test when ffmpeg, or one of its encoders, isn't installed. Nothing else is a reason to skip."""
    if not FFMPEG:
        raise unittest.SkipTest("ffmpeg not installed")
    if encoder and encoder not in _ffmpeg_encoders():
        raise unittest.SkipTest(f"this ffmpeg has no {encoder} encoder")


def make_audio(path, tags=None, seconds=0.5, extra_args=(), frequency=440):
    """Create a short sine tone in the format implied by `path`'s suffix."""
    path = Path(path)
    encoder_args = ENCODERS[path.suffix.lower()]
    require_ffmpeg(encoder_args[encoder_args.index("-c:a") + 1])
    meta = [arg for k, vs in (tags or {}).items() for v in vs for arg in ("-metadata", f"{k}={v}")]
    cmd = [
        FFMPEG, "-nostdin", "-v", "error", "-y",
        "-f", "lavfi", "-i", f"sine=frequency={frequency}:duration={seconds}",
        *encoder_args, *meta, *extra_args, str(path),
    ]
    result = subprocess.run(cmd, capture_output=True)
    if result.returncode:
        raise RuntimeError(f"ffmpeg failed ({result.returncode}): {cmd}\n{result.stderr.decode(errors='replace')}")
    return path


def _ffmpeg(args):
    result = subprocess.run([FFMPEG, "-nostdin", "-v", "error", *args], capture_output=True)
    errors = result.stderr.decode(errors="replace").strip()
    if result.returncode or errors:
        raise AssertionError(f"ffmpeg {' '.join(map(str, args))} reported: {errors or result.returncode}")
    return result.stdout


def audio_md5(path, ffmpeg=FFMPEG):
    """MD5 of every audio stream's stored (compressed or PCM) packets, ignoring container metadata.

    Fails if ffmpeg reports any error while reading the file, even when it exits with 0."""
    return _ffmpeg(["-i", str(path), "-map", "0:a", "-c:a", "copy", "-f", "md5", "-"]).decode().strip()


def assert_decodes(path):
    """Decode every audio stream to the end; fails on any error ffmpeg reports."""
    _ffmpeg(["-xerror", "-i", str(path), "-map", "0:a", "-f", "null", "-"])


def audio_stream_count(path):
    out = subprocess.run(
        [shutil.which("ffprobe") or "ffprobe", "-v", "error", "-select_streams", "a",
         "-show_entries", "stream=index", "-of", "csv=p=0", str(path)],
        capture_output=True, check=True,
    ).stdout.decode()
    return len(out.split())


def tiny_png(width=16, height=16, noise=False):
    """A valid greyscale PNG (ffmpeg reports errors for cover art it can't decode); `noise` keeps it from compressing."""
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    rng = random.Random(0)
    rows = b"".join(b"\x00" + (rng.randbytes(width) if noise else b"\x80" * width) for _ in range(height))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b""))


# ---------- Ogg ----------
def _ogg_crc(page: bytes) -> int:
    crc = 0
    for byte in page:
        crc ^= byte << 24
        for _ in range(8):
            crc = ((crc << 1) ^ 0x04C11DB7) & 0xFFFFFFFF if (crc & 0x80000000) else (crc << 1) & 0xFFFFFFFF
    return crc


class OggPage:
    def __init__(self, header_type, granule, serial, sequence, segments, body):
        self.header_type, self.granule, self.serial, self.sequence = header_type, granule, serial, sequence
        self.segments, self.body = list(segments), bytes(body)

    def render(self):
        head = struct.pack("<4sBBqIIIB", b"OggS", 0, self.header_type, self.granule, self.serial, self.sequence, 0,
                           len(self.segments)) + bytes(self.segments)
        page = bytearray(head + self.body)
        page[22:26] = struct.pack("<I", _ogg_crc(bytes(page)))
        return bytes(page)


def ogg_pages(data: bytes):
    """[(offset, OggPage)] for the pages at the start of `data`, up to the first thing that isn't a page."""
    pages, pos = [], 0
    while data[pos:pos + 4] == b"OggS":
        _, _, header_type, granule, serial, sequence, _, nseg = struct.unpack_from("<4sBBqIIIB", data, pos)
        segments = data[pos + 27:pos + 27 + nseg]
        body_start = pos + 27 + nseg
        body = data[body_start:body_start + sum(segments)]
        pages.append((pos, OggPage(header_type, granule, serial, sequence, segments, body)))
        pos = body_start + sum(segments)
    return pages


def _packets_of(pages):
    """The packets carried by `pages` (all from one stream), assuming the first starts a packet."""
    packets, current = [], b""
    for page in pages:
        at = 0
        for lace in page.segments:
            current += page.body[at:at + lace]
            at += lace
            if lace < 255:
                packets.append(current)
                current = b""
    return packets, current


def _paginate(packets, serial, sequence):
    """Pages for header packets, each packet starting a new page (granule 0)."""
    pages = []
    for packet in packets:
        lacing = [255] * (len(packet) // 255) + [len(packet) % 255]
        body, first = packet, True
        while lacing:
            segs, lacing = lacing[:255], lacing[255:]
            size = sum(segs)
            granule = 0 if not lacing else -1
            pages.append(OggPage(0 if first else 1, granule, serial, sequence, segs, body[:size]))
            body, first, sequence = body[size:], False, sequence + 1
    return pages, sequence


def replace_ogg_packet(path, index, new_packet):
    """Replace header packet `index` (1 = comments) of an Ogg file's single stream, keeping every other packet.

    The header packets are paginated again and the pages after them renumbered."""
    data = Path(path).read_bytes()
    pages = ogg_pages(data)
    serial = pages[0][1].serial
    header_count = 3 if pages[0][1].body[1:7] == b"vorbis" else 2
    # gather pages up to the one that completes the last header packet
    collected, end = [], 0
    for i, (offset, page) in enumerate(pages):
        collected.append(page)
        packets, partial = _packets_of(collected)
        if len(packets) >= header_count and not partial:
            end = i + 1
            break
    else:
        raise AssertionError("the header packets don't end on a page boundary")
    packets = packets[:header_count]
    if index == 0:
        raise ValueError("the identification packet keeps its own page")
    packets[index] = new_packet
    new_pages, sequence = _paginate(packets[1:], serial, 1)
    out = pages[0][1].render() + b"".join(p.render() for p in new_pages)
    for _, page in pages[end:]:
        page.sequence = sequence
        sequence += 1
        out += page.render()
    last_offset, last = pages[-1]
    out += data[last_offset + 27 + len(last.segments) + len(last.body):]  # anything after the pages
    Path(path).write_bytes(out)


def ogg_comment_packet(prefix, vendor, entries, trailer=b""):
    """A Vorbis comment packet from raw entries (bytes, with or without '=')."""
    packet = prefix + struct.pack("<I", len(vendor)) + vendor + struct.pack("<I", len(entries))
    for entry in entries:
        packet += struct.pack("<I", len(entry)) + entry
    return packet + trailer


# ---------- ID3v2 ----------
def _synchsafe(b):
    return (b[0] << 21) | (b[1] << 14) | (b[2] << 7) | b[3]


def raw_id3v2(data: bytes):
    """(version, [(frame_id, flags, payload)]) of the ID3v2.3/2.4 tag at the start of `data`, read as stored.

    Doesn't undo unsynchronisation; the tests' tags have none."""
    if data[:3] != b"ID3":
        return None, []
    version, flags = data[3], data[5]
    size = _synchsafe(data[6:10])
    body = data[10:10 + size]
    pos = 0
    if flags & 0x40:  # extended header
        pos = _synchsafe(body[:4]) if version == 4 else struct.unpack(">I", body[:4])[0] + 4
    frames = []
    while pos + 10 <= len(body) and body[pos] != 0:
        frame_id = body[pos:pos + 4].decode("latin-1")
        frame_size = _synchsafe(body[pos + 4:pos + 8]) if version == 4 else struct.unpack(">I", body[pos + 4:pos + 8])[0]
        frame_flags = body[pos + 8:pos + 10]
        frames.append((frame_id, frame_flags, body[pos + 10:pos + 10 + frame_size]))
        pos += 10 + frame_size
    return version, frames


def id3v2_frame(frame_id, payload, version=4, flags=b"\x00\x00"):
    size = len(payload)
    size_bytes = bytes([(size >> 21) & 0x7F, (size >> 14) & 0x7F, (size >> 7) & 0x7F, size & 0x7F]) if version == 4 \
        else struct.pack(">I", size)
    return frame_id.encode("latin-1") + size_bytes + flags + payload


def id3v2_tag(frames, version=4):
    body = b"".join(frames)
    size = len(body)
    return b"ID3" + bytes([version, 0, 0]) + bytes(
        [(size >> 21) & 0x7F, (size >> 14) & 0x7F, (size >> 7) & 0x7F, size & 0x7F]) + body


def strip_id3v2(data: bytes) -> bytes:
    """`data` without the ID3v2 tag at its start."""
    if data[:3] != b"ID3":
        return data
    return data[10 + _synchsafe(data[6:10]) + (10 if data[5] & 0x10 else 0):]
