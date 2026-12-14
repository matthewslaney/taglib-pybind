"""End-to-end tests: multi-format round-trips, audio integrity, patch verification, Unicode, and concurrency."""
import base64
import shutil
import struct
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from mutagen.flac import FLAC, Picture
from mutagen.id3 import ID3, TCON, TIT2, TXXX
from mutagen.mp4 import MP4, MP4Cover
from mutagen.oggopus import OggOpus
from mutagen.oggvorbis import OggVorbis

import taglib_pybind
from tests.support import assert_decodes, audio_md5, make_audio, ogg_pages, raw_id3v2, tiny_png

SERATO_OGG = "\x01\x01AQFDT0xPUgAAAAAEAP8=" + "\x00" * 64


class E2ECase(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="taglib_pybind_e2e_"))
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)

    def audio(self, name, **kw):
        return make_audio(self.dir / name, **kw)

    def assert_audio_unchanged(self, path, md5):
        """The stored audio packets of every stream are the same, and the file still decodes."""
        self.assertEqual(audio_md5(path), md5)
        assert_decodes(path)


class TestEndToEndRoundTrips(E2ECase):
    def test_audio_md5_invariant_across_all_formats_and_multiple_saves(self):
        """Every format must preserve audio packets bit-for-bit across each of several tag edits."""
        formats = (".mp3", ".aac", ".flac", ".ogg", ".opus", ".m4a", ".mp4", ".wav")
        for ext in formats:
            with self.subTest(ext):
                p = self.audio(f"track{ext}", seconds=0.5)
                before_md5 = audio_md5(p)

                for cycle in (1, 2, 3):
                    with taglib_pybind.File(p) as f:
                        if ext in (".mp3", ".aac", ".wav"):
                            f.id3v2_remove([i for i, fr in enumerate(f.id3v2_frames()) if fr["id"] == "TIT2"])
                            f.id3v2_add("TIT2", b"\x03" + (f"Cycle {cycle}" * (1 if cycle < 3 else 500)).encode())
                            f.save(3 if cycle == 1 else 4)
                        elif ext in (".m4a", ".mp4"):
                            f.mp4_set("\xa9nam", [f"Cycle {cycle}" * (1 if cycle < 3 else 500)])
                            f.mp4_set("tmpo", 120 + cycle)
                            f.save()
                        else:
                            f.xiph_set("TITLE", [f"Cycle {cycle}" * (1 if cycle < 3 else 500)])
                            f.save()
                    self.assert_audio_unchanged(p, before_md5)

                # Fresh reopen confirms final state persisted on disk
                with taglib_pybind.File(p) as f:
                    if ext in (".mp3", ".aac", ".wav"):
                        titles = [fr["text"] for fr in f.id3v2_frames() if fr["id"] == "TIT2"]
                        self.assertEqual(titles, [["Cycle 3" * 500]])
                    elif ext in (".m4a", ".mp4"):
                        items = f.mp4_items()
                        self.assertEqual((items["\xa9nam"], items["tmpo"]), (["Cycle 3" * 500], 123))
                    else:
                        self.assertIn(("TITLE", "Cycle 3" * 500), f.xiph_fields())

    def test_ogg_last_page_straddling_rfind_buffer_boundary(self):
        """patches/0001: File::rfind finds 'OggS' when it spans two of its 1024-byte buffers.

        rfind reads backwards in 1024-byte windows starting at EOF + 4, so the boundaries are at EOF + 4 - 1024k. A
        last page starting 1024k - 3, - 2 or - 1 bytes before EOF has its 'OggS' split 'O|ggS', 'Og|gS' or
        'Ogg|S'. Bytes after the last page (no 'OggS' in them) put the page there; without the patch TagLib takes
        the previous page as the last and reports a shorter length."""
        for ext in (".ogg", ".opus"):
            with self.subTest(ext):
                base = self.audio(f"boundary{ext}", seconds=0.6)
                data = base.read_bytes()
                pages = ogg_pages(data)
                last_offset, last = pages[-1]
                previous_granule = pages[-2][1].granule
                if ext == ".ogg":
                    rate, pre_skip = struct.unpack_from("<I", pages[0][1].body, 12)[0], 0
                else:
                    rate, pre_skip = 48000, struct.unpack_from("<H", pages[0][1].body, 10)[0]
                expected = (last.granule - pre_skip) / rate
                # the test can only tell the pages apart if they end at different times
                self.assertGreater(expected - (max(previous_granule, 0) - pre_skip) / rate, 0.01)

                tail = len(data) - last_offset
                k = (tail + 3 + 1023) // 1024
                for split in (1, 2, 3):  # bytes of 'OggS' before the boundary
                    with self.subTest(ext=ext, split=split):
                        p = self.dir / f"split{split}{ext}"
                        p.write_bytes(data + b"\x00" * (1024 * k - 4 + split - tail))
                        self.assertEqual(p.stat().st_size - last_offset, 1024 * k - 4 + split)
                        with taglib_pybind.File(p) as f:
                            self.assertAlmostEqual(f.length, expected, delta=0.002)

    def test_dj_library_interop_workflow(self):
        """Simulate editing DJ metadata alongside Serato/Traktor/iTunes blobs across formats."""
        # 1. MP3 with Traktor binary TXXX, "(Live) Jazz" TCON, UTF-16 TIT2, and ID3v1
        mp3 = self.audio("dj.mp3")
        mp3_md5 = audio_md5(mp3)
        t = ID3(mp3)
        t.add(TXXX(encoding=0, desc="priv:traktor4:dmrt", text=["", "\x02\x01cue-blob\x00\xff"]))
        t.add(TCON(encoding=1, text=["(Live) Electronic"]))
        t.add(TIT2(encoding=1, text=["Club Mix"]))
        t.save(v2_version=3, v1=2)
        frames_before = raw_id3v2(mp3.read_bytes())[1]

        with taglib_pybind.File(mp3) as f:
            f.id3v2_add("TXXX", b"\x03ENERGY\x009")
            f.save(3)
        frames_after = raw_id3v2(mp3.read_bytes())[1]
        # Compare the stored frames (the fixture has zero flags), plus the new one converted to UTF-16 for ID3v2.3.
        # TagLib's ID3v2.3 writer makes a new TCON frame, at the end of the tag, from the old one's text.
        new = [fr for fr in frames_after if fr not in frames_before and fr[0] != "TCON"]
        self.assertEqual([fr[0] for fr in new], ["TXXX"])
        self.assertEqual([fr for fr in frames_after if fr not in new and fr[0] != "TCON"],
                         [fr for fr in frames_before if fr[0] != "TCON"])
        self.assertEqual(ID3(mp3)["TCON"].text, ["(Live) Electronic"])
        self.assertEqual(ID3(mp3)["TXXX:ENERGY"].text, ["9"])
        self.assertEqual(mp3.read_bytes()[-125:-117], b"Club Mix")
        self.assert_audio_unchanged(mp3, mp3_md5)

        # 2. Ogg Opus with Serato NUL-padded markers + cover art
        opus = self.audio("dj.opus")
        opus_md5 = audio_md5(opus)
        pic = Picture()
        pic.type, pic.mime, pic.data = 3, "image/png", tiny_png(64, 64)
        ot = OggOpus(opus)
        ot["serato_markers2"] = [SERATO_OGG]
        ot["metadata_block_picture"] = [base64.b64encode(pic.write()).decode()]
        ot.save()

        with taglib_pybind.File(opus) as f:
            f.xiph_set("BPM", ["128"])
            f.save()
        ot2 = OggOpus(opus)
        self.assertEqual(ot2["serato_markers2"], [SERATO_OGG])
        self.assertEqual(ot2["metadata_block_picture"], ot["metadata_block_picture"])
        self.assertEqual(ot2["bpm"], ["128"])
        self.assertEqual(audio_md5(opus), opus_md5)

        # 3. M4A with large cover art + Serato binary atom + iTunes metadata
        m4a = self.audio("dj.m4a")
        m4a_md5 = audio_md5(m4a)
        big_png = tiny_png(256, 256, noise=True)  # 64 KiB
        with taglib_pybind.File(m4a) as f:
            f.mp4_set("covr", [(int(MP4Cover.FORMAT_PNG), big_png)])
            f.mp4_set("----:com.serato.dj:markersv2", [b"\x01\x02\x00" * 100])
            f.mp4_set("tmpo", 126)
            f.save()
        with taglib_pybind.File(m4a) as f:
            f.mp4_set("\xa9gen", ["House"])
            f.save()
        m4 = MP4(m4a)
        self.assertEqual(bytes(m4["covr"][0]), big_png)
        self.assertEqual(m4["----:com.serato.dj:markersv2"], [b"\x01\x02\x00" * 100])
        self.assertEqual((m4["tmpo"], m4["\xa9gen"]), ([126], ["House"]))
        self.assertEqual(audio_md5(m4a), m4a_md5)

    def test_unicode_paths_unicode_values_and_large_ogg_comment_packet(self):
        big_payload = "🎵" * 40_000  # 160 KiB UTF-8 spanning many Ogg pages
        for ext in (".mp3", ".flac", ".ogg", ".opus", ".m4a", ".wav"):
            with self.subTest(ext):
                p = self.audio(f"café_日本語_🎵{ext}")
                before = audio_md5(p)
                val = "Björk — 東京 🎶"
                with taglib_pybind.File(p) as f:
                    if ext in (".mp3", ".wav"):
                        f.id3v2_add("TIT2", b"\x03" + val.encode("utf-8"))
                        f.save(4)
                    elif ext == ".m4a":
                        f.mp4_set("\xa9nam", [val])
                        f.save()
                    else:
                        f.xiph_set("TITLE", [val])
                        if ext in (".ogg", ".opus"):
                            f.xiph_set("LARGE", [big_payload])
                        f.save()
                with taglib_pybind.File(p) as f:
                    if ext in (".mp3", ".wav"):
                        self.assertIn([val], [fr["text"] for fr in f.id3v2_frames() if fr["id"] == "TIT2"])
                    elif ext == ".m4a":
                        self.assertEqual(f.mp4_items()["\xa9nam"], [val])
                    else:
                        self.assertIn(("TITLE", val), f.xiph_fields())
                        if ext in (".ogg", ".opus"):
                            self.assertIn(("LARGE", big_payload), f.xiph_fields())
                self.assert_audio_unchanged(p, before)

    def test_concurrent_multithreaded_saves(self):
        """Exercise GIL release during save() across multiple worker threads simultaneously."""
        specs = [
            (self.audio(f"t{i}.mp3"), "mp3", i) for i in range(4)
        ] + [
            (self.audio(f"t{i}.flac"), "flac", i) for i in range(4)
        ] + [
            (self.audio(f"t{i}.ogg"), "ogg", i) for i in range(4)
        ] + [
            (self.audio(f"t{i}.m4a"), "m4a", i) for i in range(4)
        ]
        before_md5 = {p: audio_md5(p) for p, _, _ in specs}

        def worker(spec):
            path, kind, idx = spec
            with taglib_pybind.File(path) as f:
                if kind == "mp3":
                    f.id3v2_add("TXXX", f"\x03WORKER\x00{idx}".encode())
                    f.save(4)
                elif kind == "m4a":
                    f.mp4_set("\xa9nam", [f"worker-{idx}"])
                    f.save()
                else:
                    f.xiph_set("WORKER", [str(idx)])
                    f.save()

        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(worker, specs))

        for path, kind, idx in specs:
            self.assert_audio_unchanged(path, before_md5[path])
            if kind == "mp3":
                self.assertEqual(ID3(path)["TXXX:WORKER"].text, [str(idx)])
            elif kind == "m4a":
                self.assertEqual(MP4(path)["\xa9nam"], [f"worker-{idx}"])
            elif kind == "flac":
                self.assertEqual(FLAC(path)["worker"], [str(idx)])
            else:
                self.assertEqual(OggVorbis(path)["worker"], [str(idx)])


if __name__ == "__main__":
    unittest.main()
