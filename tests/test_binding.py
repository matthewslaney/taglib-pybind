"""What the binding keeps exactly as other apps wrote it, and how it fails."""
import os
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

from mutagen.flac import FLAC, Picture
from mutagen.id3 import ID3, TCON, TIT2, TSIZ, TXXX, TYER
from mutagen.mp3 import MP3
from mutagen.oggopus import OggOpus
from mutagen.oggvorbis import OggVorbis

import taglib_pybind
from tests.support import FFMPEG, audio_md5, make_audio

PADDED = "\x01\x01AQFDT0xPUgAAAAAEAP8=" + "\x00" * 40  # how Serato pads its Ogg cue data


class BindingCase(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="taglib_pybind_"))
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)

    def audio(self, name, **kw):
        return make_audio(self.dir / name, **kw)


class TestOggComments(BindingCase):
    def test_other_apps_fields_stay_byte_for_byte(self):
        for ext, kind in ((".ogg", OggVorbis), (".opus", OggOpus)):
            with self.subTest(ext):
                p = self.audio(f"a{ext}")
                tags = kind(p)
                tags["serato_markers2"] = [PADDED]
                tags["Energy"] = ["7"]
                tags.save()
                before = audio_md5(p, FFMPEG)
                f = taglib_pybind.File(str(p))
                self.assertIn(("serato_markers2", PADDED), f.xiph_fields())
                f.xiph_set("ENERGY", ["8"])
                f.save()
                tags = kind(p)
                self.assertEqual(tags["serato_markers2"], [PADDED])  # zero bytes and all
                self.assertEqual(tags["energy"], ["8"])
                self.assertEqual([k for k in tags.keys() if k.lower() == "serato_markers2"], ["serato_markers2"])
                self.assertEqual(audio_md5(p, FFMPEG), before)
                self.assertEqual(f.xiph_fields()[-1], ("ENERGY", "8"))  # read again after saving

    def test_a_picture_in_the_comments_is_kept(self):
        p = self.audio("a.ogg")
        pic = Picture()
        pic.type, pic.mime, pic.data = 3, "image/png", b"\x89PNG not really"
        tags = OggVorbis(p)
        tags["metadata_block_picture"] = [__import__("base64").b64encode(pic.write()).decode()]
        tags.save()
        f = taglib_pybind.File(str(p))
        f.xiph_set("GENRE", ["Zouk"])
        f.save()
        self.assertEqual(OggVorbis(p)["metadata_block_picture"], tags["metadata_block_picture"])

    def test_a_damaged_comment_packet_is_refused(self):
        p = self.audio("a.ogg")
        tags = OggVorbis(p)
        tags["x"] = ["y" * 300]
        tags.save()
        data = bytearray(p.read_bytes())
        at = data.index(b"\x03vorbis", 40) + 7  # the comment packet, after the identification packet
        data[at:at + 4] = (10 ** 6).to_bytes(4, "little")  # a vendor string longer than the packet
        p.write_bytes(bytes(data))
        self.assertRaisesRegex(taglib_pybind.Error, "cut short", taglib_pybind.File, str(p))

    def test_names_must_be_valid(self):
        f = taglib_pybind.File(str(self.audio("a.ogg")))
        for name in ("", "A=B", "café"):
            with self.subTest(name=name):
                self.assertRaises(ValueError, f.xiph_set, name, ["x"])


class TestFlac(BindingCase):
    def test_pictures_and_padding_survive_a_save(self):
        p = self.audio("a.flac")
        tags = FLAC(p)
        pic = Picture()
        pic.type, pic.mime, pic.data = 3, "image/jpeg", b"\xff\xd8 jpeg-ish"
        tags.add_picture(pic)
        tags["serato_markers_v2"] = ["YXBwbGljYXRpb24="]
        tags.save()
        f = taglib_pybind.File(str(p))
        self.assertIn(("SERATO_MARKERS_V2", "YXBwbGljYXRpb24="), f.xiph_fields())
        f.xiph_set("GENRE", ["Zouk"])
        f.xiph_remove("NOT_THERE")
        f.save()
        tags = FLAC(p)
        self.assertEqual([x.data for x in tags.pictures], [b"\xff\xd8 jpeg-ish"])
        self.assertEqual((tags["serato_markers_v2"], tags["genre"]), (["YXBwbGljYXRpb24="], ["Zouk"]))


