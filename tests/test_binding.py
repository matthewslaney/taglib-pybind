"""Unit tests for taglib_pybind: API contract, format handling, frame preservation, and error paths."""
import base64
import os
import shutil
import stat
import struct
import subprocess
import tempfile
import unittest
from pathlib import Path

from mutagen.flac import FLAC, Picture
from mutagen.id3 import (
    APIC, COMM, GEOB, ID3, IPLS, RVAD, TCON, TDAT, TDRC, TIME, TIT2, TMCL, TORY, TRDA, TSIZ, TXXX, TYER, USLT, WXXX,
)
from mutagen.mp4 import MP4, MP4Cover
from mutagen.oggopus import OggOpus
from mutagen.oggvorbis import OggVorbis

import taglib_pybind
from tests.support import FFMPEG, make_audio

PADDED = "\x01\x01AQFDT0xPUgAAAAAEAP8=" + "\x00" * 40  # Serato Ogg cue data (NUL-padded)


def _ogg_crc(page: bytes) -> int:
    crc = 0
    for byte in page:
        crc ^= byte << 24
        for _ in range(8):
            crc = ((crc << 1) ^ 0x04C11DB7) & 0xFFFFFFFF if (crc & 0x80000000) else (crc << 1) & 0xFFFFFFFF
    return crc


def _rewrite_ogg_page_crcs(data: bytearray) -> bytes:
    """Recompute CRC32 for every Ogg page in `data`."""
    pos = 0
    while pos < len(data):
        if data[pos:pos + 4] != b"OggS":
            break
        nseg = data[pos + 26]
        body_len = sum(data[pos + 27:pos + 27 + nseg])
        page_len = 27 + nseg + body_len
        data[pos + 22:pos + 26] = b"\x00\x00\x00\x00"
        crc = _ogg_crc(bytes(data[pos:pos + page_len]))
        data[pos + 22:pos + 26] = struct.pack("<I", crc)
        pos += page_len
    return bytes(data)


def _rewrite_single_page_ogg_comment(path: Path, new_packet: bytes) -> None:
    """Replace the second Ogg page's single comment packet with `new_packet` (must fit in one page)."""
    data = bytearray(path.read_bytes())
    page1_nseg = data[26]
    page2_off = 27 + page1_nseg + sum(data[27:27 + page1_nseg])
    assert data[page2_off:page2_off + 4] == b"OggS"
    p2_nseg = data[page2_off + 26]
    p2_len = 27 + p2_nseg + sum(data[page2_off + 27:page2_off + 27 + p2_nseg])

    # Build segment lacing for new_packet
    lacing = bytearray()
    rem = len(new_packet)
    while rem >= 255:
        lacing.append(255)
        rem -= 255
    lacing.append(rem)
    header = bytearray(data[page2_off:page2_off + 26])
    header.append(len(lacing))
    new_page2 = bytes(header) + bytes(lacing) + new_packet

    rebuilt = bytearray(data[:page2_off]) + bytearray(new_page2) + bytearray(data[page2_off + p2_len:])
    path.write_bytes(_rewrite_ogg_page_crcs(rebuilt))


class BindingCase(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="taglib_pybind_"))
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)

    def audio(self, name, **kw):
        return make_audio(self.dir / name, **kw)


