"""End-to-end tests: multi-format round-trips, audio integrity, patch verification, Unicode, and concurrency."""
import base64
import shutil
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
from tests.support import FFMPEG, audio_md5, make_audio

SERATO_OGG = "\x01\x01AQFDT0xPUgAAAAAEAP8=" + "\x00" * 64


class E2ECase(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="taglib_pybind_e2e_"))
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)

    def audio(self, name, **kw):
        return make_audio(self.dir / name, **kw)


class TestEndToEndRoundTrips(E2ECase):
    def test_audio_md5_invariant_across_all_formats_and_multiple_saves(self):
        """Every format must preserve audio packets bit-for-bit across multi-cycle tag edits."""
        formats = (".mp3", ".aac", ".flac", ".ogg", ".opus", ".m4a", ".mp4", ".wav")
        for ext in formats:
            with self.subTest(ext):
                p = self.audio(f"track{ext}", seconds=0.5)
                before_md5 = audio_md5(p, FFMPEG)

                for cycle in (1, 2):
                    with taglib_pybind.File(p) as f:
                        if ext in (".mp3", ".aac", ".wav"):
                            f.id3v2_remove([i for i, fr in enumerate(f.id3v2_frames()) if fr["id"] == "TIT2"])
                            f.id3v2_add("TIT2", f"\x03Cycle {cycle}".encode())
                            f.save(3 if cycle == 1 else 4)
                        elif ext in (".m4a", ".mp4"):
                            f.mp4_set("\xa9nam", [f"Cycle {cycle}"])
                            f.mp4_set("tmpo", 120 + cycle)
                            f.save()
                        else:
                            f.xiph_set("TITLE", [f"Cycle {cycle}"])
                            f.save()

                self.assertEqual(audio_md5(p, FFMPEG), before_md5)

                # Fresh reopen confirms final state persisted on disk
                with taglib_pybind.File(p) as f:
                    if ext in (".mp3", ".aac", ".wav"):
                        titles = [fr["text"] for fr in f.id3v2_frames() if fr["id"] == "TIT2"]
                        self.assertEqual(titles, [["Cycle 2"]])
                    elif ext in (".m4a", ".mp4"):
                        items = f.mp4_items()
                        self.assertEqual((items["\xa9nam"], items["tmpo"]), (["Cycle 2"], 122))
                    else:
                        self.assertIn(("TITLE", "Cycle 2"), f.xiph_fields())

    def test_ogg_last_page_straddling_1024_byte_buffer_boundary(self):
        """End-to-end verification of patches/0001: File::rfind finds 'OggS' across 1024-byte buffers."""
        for ext, kind in ((".ogg", OggVorbis), (".opus", OggOpus)):
            with self.subTest(ext):
                base = self.audio(f"boundary{ext}", seconds=0.6)
                expected_len = kind(base).info.length
                self.assertGreater(expected_len, 0.4)

                # Shift the last 'OggS' page header by padding a comment so it lands at every split across 1024 bytes
                # (1021: 'Ogg|S', 1022: 'Og|gS', 1023: 'O|ggS')
                hit_offsets = set()
                for pad in range(0, 1100, 1):
                    p = self.dir / f"pad_{ext[1:]}.tmp{ext}"
                    shutil.copyfile(base, p)
                    tags = kind(p)
                    tags["PAD"] = ["x" * pad]
                    tags.save()
                    last_oggs = p.read_bytes().rfind(b"OggS")
                    mod = last_oggs % 1024
                    if mod in (1021, 1022, 1023) and mod not in hit_offsets:
                        hit_offsets.add(mod)
                        with taglib_pybind.File(p) as f:
                            self.assertAlmostEqual(f.length, expected_len, delta=0.05)
                        if len(hit_offsets) == 3:
                            break
                self.assertEqual(hit_offsets, {1021, 1022, 1023}, f"Never hit all 3 boundary splits for {ext}")

    def test_dj_library_interop_workflow(self):
        """Simulate editing DJ metadata alongside Serato/Traktor/iTunes blobs across formats."""
        # 1. MP3 with Traktor binary TXXX, "(Live) Jazz" TCON, UTF-16 TIT2, and ID3v1
        mp3 = self.audio("dj.mp3")
        mp3_md5 = audio_md5(mp3, FFMPEG)
        t = ID3(mp3)
        t.add(TXXX(encoding=0, desc="priv:traktor4:dmrt", text=["", "\x02\x01cue-blob\x00\xff"]))
        t.add(TCON(encoding=1, text=["(Live) Electronic"]))
        t.add(TIT2(encoding=1, text=["Club Mix"]))
        t.save(v2_version=3, v1=2)
        traktor_raw = ID3(mp3, translate=False)["TXXX:priv:traktor4:dmrt"]._writeData()

        with taglib_pybind.File(mp3) as f:
            f.id3v2_add("TXXX", b"\x03ENERGY\x009")
            f.save(3)
        self.assertEqual(ID3(mp3, translate=False)["TXXX:priv:traktor4:dmrt"]._writeData(), traktor_raw)
        self.assertEqual(ID3(mp3)["TCON"].text, ["(Live) Electronic"])
        self.assertEqual(ID3(mp3)["TXXX:ENERGY"].text, ["9"])
        self.assertEqual(mp3.read_bytes()[-125:-117], b"Club Mix")
        self.assertEqual(audio_md5(mp3, FFMPEG), mp3_md5)

        # 2. Ogg Opus with Serato NUL-padded markers + cover art
        opus = self.audio("dj.opus")
        opus_md5 = audio_md5(opus, FFMPEG)
        pic = Picture()
        pic.type, pic.mime, pic.data = 3, "image/png", b"\x89PNG\r\n\x1a\n" + b"\x42" * 2048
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
        self.assertEqual(audio_md5(opus, FFMPEG), opus_md5)

        # 3. M4A with large cover art + Serato binary atom + iTunes metadata
        m4a = self.audio("dj.m4a")
        m4a_md5 = audio_md5(m4a, FFMPEG)
        big_jpeg = b"\xff\xd8\xff\xe0" + bytes(range(256)) * 512  # 128 KiB
        with taglib_pybind.File(m4a) as f:
            f.mp4_set("covr", [(int(MP4Cover.FORMAT_JPEG), big_jpeg)])
            f.mp4_set("----:com.serato.dj:markersv2", [b"\x01\x02\x00" * 100])
            f.mp4_set("tmpo", 126)
            f.save()
        with taglib_pybind.File(m4a) as f:
            f.mp4_set("\xa9gen", ["House"])
            f.save()
        m4 = MP4(m4a)
        self.assertEqual(bytes(m4["covr"][0]), big_jpeg)
        self.assertEqual(m4["----:com.serato.dj:markersv2"], [b"\x01\x02\x00" * 100])
        self.assertEqual((m4["tmpo"], m4["\xa9gen"]), ([126], ["House"]))
        self.assertEqual(audio_md5(m4a, FFMPEG), m4a_md5)

    def test_unicode_paths_unicode_values_and_large_ogg_comment_packet(self):
        big_payload = "🎵" * 40_000  # 160 KiB UTF-8 spanning many Ogg pages
        for ext in (".mp3", ".flac", ".ogg", ".opus", ".m4a", ".wav"):
            with self.subTest(ext):
                p = self.audio(f"café_日本語_🎵{ext}")
                before = audio_md5(p, FFMPEG)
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
                self.assertEqual(audio_md5(p, FFMPEG), before)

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
        before_md5 = {p: audio_md5(p, FFMPEG) for p, _, _ in specs}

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
            self.assertEqual(audio_md5(path, FFMPEG), before_md5[path])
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