class TestId3(BindingCase):
    def test_an_id3v1_tag_is_updated_and_no_other_is_added(self):
        p = self.audio("a.mp3", tags={"TITLE": ["Old"]})
        subprocess.run([FFMPEG, "-v", "error", "-y", "-i", str(p), "-c", "copy", "-write_id3v1", "1",
                        str(self.dir / "v1.mp3")], check=True)
        for name, has_v1 in (("v1.mp3", True), ("a.mp3", False)):
            with self.subTest(name):
                f = taglib_pybind.File(str(self.dir / name))
                f.id3v2_remove([i for i, fr in enumerate(f.id3v2_frames()) if fr["id"] == "TIT2"])
                f.id3v2_add("TIT2", b"\x03New")
                f.save(3)
                tail = (self.dir / name).read_bytes()[-128:]
                self.assertEqual(tail.startswith(b"TAG"), has_v1)
                if has_v1:
                    self.assertEqual(tail[3:6], b"New")
                self.assertEqual(ID3(self.dir / name)["TIT2"].text, ["New"])

    def test_frames_are_described(self):
        p = self.audio("a.mp3", extra_args=["-id3v2_version", "0"])
        f = taglib_pybind.File(str(p))
        self.assertIsNone(f.id3v2_version)
        self.assertFalse(f.has_id3v2)
        for frame_id, fields in (("TXXX", b"\x03ENERGY\x008"), ("COMM", b"\x03engnote\x00hi"),
                                 ("USLT", b"\x03eng\x00la la"), ("UFID", b"http://x\x00id"),
                                 ("WXXX", b"\x00site\x00https://x"), ("WOAR", b"https://y"), ("PCNT", b"\x00\x00\x00\x07")):
            f.id3v2_add(frame_id, fields)
        f.save(4)
        frames = {fr["id"]: fr for fr in f.id3v2_frames()}
        self.assertEqual(f.id3v2_version, 4)
        self.assertEqual((frames["TXXX"]["description"], frames["TXXX"]["text"]), ("ENERGY", ["8"]))
        self.assertEqual((frames["COMM"]["language"], frames["COMM"]["text"]), (b"eng", "hi"))
        self.assertEqual(frames["USLT"]["text"], "la la")
        self.assertEqual(frames["UFID"]["identifier"], b"id")
        self.assertEqual((frames["WXXX"]["url"], frames["WOAR"]["url"]), ("https://x", "https://y"))
        self.assertEqual(frames["PCNT"]["data"], b"\x00\x00\x00\x07")  # a frame without its own entry: its bytes

    def test_bad_requests_are_refused(self):
        f = taglib_pybind.File(str(self.audio("a.mp3")))
        self.assertRaises(IndexError, f.id3v2_remove, [5])
        self.assertRaises(ValueError, f.id3v2_add, "TOOLONG", b"")
        self.assertRaises(ValueError, f.save, 2)
        flac = taglib_pybind.File(str(self.audio("a.flac")))
        self.assertEqual(flac.id3v2_frames(), [])
        self.assertRaisesRegex(taglib_pybind.Error, "no ID3v2", flac.id3v2_add, "TIT2", b"\x03x")
        self.assertRaisesRegex(taglib_pybind.Error, "no MP4", flac.mp4_set, "\xa9nam", ["x"])
        self.assertRaisesRegex(taglib_pybind.Error, "no MP4", flac.mp4_remove, "\xa9nam")
        self.assertEqual(flac.mp4_items(), {})
        self.assertRaisesRegex(taglib_pybind.Error, "no Vorbis", f.xiph_set, "A", ["x"])
        self.assertEqual(f.xiph_fields(), [])

    def test_a_wav_files_id3_tag(self):
        p = self.audio("a.wav")
        f = taglib_pybind.File(str(p))
        f.id3v2_add("TIT2", b"\x03Wav title")
        f.save(4)
        self.assertEqual([fr["text"] for fr in taglib_pybind.File(str(p)).id3v2_frames()], [["Wav title"]])

    def test_an_aac_file(self):
        p = self.dir / "a.aac"
        subprocess.run([FFMPEG, "-v", "error", "-f", "lavfi", "-i", "sine=d=0.5", "-c:a", "aac", "-f", "adts", str(p)],
                       check=True)
        f = taglib_pybind.File(str(p))
        self.assertEqual(f.format, "AAC")
        self.assertGreater(f.length, 0.3)