class TestOpeningClosingAndProperties(BindingCase):
    def test_module_metadata_and_id3v1_genres(self):
        self.assertTrue(issubclass(taglib_pybind.Error, ValueError))
        self.assertRegex(taglib_pybind.TAGLIB_VERSION, r"^2\.\d+\.\d+$")
        self.assertEqual(taglib_pybind.id3v1_genre(0), "Blues")
        self.assertEqual(taglib_pybind.id3v1_genre(17), "Rock")
        self.assertEqual(taglib_pybind.id3v1_genre(191), "Psybient")
        self.assertEqual(taglib_pybind.id3v1_genre(-1), "")
        self.assertEqual(taglib_pybind.id3v1_genre(500), "")

    def test_path_types_and_extension_extraction(self):
        p = self.audio("track.mp3")
        with taglib_pybind.File(str(p)) as f:
            self.assertEqual(f.format, "MP3")
        with taglib_pybind.File(p) as f:
            self.assertEqual(f.format, "MP3")

        class StrPath:
            def __fspath__(self):
                return str(p)

        class BytesPath:
            def __fspath__(self):
                return bytes(p)

        with taglib_pybind.File(StrPath()) as f:
            self.assertEqual(f.format, "MP3")
        self.assertRaises(TypeError, taglib_pybind.File, BytesPath())
        self.assertRaises(TypeError, taglib_pybind.File, bytes(p))
        self.assertRaises(TypeError, taglib_pybind.File, 123)

        # Uppercase filename and ext override
        upper = p.rename(self.dir / "TRACK.MP3")
        with taglib_pybind.File(upper) as f:
            self.assertEqual(f.format, "MP3")
        part = upper.rename(self.dir / "track.mp3.part")
        with taglib_pybind.File(part, ".MP3") as f:
            self.assertEqual(f.format, "MP3")

        # Dot in directory name must not be mistaken for a file extension; relative paths work too
        dotted_dir = self.dir / "v1.0"
        dotted_dir.mkdir()
        no_ext = dotted_dir / "noext"
        no_ext.write_bytes(b"data")
        self.assertRaisesRegex(taglib_pybind.Error, "not an audio format", taglib_pybind.File, no_ext)
        hidden = dotted_dir / ".mp3"
        hidden.write_bytes(b"data")
        self.assertRaisesRegex(taglib_pybind.Error, "not an audio format", taglib_pybind.File, hidden)
        orig_cwd = os.getcwd()
        os.chdir(self.dir)
        self.addCleanup(os.chdir, orig_cwd)
        (self.dir / "plain").write_bytes(b"data")
        self.assertRaisesRegex(taglib_pybind.Error, "not an audio format", taglib_pybind.File, "plain")
        with taglib_pybind.File(part.name, ".mp3") as f:
            self.assertEqual(f.format, "MP3")

    def test_unreadable_and_invalid_files(self):
        self.assertRaises(FileNotFoundError, taglib_pybind.File, self.dir / "gone.mp3")
        self.assertRaises(IsADirectoryError, taglib_pybind.File, self.dir)
        for name, data in (
            ("junk.mp3", b"not audio"),
            ("junk.aac", b"not aac"),
            ("junk.flac", b"fLaC no"),
            ("junk.ogg", b"not ogg"),
            ("junk.opus", b"not opus"),
            ("junk.m4a", b"not mp4"),
            ("junk.mp4", b"not mp4"),
            ("junk.wav", b"not wav"),
            ("x.txt", b"hi"),
        ):
            with self.subTest(name):
                p = self.dir / name
                p.write_bytes(data)
                self.assertRaises(taglib_pybind.Error, taglib_pybind.File, p)

    @unittest.skipIf(os.geteuid() == 0, "root ignores chmod read-only")
    def test_permissions_on_open_and_save(self):
        unreadable = self.audio("unreadable.flac")
        unreadable.chmod(0)
        self.addCleanup(unreadable.chmod, stat.S_IRUSR | stat.S_IWUSR)
        self.assertRaises(PermissionError, taglib_pybind.File, unreadable)

        ro = self.audio("ro.flac")
        ro.chmod(stat.S_IRUSR)
        self.addCleanup(ro.chmod, stat.S_IRUSR | stat.S_IWUSR)
        with taglib_pybind.File(ro) as f:
            self.assertTrue(f.read_only)
            self.assertRaises(PermissionError, f.save)

    def test_close_and_context_manager(self):
        p = self.audio("a.mp3")
        with taglib_pybind.File(p) as f:
            self.assertFalse(f.closed)
            self.assertFalse(f.read_only)
            self.assertGreater(f.length, 0)
        self.assertTrue(f.closed)
        f.close()  # idempotent
        self.assertTrue(f.closed)
        self.assertEqual(f.format, "MP3")  # cached metadata stays readable

        for action in (
            lambda: f.__enter__(),
            lambda: f.read_only,
            lambda: f.length,
            lambda: f.bitrate,
            lambda: f.sample_rate,
            lambda: f.channels,
            lambda: f.flac_md5,
            lambda: f.has_id3v2,
            lambda: f.id3v2_version,
            lambda: f.id3v2_frames(),
            lambda: f.id3v2_remove([]),
            lambda: f.id3v2_add("TIT2", b"\x03x"),
            lambda: f.mp4_items(),
            lambda: f.mp4_set("\xa9nam", ["x"]),
            lambda: f.mp4_remove("\xa9nam"),
            lambda: f.xiph_fields(),
            lambda: f.xiph_set("TITLE", ["x"]),
            lambda: f.xiph_remove("TITLE"),
            lambda: f.save(),
        ):
            with self.assertRaisesRegex(ValueError, "closed file"):
                action()

    def test_audio_properties_across_all_formats(self):
        cases = (
            ("a.mp3", "MP3", 44100, 1),
            ("a.aac", "AAC", 44100, 1),
            ("a.flac", "FLAC", 44100, 1),
            ("a.ogg", "OggVorbis", 44100, 2),
            ("a.opus", "OggOpus", 48000, 1),
            ("a.m4a", "MP4", 44100, 1),
            ("a.mp4", "MP4", 44100, 1),
            ("a.wav", "WAVE", 44100, 1),
        )
        for name, expected_fmt, expected_sr, expected_ch in cases:
            with self.subTest(name):
                p = self.audio(name, seconds=1.0)
                with taglib_pybind.File(p) as f:
                    self.assertEqual(f.format, expected_fmt)
                    self.assertFalse(f.read_only)
                    self.assertAlmostEqual(f.length, 1.0, delta=0.15)
                    self.assertGreater(f.bitrate, 0)
                    self.assertEqual(f.sample_rate, expected_sr)
                    self.assertEqual(f.channels, expected_ch)
                    if expected_fmt == "FLAC":
                        self.assertIsInstance(f.flac_md5, bytes)
                        self.assertEqual(len(f.flac_md5), 16)
                        self.assertNotEqual(f.flac_md5, b"\x00" * 16)
                    else:
                        self.assertIsNone(f.flac_md5)

    def test_flac_blank_md5_returns_none(self):
        p = self.audio("blank.flac")
        data = bytearray(p.read_bytes())
        # STREAMINFO block begins at offset 4 (4-byte header + 34-byte payload; MD5 is bytes 18..34 of payload)
        self.assertEqual(data[:4], b"fLaC")
        data[4 + 4 + 18:4 + 4 + 34] = b"\x00" * 16
        p.write_bytes(bytes(data))
        with taglib_pybind.File(p) as f:
            self.assertIsNone(f.flac_md5)


class TestId3v2Frames(BindingCase):
    def test_all_described_frame_types_and_uncommitted_visibility(self):
        p = self.audio("a.mp3", extra_args=["-id3v2_version", "0"])
        with taglib_pybind.File(p) as f:
            self.assertFalse(f.has_id3v2)
            self.assertIsNone(f.id3v2_version)
            self.assertEqual(f.id3v2_frames(), [])

            f.id3v2_add("TIT2", b"\x03Hello")
            # Frame added to a tagless file is visible in id3v2_frames() before save
            self.assertEqual([fr["id"] for fr in f.id3v2_frames()], ["TIT2"])

            for frame_id, fields in (
                ("TXXX", b"\x03ENERGY\x008\x00extra"),
                ("COMM", b"\x03engnote\x00hi"),
                ("USLT", b"\x03engverse\x00la la"),
                ("GEOB", b"\x03application/octet-stream\x00blob.bin\x00Serato\x00\xde\xad\xbe\xef"),
                ("UFID", b"http://x\x00id-bytes"),
                ("WXXX", b"\x00site\x00https://x"),
                ("WOAR", b"https://y"),
                ("PCNT", b"\x00\x00\x00\x07"),
            ):
                f.id3v2_add(frame_id, fields)
            f.save(4)

            self.assertTrue(f.has_id3v2)
            self.assertEqual(f.id3v2_version, 4)
            frames = {fr["id"]: fr for fr in f.id3v2_frames()}
            self.assertEqual(frames["TIT2"]["text"], ["Hello"])
            self.assertEqual((frames["TXXX"]["description"], frames["TXXX"]["text"]), ("ENERGY", ["8", "extra"]))
            self.assertEqual(
                (frames["COMM"]["language"], frames["COMM"]["description"], frames["COMM"]["text"]),
                (b"eng", "note", "hi"),
            )
            self.assertEqual(
                (frames["USLT"]["language"], frames["USLT"]["description"], frames["USLT"]["text"]),
                (b"eng", "verse", "la la"),
            )
            self.assertEqual(
                (frames["GEOB"]["mime"], frames["GEOB"]["filename"], frames["GEOB"]["description"], frames["GEOB"]["object"]),
                ("application/octet-stream", "blob.bin", "Serato", b"\xde\xad\xbe\xef"),
            )
            self.assertEqual((frames["UFID"]["owner"], frames["UFID"]["identifier"]), ("http://x", b"id-bytes"))
            self.assertEqual((frames["WXXX"]["description"], frames["WXXX"]["url"]), ("site", "https://x"))
            self.assertEqual(frames["WOAR"]["url"], "https://y")
            self.assertEqual(frames["PCNT"]["data"], b"\x00\x00\x00\x07")

    def test_remove_duplicates_order_and_strip_all(self):
        p = self.audio("a.mp3", extra_args=["-id3v2_version", "0"])
        with taglib_pybind.File(p) as f:
            f.id3v2_add("TIT2", b"\x03One")
            f.id3v2_add("TPE1", b"\x03Two")
            f.id3v2_add("TALB", b"\x03Three")
            f.save(4)

            # Empty list is a no-op
            f.id3v2_remove([])
            self.assertEqual(len(f.id3v2_frames()), 3)

            # Duplicate & out-of-order positions must not double-free or mis-index
            f.id3v2_remove([2, 0, 2, 0])
            self.assertEqual([fr["id"] for fr in f.id3v2_frames()], ["TPE1"])

            # Removing last frame strips the ID3v2 tag on save
            f.id3v2_remove([0])
            f.save(4)
            self.assertFalse(f.has_id3v2)
            self.assertIsNone(f.id3v2_version)
            self.assertEqual(f.id3v2_frames(), [])

    def test_id3v2_error_cases(self):
        with taglib_pybind.File(self.audio("a.mp3")) as f:
            self.assertRaises(IndexError, f.id3v2_remove, [-1])
            self.assertRaises(IndexError, f.id3v2_remove, [99])
            self.assertRaises(ValueError, f.id3v2_add, "TO", b"\x03x")
            self.assertRaises(ValueError, f.id3v2_add, "TOOLONG", b"\x03x")
            self.assertRaisesRegex(ValueError, "empty", f.id3v2_add, "TIT2", b"")
            self.assertRaisesRegex(ValueError, "couldn't make", f.id3v2_add, "tit2", b"\x03x")
            self.assertRaisesRegex(ValueError, "couldn't make", f.id3v2_add, "T!@#", b"\x03x")
            self.assertRaises(ValueError, f.save, 2)
            self.assertRaises(ValueError, f.save, 5)
            self.assertRaisesRegex(taglib_pybind.Error, "no Vorbis", f.xiph_set, "A", ["x"])
            self.assertRaisesRegex(taglib_pybind.Error, "no Vorbis", f.xiph_remove, "A")
            self.assertEqual(f.xiph_fields(), [])

        with taglib_pybind.File(self.audio("a.flac")) as flac:
            self.assertFalse(flac.has_id3v2)
            self.assertIsNone(flac.id3v2_version)
            self.assertEqual(flac.id3v2_frames(), [])
            self.assertRaisesRegex(taglib_pybind.Error, "no ID3v2", flac.id3v2_add, "TIT2", b"\x03x")
            self.assertRaisesRegex(taglib_pybind.Error, "no ID3v2", flac.id3v2_remove, [])
            self.assertRaisesRegex(taglib_pybind.Error, "no MP4", flac.mp4_set, "\xa9nam", ["x"])
            self.assertRaisesRegex(taglib_pybind.Error, "no MP4", flac.mp4_remove, "\xa9nam")
            self.assertEqual(flac.mp4_items(), {})

    def test_id3v1_updated_without_adding_and_survives_kept_frames(self):
        p = self.audio("a.mp3", tags={"TITLE": ["Old"]})
        v1 = self.dir / "v1.mp3"
        subprocess.run(
            [FFMPEG, "-v", "error", "-y", "-i", str(p), "-c", "copy", "-write_id3v1", "1", str(v1)],
            check=True,
        )
        for path, has_v1 in ((v1, True), (p, False)):
            with self.subTest(path.name):
                with taglib_pybind.File(path) as f:
                    f.id3v2_remove([i for i, fr in enumerate(f.id3v2_frames()) if fr["id"] == "TIT2"])
                    f.id3v2_add("TIT2", b"\x03New")
                    f.save(3)
                tail = path.read_bytes()[-128:]
                self.assertEqual(tail.startswith(b"TAG"), has_v1)
                if has_v1:
                    self.assertEqual(tail[3:6], b"New")
                self.assertEqual(ID3(path)["TIT2"].text, ["New"])

        # Untouched UTF-16 TIT2 (kept in factory_.originals) must NOT wipe ID3v1 on save
        kept_v1 = self.audio("kept_v1.mp3")
        tags = ID3(kept_v1)
        tags.add(TIT2(encoding=1, text=["KeepMe"]))
        tags.save(v2_version=3, v1=2)
        with taglib_pybind.File(kept_v1) as f:
            f.save(3)
        tail = kept_v1.read_bytes()[-128:]
        self.assertTrue(tail.startswith(b"TAG"))
        self.assertEqual(tail[3:9], b"KeepMe")

    def test_wav_id3v2_and_info_preservation(self):
        p = self.audio("a.wav", tags={"TITLE": ["InfoTitle"]})
        before_bytes = p.read_bytes()
        self.assertIn(b"LIST", before_bytes)
        with taglib_pybind.File(p) as f:
            self.assertFalse(f.has_id3v2)
            self.assertIsNone(f.id3v2_version)
            f.id3v2_add("TIT2", b"\x03Wav ID3")
            self.assertEqual([fr["text"] for fr in f.id3v2_frames()], [["Wav ID3"]])
            f.save(4)
            self.assertTrue(f.has_id3v2)
            self.assertEqual(f.id3v2_version, 4)
        self.assertIn(b"InfoTitle", p.read_bytes())  # RIFF INFO chunk untouched
        with taglib_pybind.File(p) as f:
            self.assertEqual([fr["text"] for fr in f.id3v2_frames()], [["Wav ID3"]])