class TestFramesKeptAsRead(BindingCase):
    """Frames the caller doesn't change are written back byte for byte, though TagLib would render them otherwise."""

    def raw_frames(self, p):
        return {(f.FrameID, getattr(f, "desc", "")): f._writeData() for f in ID3(p, translate=False).values()}

    def test_other_apps_odd_frames_stay_byte_for_byte(self):
        p = self.audio("a.mp3")
        tags = ID3(p)
        tags.add(TXXX(encoding=0, desc="priv:traktor4:dmrt", text=["", "\x02\x01binary\x00ish"]))  # Traktor's
        tags.add(TCON(encoding=3, text=["(Live) Jazz"]))  # reads as ID3v1 numbers to TagLib
        tags.add(TIT2(encoding=1, text=["Terminated"]))  # UTF-16 with a closing zero, which TagLib drops
        tags.save(v2_version=4)
        before = self.raw_frames(p)
        f = taglib_pybind.File(str(p))
        f.id3v2_add("TXXX", b"\x03ENERGY\x008")
        f.save(4)
        after = self.raw_frames(p)
        self.assertEqual({k: v for k, v in after.items() if k != ("TXXX", "ENERGY")}, before)
        self.assertEqual(ID3(p)["TCON"].text, ["(Live) Jazz"])
        f = taglib_pybind.File(str(p))  # a frame the caller replaces is written as given
        f.id3v2_remove([i for i, fr in enumerate(f.id3v2_frames()) if fr["id"] == "TCON"])
        f.id3v2_add("TCON", b"\x03Zouk")
        f.save(4)
        self.assertEqual(ID3(p)["TCON"].text, ["Zouk"])
        self.assertEqual(self.raw_frames(p)[("TXXX", "priv:traktor4:dmrt")], before[("TXXX", "priv:traktor4:dmrt")])

    def test_frames_id3v24_retired_stay_in_a_v23_tag(self):
        p = self.audio("a.mp3", extra_args=["-id3v2_version", "3"])
        tags = ID3(p, translate=False)
        tags.add(TSIZ(encoding=0, text=["123"]))
        tags.add(TYER(encoding=0, text=["1999"]))
        tags.save(v2_version=3)
        f = taglib_pybind.File(str(p))
        f.save(3)
        tags = ID3(p, translate=False)
        self.assertEqual((tags.version, tags["TSIZ"].text, tags["TYER"].text), ((2, 3, 0), ["123"], ["1999"]))


class TestMp4(BindingCase):
    def test_item_types(self):
        p = self.audio("a.m4a")
        f = taglib_pybind.File(str(p))
        for name, value in (("\xa9nam", ["Title"]), ("cpil", True), ("tmpo", 128), ("trkn", (3, 12)),
                            ("----:com.serato.dj:markersv2", [b"YmluYXJ5"])):
            f.mp4_set(name, value)
        f.save()
        items = f.mp4_items()
        self.assertEqual((items["\xa9nam"], items["cpil"], items["tmpo"], items["trkn"]),
                         (["Title"], True, 128, (3, 12)))
        self.assertEqual(items["----:com.serato.dj:markersv2"], [b"YmluYXJ5"])
        f.mp4_remove("cpil")
        self.assertNotIn("cpil", f.mp4_items())
        self.assertRaises(TypeError, f.mp4_set, "\xa9nam", 1.5)


class TestOpeningAndSaving(BindingCase):
    def test_files_that_cant_be_read(self):
        self.assertRaises(FileNotFoundError, taglib_pybind.File, str(self.dir / "gone.mp3"))
        for name, data in (("junk.mp3", b"not audio"), ("junk.flac", b"fLaC no"), ("x.txt", b"hi")):
            with self.subTest(name):
                (self.dir / name).write_bytes(data)
                self.assertRaises(taglib_pybind.Error, taglib_pybind.File, str(self.dir / name))
        self.assertTrue(issubclass(taglib_pybind.Error, ValueError))

    def test_a_file_named_for_another_format(self):
        p = self.audio("a.mp3")
        part = p.rename(self.dir / "a.mp3.part")
        self.assertEqual(taglib_pybind.File(str(part), ".mp3").format, "MP3")

    @unittest.skipIf(os.geteuid() == 0, "root can write anything")
    def test_a_read_only_file_is_refused_on_saving(self):
        p = self.audio("a.flac")
        p.chmod(stat.S_IRUSR)
        self.addCleanup(p.chmod, stat.S_IRUSR | stat.S_IWUSR)
        f = taglib_pybind.File(str(p))
        self.assertTrue(f.read_only)
        self.assertRaises(PermissionError, f.save)

    def test_audio_properties_and_genres(self):
        f = taglib_pybind.File(str(self.audio("a.mp3", seconds=1.0)))
        self.assertAlmostEqual(f.length, 1.0, delta=0.1)
        self.assertEqual((f.sample_rate, f.channels), (44100, 1))
        self.assertIsNone(f.flac_md5)
        self.assertEqual((taglib_pybind.id3v1_genre(17), taglib_pybind.id3v1_genre(500)), ("Rock", ""))
        self.assertRegex(taglib_pybind.TAGLIB_VERSION, r"^2\.\d+\.\d+$")
        self.assertGreater(MP3(f"{self.dir}/a.mp3").info.length, 0)


if __name__ == "__main__":
    unittest.main()