class TestId3v2PreservationAndVersions(BindingCase):
    def raw_frames(self, path):
        return {(f.FrameID, getattr(f, "desc", "")): f._writeData() for f in ID3(path, translate=False).values()}

    def test_odd_frames_kept_byte_for_byte_in_v24(self):
        p = self.audio("a.mp3")
        tags = ID3(p)
        tags.add(TXXX(encoding=0, desc="priv:traktor4:dmrt", text=["", "\x02\x01binary\x00ish"]))
        tags.add(TCON(encoding=3, text=["(Live) Jazz"]))
        tags.add(TIT2(encoding=1, text=["Terminated"]))
        tags.add(COMM(encoding=3, lang="eng", desc="multi", text=["first\x00second"]))
        tags.add(USLT(encoding=3, lang="eng", desc="lrc", text="line1\x00line2"))
        tags.save(v2_version=4)
        before = self.raw_frames(p)

        with taglib_pybind.File(p) as f:
            # describe()["data"] exposes the original bytes as read
            by_id = {(fr["id"], fr.get("description", "")): fr for fr in f.id3v2_frames()}
            self.assertEqual(by_id[("TXXX", "priv:traktor4:dmrt")]["data"], before[("TXXX", "priv:traktor4:dmrt")])
            f.id3v2_add("TXXX", b"\x03ENERGY\x008")
            f.save(4)

        after = self.raw_frames(p)
        self.assertEqual({k: v for k, v in after.items() if k != ("TXXX", "ENERGY")}, before)
        self.assertEqual(ID3(p)["TCON"].text, ["(Live) Jazz"])

        # Replacing a frame writes the caller's new value while keeping unrelated odd frames
        with taglib_pybind.File(p) as f:
            f.id3v2_remove([i for i, fr in enumerate(f.id3v2_frames()) if fr["id"] == "TCON"])
            f.id3v2_add("TCON", b"\x03Zouk")
            f.save(4)
        self.assertEqual(ID3(p)["TCON"].text, ["Zouk"])
        self.assertEqual(self.raw_frames(p)[("TXXX", "priv:traktor4:dmrt")], before[("TXXX", "priv:traktor4:dmrt")])

    def test_v23_tcon_and_retired_frames(self):
        p = self.audio("a.mp3", extra_args=["-id3v2_version", "3"])
        tags = ID3(p, translate=False)
        tags.add(TCON(encoding=1, text=["(Live) Jazz"]))
        tags.add(TSIZ(encoding=0, text=["123"]))
        tags.add(RVAD(adjustments=[1, 2]))
        tags.add(TRDA(encoding=0, text=["May 1"]))
        tags.add(TYER(encoding=0, text=["1999"]))
        tags.add(TDAT(encoding=0, text=["0105"]))
        tags.add(TIME(encoding=0, text=["1230"]))
        tags.add(TORY(encoding=0, text=["1998"]))
        tags.add(IPLS(encoding=0, people=[["producer", "Alice"]]))
        tags.save(v2_version=3)

        with taglib_pybind.File(p) as f:
            self.assertEqual(f.id3v2_version, 3)
            f.save(3)
        saved_v3 = ID3(p, translate=False)
        self.assertEqual(saved_v3.version, (2, 3, 0))
        self.assertEqual(saved_v3["TCON"].text, ["(Live) Jazz"])
        self.assertEqual(saved_v3["TSIZ"].text, ["123"])
        self.assertIn("RVAD", saved_v3)
        self.assertEqual(saved_v3["TRDA"].text, ["May 1"])
        self.assertEqual(saved_v3["TYER"].text, ["1999"])
        self.assertEqual(saved_v3["TORY"].text, ["1998"])
        self.assertEqual(saved_v3["IPLS"].people, [["producer", "Alice"]])

        # Saving that same file as ID3v2.4 drops retired frames and upgrades TYER -> TDRC
        with taglib_pybind.File(p) as f:
            f.save(4)
        saved_v4 = ID3(p, translate=False)
        self.assertEqual(saved_v4.version, (2, 4, 0))
        self.assertEqual(saved_v4["TCON"].text, ["(Live) Jazz"])
        for retired in ("TSIZ", "RVAD", "TRDA"):
            self.assertNotIn(retired, saved_v4)
        self.assertIn("TDRC", saved_v4)

    def test_v24_to_v23_downgrades_utf8_and_keeps_tcon_and_latin1_binary(self):
        p = self.audio("v4.mp3")
        tags = ID3(p)
        tags.add(TIT2(encoding=2, text=["Café\x00"]))  # UTF-16BE (v2.4-only) with trailing NUL
        tags.add(TCON(encoding=3, text=["(Live) Jazz"]))
        tags.add(TDRC(encoding=1, text=["2020-05-01"]))  # UTF-16 + NUL -> downgrade text frame
        tags.add(TMCL(encoding=1, people=[["guitar", "Bob"]]))
        tags.add(TXXX(encoding=0, desc="priv:traktor4:dmrt", text=["", "\x02\x01bin\x00"]))
        tags.add(COMM(encoding=3, lang="eng", desc="c", text=["a\x00b"]))
        tags.add(USLT(encoding=3, lang="eng", desc="u", text="l1\x00l2"))
        tags.add(WXXX(encoding=3, desc="w", url="https://example.com"))
        tags.add(GEOB(encoding=3, mime="text/plain", filename="a.txt", desc="d", data=b"xyz"))
        tags.add(APIC(encoding=3, mime="image/jpeg", type=3, desc="cover", data=b"\xff\xd8\xff\xe0"))
        tags.save(v2_version=4)
        traktor_before = self.raw_frames(p)[("TXXX", "priv:traktor4:dmrt")]

        with taglib_pybind.File(p) as f:
            f.save(3)

        saved = ID3(p, translate=False)
        self.assertEqual(saved.version, (2, 3, 0))
        # No ID3v2.4-only encoding (2=UTF-16BE, 3=UTF-8) leaked into v2.3 frames
        for frame in saved.values():
            if hasattr(frame, "encoding"):
                self.assertIn(frame.encoding, (0, 1), f"Illegal v2.3 encoding in {frame.FrameID}")
        self.assertEqual(saved["TIT2"].text, ["Café"])
        self.assertEqual(saved["TCON"].text, ["(Live) Jazz"])
        self.assertEqual(saved["TYER"].text, ["2020"])
        self.assertEqual(saved["IPLS"].people, [["guitar", "Bob"]])
        # Raw Traktor TXXX bytes were written verbatim into the v2.3 tag on disk
        with taglib_pybind.File(p) as f:
            by_id = {(fr["id"], fr.get("description", "")): fr for fr in f.id3v2_frames()}
            self.assertEqual(by_id[("TXXX", "priv:traktor4:dmrt")]["data"], traktor_before)

    def test_id3v22_and_unsynchronised_tags(self):
        # Craft a minimal ID3v2.2 tag (TT2 -> TIT2)
        mp3_v22 = self.audio("v22.mp3", extra_args=["-id3v2_version", "0"])
        audio_bytes = mp3_v22.read_bytes()
        payload = b"\x00Legacy"
        frame_v22 = b"TT2" + len(payload).to_bytes(3, "big") + payload
        tag_v22 = b"ID3\x02\x00\x00" + bytes([0, 0, 0, len(frame_v22)]) + frame_v22
        mp3_v22.write_bytes(tag_v22 + audio_bytes)
        with taglib_pybind.File(mp3_v22) as f:
            self.assertEqual(f.id3v2_version, 2)
            self.assertEqual([fr["text"] for fr in f.id3v2_frames()], [["Legacy"]])
            f.save(4)
            self.assertEqual(f.id3v2_version, 4)
            self.assertEqual([fr["text"] for fr in f.id3v2_frames()], [["Legacy"]])

        # Unsynchronised ID3v2.4 tag (header flag bit 7 = 0x80)
        mp3_unsync = self.audio("unsync.mp3", extra_args=["-id3v2_version", "0"])
        body = b"TIT2" + struct.pack(">I", len(payload)) + b"\x00\x00" + payload
        tag_unsync = b"ID3\x04\x00\x80" + bytes([0, 0, 0, len(body)]) + body
        mp3_unsync.write_bytes(tag_unsync + audio_bytes)
        with taglib_pybind.File(mp3_unsync) as f:
            self.assertEqual([fr["text"] for fr in f.id3v2_frames()], [["Legacy"]])
            f.save(4)

    def test_zero_size_id3v2_frame_is_skipped_safely(self):
        # Craft an ID3v2.4 tag with a 0-byte TIT2 frame followed by a valid TPE1 frame
        mp3 = self.audio("z.mp3", extra_args=["-id3v2_version", "0"])
        audio_bytes = mp3.read_bytes()
        zero_frame = b"TIT2" + b"\x00\x00\x00\x00" + b"\x00\x00"
        good_payload = b"\x03Artist"
        good_frame = b"TPE1" + struct.pack(">I", len(good_payload)) + b"\x00\x00" + good_payload
        body = zero_frame + good_frame
        synch_size = bytes([(len(body) >> 21) & 0x7F, (len(body) >> 14) & 0x7F, (len(body) >> 7) & 0x7F, len(body) & 0x7F])
        tag = b"ID3\x04\x00\x00" + synch_size + body
        mp3.write_bytes(tag + audio_bytes)

        with taglib_pybind.File(mp3) as f:
            frames = f.id3v2_frames()
            self.assertEqual([fr["id"] for fr in frames], ["TPE1"])
            self.assertEqual(frames[0]["text"], ["Artist"])
            f.save(4)


class TestMp4Items(BindingCase):
    def test_all_item_types_round_trip(self):
        p = self.audio("a.m4a")
        jpeg = b"\xff\xd8\xff\xe0fake-jpeg"
        png = b"\x89PNG\r\n\x1a\nfake-png"
        with taglib_pybind.File(p) as f:
            f.mp4_set("\xa9nam", ["Title"])
            f.mp4_set("\xa9ART", ["Artist 1", "Artist 2"])
            f.mp4_set("cpil", True)
            f.mp4_set("tmpo", 128)
            f.mp4_set("rtng", 2)
            f.mp4_set("stik", 1)
            f.mp4_set("tvsn", 3_000_000_000)
            f.mp4_set("plID", 10_000_000_000)
            f.mp4_set("trkn", (3, 12))
            f.mp4_set("disk", (1, 2))
            f.mp4_set("----:com.serato.dj:markersv2", [b"YmluYXJ5", b"\x00\x01"])
            f.mp4_set("----:com.apple.iTunes:ENERGY", ["8"])
            f.mp4_set("covr", [(int(MP4Cover.FORMAT_JPEG), jpeg), (int(MP4Cover.FORMAT_PNG), png)])
            f.save()

            items = f.mp4_items()
            self.assertEqual(items["\xa9nam"], ["Title"])
            self.assertEqual(items["\xa9ART"], ["Artist 1", "Artist 2"])
            self.assertIs(items["cpil"], True)
            self.assertEqual(items["tmpo"], 128)
            self.assertEqual(items["rtng"], 2)
            self.assertEqual(items["stik"], 1)
            self.assertEqual(items["tvsn"], 3_000_000_000)
            self.assertEqual(items["plID"], 10_000_000_000)
            self.assertEqual(items["trkn"], (3, 12))
            self.assertEqual(items["disk"], (1, 2))
            self.assertEqual(items["----:com.serato.dj:markersv2"], [b"YmluYXJ5", b"\x00\x01"])
            self.assertEqual(items["----:com.apple.iTunes:ENERGY"], ["8"])
            self.assertEqual(items["covr"], [(13, jpeg), (14, png)])

            f.mp4_remove("cpil")
            f.mp4_remove("nonexistent")
            self.assertNotIn("cpil", f.mp4_items())
            f.save()
            self.assertNotIn("cpil", f.mp4_items())

        m = MP4(p)
        self.assertEqual(m["\xa9nam"], ["Title"])
        self.assertEqual([bytes(c) for c in m["covr"]], [jpeg, png])

    def test_mp4_validation_errors(self):
        with taglib_pybind.File(self.audio("a.m4a")) as f:
            # Unsupported value types
            self.assertRaises(TypeError, f.mp4_set, "\xa9nam", 1.5)
            self.assertRaises(TypeError, f.mp4_set, "\xa9nam", None)
            # Byte / UInt / Int / LongLong range checks
            self.assertRaises(ValueError, f.mp4_set, "rtng", -1)
            self.assertRaises(ValueError, f.mp4_set, "rtng", 256)
            self.assertRaises(ValueError, f.mp4_set, "tvsn", -1)
            self.assertRaises(ValueError, f.mp4_set, "tvsn", 2 ** 32)
            self.assertRaises(ValueError, f.mp4_set, "plID", 2 ** 63)
            self.assertRaises(ValueError, f.mp4_set, "tmpo", 2 ** 31)
            self.assertRaises(ValueError, f.mp4_set, "tmpo", -(2 ** 31) - 1)
            # IntPair tuple validation
            self.assertRaises(TypeError, f.mp4_set, "trkn", (1,))
            self.assertRaises(TypeError, f.mp4_set, "trkn", (1, 2, 3))
            self.assertRaises(TypeError, f.mp4_set, "trkn", (1, "2"))
            self.assertRaises(TypeError, f.mp4_set, "trkn", (True, 2))
            self.assertRaises(ValueError, f.mp4_set, "trkn", (2 ** 31, 1))
            # List element validation
            self.assertRaises(TypeError, f.mp4_set, "\xa9nam", [123])
            self.assertRaises(TypeError, f.mp4_set, "----:a:b", [b"ok", "bad"])
            # covr validation
            self.assertRaises(TypeError, f.mp4_set, "covr", [b"not-tuple"])
            self.assertRaises(TypeError, f.mp4_set, "covr", [(13,)])
            self.assertRaises(TypeError, f.mp4_set, "covr", [(13, "not-bytes")])
            self.assertRaises(TypeError, f.mp4_set, "covr", [(True, b"data")])
            self.assertRaises(ValueError, f.mp4_set, "covr", [(256, b"data")])
            self.assertRaises(ValueError, f.mp4_set, "covr", [(-1, b"data")])


class TestOggAndFlacXiphComments(BindingCase):
    def test_ogg_and_opus_exact_preservation_and_edits(self):
        for ext, kind in ((".ogg", OggVorbis), (".opus", OggOpus)):
            with self.subTest(ext):
                p = self.audio(f"a{ext}")
                tags = kind(p)
                tags["serato_markers2"] = [PADDED]
                tags["Energy"] = ["7"]
                tags["Multi"] = ["a", "b"]
                tags.save()

                with taglib_pybind.File(p) as f:
                    fields = f.xiph_fields()
                    self.assertIn(("serato_markers2", PADDED), fields)
                    self.assertIn(("Multi", "a"), fields)
                    self.assertIn(("Multi", "b"), fields)
                    f.xiph_set("ENERGY", ["8", "9"])
                    f.xiph_set("MULTI", [])  # empty list removes field
                    f.xiph_remove("NOT_THERE")
                    f.save()
                    self.assertEqual(f.xiph_fields()[-2:], [("ENERGY", "8"), ("ENERGY", "9")])

                tags = kind(p)
                self.assertEqual(tags["serato_markers2"], [PADDED])
                self.assertEqual(tags["energy"], ["8", "9"])
                self.assertNotIn("multi", tags)
                self.assertEqual([k for k in tags.keys() if k.lower() == "serato_markers2"], ["serato_markers2"])

    def test_ogg_picture_comment_kept(self):
        p = self.audio("a.ogg")
        pic = Picture()
        pic.type, pic.mime, pic.data = 3, "image/png", b"\x89PNG not really"
        tags = OggVorbis(p)
        tags["metadata_block_picture"] = [base64.b64encode(pic.write()).decode()]
        tags.save()
        with taglib_pybind.File(p) as f:
            f.xiph_set("GENRE", ["Zouk"])
            f.save()
        self.assertEqual(OggVorbis(p)["metadata_block_picture"], tags["metadata_block_picture"])

    def test_ogg_malformed_comment_packets_and_edge_cases(self):
        # 1. Truncated vendor length
        p = self.audio("short.ogg")
        _rewrite_single_page_ogg_comment(p, b"\x03vorbis" + struct.pack("<I", 10 ** 6))
        self.assertRaisesRegex(taglib_pybind.Error, "cut short", taglib_pybind.File, p)

        # 2. Integer-overflow vendor length (0xFFFFFFFF)
        p_ovf = self.audio("ovf.ogg")
        _rewrite_single_page_ogg_comment(p_ovf, b"\x03vorbis" + struct.pack("<I", 0xFFFFFFFF) + b"abc\x01")
        self.assertRaisesRegex(taglib_pybind.Error, "cut short", taglib_pybind.File, p_ovf)

        # 3. Huge comment count (0xFFFFFFFF)
        p_cnt = self.audio("cnt.ogg")
        _rewrite_single_page_ogg_comment(
            p_cnt, b"\x03vorbis" + struct.pack("<I", 1) + b"v" + struct.pack("<I", 0xFFFFFFFF) + b"\x01"
        )
        self.assertRaisesRegex(taglib_pybind.Error, "cut short", taglib_pybind.File, p_cnt)

        # 4. Bad prefix in packet 1 (must still be valid enough for Vorbis::File::isValid or fail cleanly)
        p_bad = self.audio("bad_prefix.ogg")
        _rewrite_single_page_ogg_comment(p_bad, b"\x03NOTVOR" + b"\x00" * 16)
        self.assertRaises(taglib_pybind.Error, taglib_pybind.File, p_bad)

        # 5. Entry without '=' and invalid UTF-8 bytes in key & value survive save verbatim
        p_raw = self.audio("raw.ogg")
        entry_no_eq = b"MALFORMED_NO_EQUALS"
        entry_bad_utf8 = b"BAD\xffKEY=val\xfeue"
        pkt = (
            b"\x03vorbis"
            + struct.pack("<I", 4) + b"vend"
            + struct.pack("<I", 2)
            + struct.pack("<I", len(entry_no_eq)) + entry_no_eq
            + struct.pack("<I", len(entry_bad_utf8)) + entry_bad_utf8
            + b"\x01"
        )
        _rewrite_single_page_ogg_comment(p_raw, pkt)
        with taglib_pybind.File(p_raw) as f:
            fields = f.xiph_fields()
            self.assertEqual(fields[0], ("MALFORMED_NO_EQUALS", ""))
            self.assertEqual(fields[1], ("BAD\ufffdKEY", "val\ufffdue"))
            # Removing a name matching the no-'=' entry must NOT delete it
            f.xiph_remove("MALFORMED_NO_EQUALS")
            f.xiph_set("TITLE", ["Clean"])
            f.save()
        raw_after = p_raw.read_bytes()
        self.assertIn(struct.pack("<I", len(entry_no_eq)) + entry_no_eq, raw_after)
        self.assertIn(struct.pack("<I", len(entry_bad_utf8)) + entry_bad_utf8, raw_after)

    def test_xiph_name_validation_boundaries(self):
        with taglib_pybind.File(self.audio("a.ogg")) as f:
            for bad in ("", "A=B", "café", "\x1fCTRL", "TILDE~"):
                with self.subTest(bad=bad):
                    self.assertRaises(ValueError, f.xiph_set, bad, ["x"])
                    self.assertRaises(ValueError, f.xiph_remove, bad)
            # Boundary legal Vorbis comment chars: 0x20 (space) and 0x7D ('}')
            for good in (" ", "}", "VALID_NAME-09"):
                with self.subTest(good=good):
                    f.xiph_set(good, ["ok"])
            f.save()
            names = [k for k, _ in f.xiph_fields()]
            self.assertIn(" ", names)
            self.assertIn("}", names)

    def test_flac_comments_pictures_and_padding(self):
        p = self.audio("a.flac")
        tags = FLAC(p)
        pic = Picture()
        pic.type, pic.mime, pic.data = 3, "image/jpeg", b"\xff\xd8 jpeg-ish"
        tags.add_picture(pic)
        tags["serato_markers_v2"] = ["YXBwbGljYXRpb24="]
        tags.save()

        with taglib_pybind.File(p) as f:
            self.assertIn(("SERATO_MARKERS_V2", "YXBwbGljYXRpb24="), f.xiph_fields())
            f.xiph_set("genre", ["Zouk", "Kompa"])
            f.xiph_remove("NOT_THERE")
            f.save()
            self.assertIn(("GENRE", "Zouk"), f.xiph_fields())
            self.assertIn(("GENRE", "Kompa"), f.xiph_fields())
            f.xiph_set("GENRE", [])
            f.save()
            self.assertNotIn("GENRE", [k for k, _ in f.xiph_fields()])

        tags = FLAC(p)
        self.assertEqual([x.data for x in tags.pictures], [b"\xff\xd8 jpeg-ish"])
        self.assertEqual(tags["serato_markers_v2"], ["YXBwbGljYXRpb24="])
        self.assertNotIn("genre", tags)


if __name__ == "__main__":
    unittest.main()
