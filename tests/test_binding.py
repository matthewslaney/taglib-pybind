"""Unit tests for taglib_pybind: API contract, format handling, frame preservation, and error paths."""
import base64
import errno
import os
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from mutagen.flac import FLAC, Picture
from mutagen.id3 import (
    APIC, COMM, GEOB, ID3, IPLS, RVAD, TCON, TDAT, TDRC, TIME, TIT2, TMCL, TORY, TRDA, TSIZ, TXXX, TYER, USLT, WXXX,
)
from mutagen.mp4 import MP4, AtomDataType, MP4Cover, MP4FreeForm
from mutagen.oggopus import OggOpus
from mutagen.oggvorbis import OggVorbis
from mutagen.wave import WAVE

import taglib_pybind
from tests.support import (
    FFMPEG, assert_decodes, audio_md5, audio_stream_count, id3v2_frame, id3v2_tag, make_audio, ogg_comment_packet,
    raw_id3v2, replace_ogg_packet, require_ffmpeg, strip_id3v2,
)

PADDED = "\x01\x01AQFDT0xPUgAAAAAEAP8=" + "\x00" * 40  # Serato Ogg cue data (NUL-padded)
IS_ROOT = getattr(os, "geteuid", lambda: -1)() == 0
UNPRIVILEGED_ID = 65534


def flac_blocks(data: bytes):
    """[(type, payload)] of a FLAC file's metadata blocks (after any ID3v2 tag), and where the audio starts."""
    pos = len(data) - len(strip_id3v2(data))
    assert data[pos:pos + 4] == b"fLaC"
    pos += 4
    blocks, last = [], False
    while not last:
        last, kind = bool(data[pos] & 0x80), data[pos] & 0x7F
        length = int.from_bytes(data[pos + 1:pos + 4], "big")
        blocks.append((kind, data[pos + 4:pos + 4 + length]))
        pos += 4 + length
    return blocks, pos


def write_flac_blocks(path: Path, blocks):
    """Rewrite a FLAC file's metadata blocks (keeping any ID3v2 tag before them and the audio after)."""
    data = path.read_bytes()
    _, audio = flac_blocks(data)
    prefix = data[:len(data) - len(strip_id3v2(data))]
    out = bytearray(prefix + b"fLaC")
    for i, (kind, payload) in enumerate(blocks):
        out += bytes([kind | (0x80 if i == len(blocks) - 1 else 0)]) + len(payload).to_bytes(3, "big") + payload
    path.write_bytes(bytes(out) + data[audio:])


def comment_entries(payload: bytes):
    """(vendor, [raw entry bytes]) of a Vorbis comment block."""
    vlen = struct.unpack_from("<I", payload)[0]
    vendor = payload[4:4 + vlen]
    pos = 4 + vlen
    count = struct.unpack_from("<I", payload, pos)[0]
    pos += 4
    entries = []
    for _ in range(count):
        n = struct.unpack_from("<I", payload, pos)[0]
        entries.append(payload[pos + 4:pos + 4 + n])
        pos += 4 + n
    return vendor, entries


def riff_chunks(data: bytes):
    """[(id, payload)] of a RIFF file's chunks, and the RIFF size field."""
    chunks, pos = [], 12
    while pos + 8 <= len(data):
        cid, size = data[pos:pos + 4], struct.unpack_from("<I", data, pos + 4)[0]
        chunks.append((cid, data[pos + 8:pos + 8 + size]))
        pos += 8 + size + (size & 1)
    return chunks, struct.unpack_from("<I", data, 4)[0]


def temp_files(directory: Path):
    return [p.name for p in directory.iterdir() if p.name.startswith(".taglib-pybind-")]


class BindingCase(unittest.TestCase):
    def setUp(self):
        # Permission tests run a child as an unprivileged UID even when the suite runs as root.
        self.dir = Path(tempfile.mkdtemp(prefix="taglib_pybind_", dir="/tmp" if IS_ROOT else None))
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)

    def audio(self, name, **kw):
        return make_audio(self.dir / name, **kw)

    def give_permission_fixture_to_child(self, *paths):
        if IS_ROOT:
            for path in (self.dir, *paths):
                os.chown(path, UNPRIVILEGED_ID, UNPRIVILEGED_ID)

    def check_permissions(self, script, *paths):
        drop_privileges = textwrap.dedent(f"""
            import os, sys, unittest, taglib_pybind
            from pathlib import Path
            if getattr(os, "geteuid", lambda: -1)() == 0:
                os.setgroups([])
                os.setgid({UNPRIVILEGED_ID})
                os.setuid({UNPRIVILEGED_ID})
            check = unittest.TestCase()
        """)
        result = subprocess.run([sys.executable, "-c", drop_privileges + textwrap.dedent(script), *map(str, paths)],
                                capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def deny_windows_access(self, path, access):
        principal = "*S-1-1-0"  # Everyone
        subprocess.run(["icacls", str(path), "/deny", f"{principal}:({access})"], check=True, capture_output=True)
        self.addCleanup(subprocess.run, ["icacls", str(path), "/remove:d", principal], check=True, capture_output=True)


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

    @unittest.skipIf(os.name == "nt", "a backslash separates paths on Windows")
    def test_posix_backslash_is_part_of_the_name(self):
        p = self.audio("a.mp3").rename(self.dir / "x\\.mp3")
        with taglib_pybind.File(p) as f:
            self.assertEqual(f.format, "MP3")
            f.id3v2_add("TIT2", b"\x03slash")
            f.save()
        self.assertEqual(ID3(p)["TIT2"].text, ["slash"])

    @unittest.skipIf(os.name == "nt", "Windows paths are Unicode")
    def test_surrogate_escaped_posix_name(self):
        src = self.audio("a.mp3")
        raw = os.fsencode(str(self.dir)) + b"/caf\xe9.mp3"
        try:
            os.rename(os.fsencode(str(src)), raw)
        except OSError as e:
            if e.errno in (errno.EILSEQ, errno.EINVAL, errno.ENOTSUP) or (
                sys.platform == "darwin" and e.errno == errno.EPERM
            ):
                self.skipTest(f"the test filesystem rejects non-UTF-8 filenames: {e.strerror}")
            raise
        name = os.fsdecode(raw)  # "caf\udce9.mp3"
        with taglib_pybind.File(name) as f:
            f.id3v2_add("TIT2", b"\x03bytes")
            f.save()
        self.assertEqual(ID3(raw)["TIT2"].text, ["bytes"])

    def test_unreadable_and_invalid_files(self):
        self.assertRaises(FileNotFoundError, taglib_pybind.File, self.dir / "gone.mp3")
        self.assertRaises(IsADirectoryError if os.name != "nt" else PermissionError, taglib_pybind.File, self.dir)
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

    @unittest.skipUnless(hasattr(os, "mkfifo"), "needs a POSIX named pipe")
    def test_named_pipe_is_rejected_without_waiting_for_a_writer(self):
        pipe = self.dir / "pipe.mp3"
        os.mkfifo(pipe)
        child = textwrap.dedent("""
            import sys, taglib_pybind
            try:
                taglib_pybind.File(sys.argv[1])
            except taglib_pybind.Error as e:
                print(e)
        """)
        result = subprocess.run([sys.executable, "-c", child, str(pipe)], check=True,
                                capture_output=True, text=True, timeout=10)
        self.assertIn("not a regular file", result.stdout)

    def test_permissions_on_open_and_save(self):
        unreadable = self.audio("unreadable.flac")
        ro = self.audio("ro.flac")
        self.give_permission_fixture_to_child(unreadable, ro)
        if os.name == "nt":
            self.deny_windows_access(unreadable, "RD")
        else:
            unreadable.chmod(0)
            self.addCleanup(unreadable.chmod, stat.S_IRUSR | stat.S_IWUSR)
        ro.chmod(stat.S_IRUSR)
        self.addCleanup(ro.chmod, stat.S_IRUSR | stat.S_IWUSR)
        self.check_permissions("""
            unreadable, read_only = map(Path, sys.argv[1:])
            check.assertRaises(PermissionError, taglib_pybind.File, unreadable)
            with taglib_pybind.File(read_only) as f:
                check.assertTrue(f.read_only)
                f.xiph_set("TITLE", ["x"])
                check.assertRaises(PermissionError, f.save)
        """, unreadable, ro)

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
                    if expected_fmt == "MP4":
                        # ffmpeg before 6 writes 2 channels in the MP4 header for mono AAC; check against that header
                        self.assertEqual(f.channels, MP4(p).info.channels)
                    else:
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


class TestSaveSafety(BindingCase):
    """A save writes a copy and renames it over the file, and refuses to write over a file it no longer knows."""

    def test_save_without_edits_keeps_identity_and_contents_across_formats(self):
        for extension in (".mp3", ".aac", ".wav", ".m4a", ".mp4", ".ogg", ".opus", ".flac"):
            with self.subTest(extension=extension):
                p = self.audio("unchanged" + extension)
                before = p.read_bytes()
                original = p.stat()
                with taglib_pybind.File(p) as f:
                    f.save()
                self.assertTrue(os.path.samestat(original, p.stat()))
                self.assertEqual(p.stat().st_mtime_ns, original.st_mtime_ns)
                self.assertEqual(p.read_bytes(), before)
        self.assertEqual(temp_files(self.dir), [])

    def test_explicit_id3_version_still_converts_a_tag_without_edits(self):
        p = self.audio("a.mp3", tags={"TITLE": ["Same"]}, extra_args=["-id3v2_version", "3"])
        with taglib_pybind.File(p) as f:
            self.assertEqual(f.id3v2_version, 3)
            f.save()
            self.assertEqual(f.id3v2_version, 3)
            f.save(4)
            self.assertEqual(f.id3v2_version, 4)
        self.assertEqual(ID3(p)["TIT2"].text, ["Same"])

    def test_setting_the_same_mp4_item_or_ogg_field_does_not_replace_the_file(self):
        for extension in (".m4a", ".ogg", ".opus"):
            with self.subTest(extension=extension):
                p = self.audio("same" + extension)
                with taglib_pybind.File(p) as f:
                    if extension == ".m4a":
                        f.mp4_set("©nam", ["Same"])
                    else:
                        f.xiph_set("TITLE", ["Same"])
                    f.save()
                    original = p.stat()
                    if extension == ".m4a":
                        f.mp4_set("©nam", ["Same"])
                        f.mp4_remove("gone")
                    else:
                        f.xiph_set("TITLE", ["Same"])
                    f.save()
                    self.assertTrue(os.path.samestat(original, p.stat()))

    @unittest.skipIf(os.name == "nt", "needs RLIMIT_FSIZE")
    def test_failed_write_raises_and_leaves_the_file_intact(self):
        p = self.audio("a.mp3", tags={"TITLE": ["Before"]})
        before = p.read_bytes()
        md5 = audio_md5(p)
        # The process may write files up to the MP3's current size, so the copy fits but a larger tag doesn't
        child = textwrap.dedent("""
            import resource, signal, sys, taglib_pybind
            path, size = sys.argv[1], int(sys.argv[2])
            signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
            resource.setrlimit(resource.RLIMIT_FSIZE, (size, resource.RLIM_INFINITY))
            f = taglib_pybind.File(path)
            f.id3v2_add("TXXX", b"\\x03BIG\\x00" + b"x" * 200000)
            try:
                f.save(4)
            except OSError as e:
                print("OSError", e.errno, e.filename == path)
            else:
                print("saved")
            print([fr["id"] for fr in f.id3v2_frames()].count("TXXX"))  # reloaded from the file as it still is
        """)
        result = subprocess.run([sys.executable, "-c", child, str(p), str(len(before))], capture_output=True,
                                text=True, check=True)
        self.assertEqual(result.stdout.split(), ["OSError", str(errno.EFBIG), "True", "0"], result.stderr)
        self.assertEqual(p.read_bytes(), before)
        self.assertEqual(audio_md5(p), md5)
        self.assertEqual(temp_files(self.dir), [])

    def test_stale_handle_refuses_to_save(self):
        p = self.audio("a.mp3")
        tags = ID3(p)
        tags.add(TXXX(encoding=3, desc="BIG", text=["x" * 50000]))
        tags.save(v2_version=4)
        md5 = audio_md5(p)
        first, second = taglib_pybind.File(p), taglib_pybind.File(p)
        try:
            first.id3v2_remove(list(range(len(first.id3v2_frames()))))
            first.save()
            after_first = p.read_bytes()
            self.assertEqual(audio_md5(p), md5)
            second.id3v2_add("TIT2", b"\x03small")
            self.assertRaisesRegex(taglib_pybind.Error, "replaced after it was opened", second.save)
            self.assertEqual(p.read_bytes(), after_first)
            self.assertEqual(audio_md5(p), md5)
        finally:
            first.close()
            second.close()

    def test_simultaneous_saves_of_the_same_file_have_one_winner(self):
        p = self.audio("shared.wav")
        with p.open("r+b") as audio:
            audio.truncate(32 << 20)
        ready = threading.Barrier(2)

        def save_title(f, title):
            f.id3v2_add("TIT2", b"\x03" + title.encode())
            ready.wait(timeout=10)
            try:
                f.save()
                return title
            except taglib_pybind.Error as error:
                self.assertIn("replaced after it was opened", str(error))
                return None

        with taglib_pybind.File(p) as first, taglib_pybind.File(p) as second:
            with ThreadPoolExecutor(max_workers=2) as pool:
                first_result = pool.submit(save_title, first, "First")
                second_result = pool.submit(save_title, second, "Second")
                winners = [title for title in (first_result.result(), second_result.result()) if title is not None]
        self.assertEqual(len(winners), 1)
        self.assertEqual(WAVE(p).tags["TIT2"].text, winners)
        self.assertEqual(temp_files(self.dir), [])

    def test_simultaneous_saves_from_separate_processes_have_one_winner(self):
        p = self.audio("shared.wav")
        with p.open("r+b") as audio:
            audio.truncate(96 << 20)
        child = textwrap.dedent("""
            import sys, time
            from pathlib import Path
            import taglib_pybind

            path, title, ready, start = sys.argv[1:]
            with taglib_pybind.File(path) as f:
                f.id3v2_add("TIT2", b"\\x03" + title.encode())
                Path(ready).touch()
                deadline = time.monotonic() + 20
                while not Path(start).exists():
                    if time.monotonic() >= deadline:
                        raise TimeoutError("timed out waiting for the save signal")
                    time.sleep(0.001)
                try:
                    f.save()
                except taglib_pybind.Error as error:
                    if "replaced after it was opened" not in str(error):
                        raise
                    print("stale")
                else:
                    print("saved")
        """)
        start = self.dir / "start"
        titles = ("First", "Second")
        ready = [self.dir / title for title in titles]
        processes = []
        try:
            for title, signal in zip(titles, ready):
                processes.append(subprocess.Popen(
                    [sys.executable, "-c", child, str(p), title, str(signal), str(start)],
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                ))
            deadline = time.monotonic() + 15
            while not all(signal.exists() for signal in ready):
                if time.monotonic() >= deadline or any(proc.poll() is not None for proc in processes):
                    self.fail("both save processes must open the original file before either can save")
                time.sleep(0.001)
            start.touch()
            deadline = time.monotonic() + 20
            while any(proc.poll() is None for proc in processes):
                self.assertLessEqual(len(temp_files(self.dir)), 1, "both processes entered the copy phase")
                if time.monotonic() >= deadline:
                    self.fail("the save processes did not finish")
                time.sleep(0.001)
            results = []
            for proc in processes:
                output, errors = proc.communicate(timeout=20)
                self.assertEqual(proc.returncode, 0, errors)
                results.append(output.strip())
        finally:
            for proc in processes:
                if proc.poll() is None:
                    proc.kill()
                proc.communicate()
        self.assertCountEqual(results, ["saved", "stale"])
        self.assertEqual(WAVE(p).tags["TIT2"].text, [titles[results.index("saved")]])
        self.assertEqual(temp_files(self.dir), [])

    def test_external_replacement_during_copy_survives(self):
        p = self.audio("original.wav")
        with p.open("r+b") as audio:
            audio.truncate(96 << 20)
        replacement = self.audio("replacement.wav", tags={"TITLE": ["External"]})
        expected = replacement.read_bytes()

        def replace_during_copy():
            deadline = time.monotonic() + 10
            moved = self.dir / "old.wav"
            while time.monotonic() < deadline:
                try:
                    copying = any((self.dir / name).stat().st_size > 0 for name in temp_files(self.dir))
                    if copying:
                        if os.name == "nt" and not moved.exists():
                            # Windows permits moving the open file to an unused name.
                            os.replace(p, moved)
                        os.replace(replacement, p)
                        return
                except (FileNotFoundError, PermissionError):
                    # The copy can disappear or briefly hold the original without delete sharing.
                    if os.name != "nt":
                        raise
                time.sleep(0.001)
            self.fail("could not replace the original while the save was working on its copy")

        with taglib_pybind.File(p) as f:
            f.id3v2_add("TIT2", b"\x03Ours")
            with ThreadPoolExecutor(max_workers=1) as pool:
                external = pool.submit(replace_during_copy)
                self.assertRaisesRegex(taglib_pybind.Error, "was (replaced|moved or deleted) after it was opened", f.save)
                external.result()
        self.assertEqual(p.read_bytes(), expected)
        self.assertEqual(temp_files(self.dir), [])

    def test_edit_in_place_by_another_program_refuses_save(self):
        p = self.audio("a.mp3", tags={"TITLE": ["One"]})
        with taglib_pybind.File(p) as f:
            with open(p, "r+b") as other:  # another tag editor writing the same file in place
                other.seek(0, os.SEEK_END)
                other.write(b"\x00" * 100)
            edited = p.read_bytes()
            f.id3v2_add("TPE1", b"\x03x")
            self.assertRaisesRegex(taglib_pybind.Error, "changed after it was opened", f.save)
        self.assertEqual(p.read_bytes(), edited)

    def test_replaced_path_refuses_save(self):
        a = self.audio("a.mp3", tags={"TITLE": ["A"]})
        b = self.audio("b.mp3", tags={"TITLE": ["B"]})
        with taglib_pybind.File(a) as f:
            # moved away first: os.replace() can't replace a file another handle has open on Windows
            os.replace(a, self.dir / "old.mp3")
            os.replace(b, a)
            replacement = a.read_bytes()
            f.id3v2_add("TPE1", b"\x03x")
            self.assertRaisesRegex(taglib_pybind.Error, "replaced after it was opened", f.save)
            self.assertEqual([fr["text"] for fr in f.id3v2_frames() if fr["id"] == "TIT2"], [["A"]])
        self.assertEqual(a.read_bytes(), replacement)

    def test_deleted_path_refuses_save(self):
        p = self.audio("a.mp3")
        with taglib_pybind.File(p) as f:
            p.unlink()
            self.assertRaisesRegex(taglib_pybind.Error, "moved or deleted", f.save)
        self.assertFalse(p.exists())

    def test_relative_path_keeps_pointing_at_the_same_file_after_chdir(self):
        here, there = self.dir / "here", self.dir / "there"
        here.mkdir()
        there.mkdir()
        make_audio(here / "a.mp3")
        make_audio(there / "a.mp3")
        other = (there / "a.mp3").read_bytes()
        cwd = os.getcwd()
        self.addCleanup(os.chdir, cwd)
        os.chdir(here)
        with taglib_pybind.File("a.mp3") as f:
            os.chdir(there)
            f.id3v2_add("TIT2", b"\x03here")
            f.save()
            self.assertEqual([fr["text"] for fr in f.id3v2_frames() if fr["id"] == "TIT2"], [["here"]])
        self.assertEqual(ID3(here / "a.mp3")["TIT2"].text, ["here"])
        self.assertEqual((there / "a.mp3").read_bytes(), other)

    def test_symlink_and_permissions_survive_save(self):
        target = self.audio("target.mp3")
        if os.name != "nt":
            target.chmod(0o640)
        link = self.dir / "link.mp3"
        try:
            link.symlink_to(target.name)
        except OSError as error:
            if os.name == "nt" and error.winerror == 1314:
                self.skipTest("Windows denied the privilege required to create a symbolic link")
            raise
        with taglib_pybind.File(link) as f:
            f.id3v2_add("TIT2", b"\x03linked")
            f.save()
        self.assertTrue(link.is_symlink())
        self.assertEqual(ID3(target)["TIT2"].text, ["linked"])
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o640)
        self.assertEqual(temp_files(self.dir), [])

    @unittest.skipUnless(sys.platform == "darwin", "needs macOS ACL and xattr tools")
    def test_macos_acl_and_extended_attribute_survive_save(self):
        p = self.audio("a.mp3")
        attr = "org.taglib-pybind.test"
        subprocess.run(["xattr", "-w", attr, "keep me", str(p)], check=True)
        subprocess.run(["chmod", "+a", "everyone deny execute", str(p)], check=True)
        with taglib_pybind.File(p) as f:
            f.id3v2_add("TIT2", b"\x03Edited")
            f.save()
        self.assertEqual(subprocess.check_output(["xattr", "-p", attr, str(p)]).strip(), b"keep me")
        self.assertIn("deny execute", subprocess.check_output(["ls", "-le", str(p)], text=True))

    @unittest.skipUnless(sys.platform.startswith("linux") and hasattr(os, "setxattr"),
                         "needs Linux's ACL format and a Python with os.setxattr (some musl builds lack it)")
    def test_linux_acl_and_extended_attribute_survive_save(self):
        p = self.audio("a.mp3")
        attribute = "user.taglib-pybind.test"
        acl_attribute = "system.posix_acl_access"
        other_uid = 65534 if os.geteuid() != 65534 else 65533
        acl = struct.pack("<I", 2) + b"".join(
            struct.pack("<HHI", tag, perms, uid)
            for tag, perms, uid in (
                (1, 6, 0xFFFFFFFF), (2, 4, other_uid), (4, 4, 0xFFFFFFFF),
                (16, 4, 0xFFFFFFFF), (32, 0, 0xFFFFFFFF),
            )
        )
        try:
            os.setxattr(p, attribute, b"raw\0data")
            os.setxattr(p, acl_attribute, acl)
        except OSError as error:
            if error.errno in (errno.ENOSYS, errno.ENOTSUP, errno.EOPNOTSUPP):
                self.skipTest("this filesystem does not support extended attributes and ACLs")
            raise
        with taglib_pybind.File(p) as f:
            f.id3v2_add("TIT2", b"\x03Edited")
            f.save()
        self.assertEqual(os.getxattr(p, attribute), b"raw\0data")
        self.assertEqual(os.getxattr(p, acl_attribute), acl)

    @unittest.skipUnless(os.name == "nt", "needs Windows NTFS streams and ACL tools")
    def test_windows_acl_and_named_stream_survive_save(self):
        p = self.audio("a.mp3")
        stream = Path(str(p) + ":taglib-pybind-test")
        stream.write_bytes(b"raw\0data")
        subprocess.run(["icacls", str(p), "/grant", "*S-1-1-0:(RX)"], check=True, capture_output=True)
        before = subprocess.check_output(["icacls", str(p)], text=True, errors="replace")
        with taglib_pybind.File(p) as f:
            f.id3v2_add("TIT2", b"\x03Edited")
            f.save()
        self.assertEqual(stream.read_bytes(), b"raw\0data")
        self.maxDiff = None  # show both ACLs in full
        self.assertEqual(subprocess.check_output(["icacls", str(p)], text=True, errors="replace"), before)

    def test_unwritable_directory_raises_and_keeps_the_file(self):
        sub = self.dir / "ro"
        sub.mkdir()
        p = make_audio(sub / "a.flac")
        before = p.read_bytes()
        self.give_permission_fixture_to_child(sub, p)
        if os.name == "nt":
            self.deny_windows_access(sub, "WD")
        else:
            sub.chmod(stat.S_IRUSR | stat.S_IXUSR)
            self.addCleanup(sub.chmod, stat.S_IRWXU)
        self.check_permissions("""
            with taglib_pybind.File(sys.argv[1]) as f:
                check.assertFalse(f.read_only)
                f.xiph_set("TITLE", ["x"])
                check.assertRaises(PermissionError, f.save)
                check.assertNotIn(("TITLE", "x"), f.xiph_fields())
        """, p)
        self.assertEqual(p.read_bytes(), before)

    def test_same_handle_used_from_many_threads(self):
        p = self.audio("a.mp3")
        md5 = audio_md5(p)
        f = taglib_pybind.File(p)
        errors = []
        stop = threading.Event()

        def editor(n):
            try:
                for i in range(15):
                    if stop.is_set():
                        return
                    try:  # another thread may change the frames between these two calls
                        f.id3v2_remove([j for j, fr in enumerate(f.id3v2_frames()) if fr["id"] == "TXXX"])
                    except IndexError:
                        pass
                    f.id3v2_add("TXXX", f"\x03T{n}\x00{i}".encode())
                    f.save(3 + (i % 2))
                    f.length, f.has_id3v2
            except ValueError as e:  # closed by the closer thread
                if "closed file" not in str(e):
                    errors.append(e)
            except Exception as e:  # noqa: BLE001
                errors.append(e)

        def reader():
            try:
                while not stop.is_set():
                    f.id3v2_frames(), f.bitrate, f.id3v2_version
            except ValueError as e:
                if "closed file" not in str(e):
                    errors.append(e)

        threads = [threading.Thread(target=editor, args=(n,)) for n in range(4)] + [threading.Thread(target=reader)]
        for t in threads:
            t.start()
        for t in threads[:4]:
            t.join()
        stop.set()
        f.close()
        threads[4].join()
        self.assertEqual(errors, [])
        self.assertEqual(audio_md5(p), md5)
        self.assertGreaterEqual(len([fr for fr in raw_id3v2(p.read_bytes())[1] if fr[0] == "TXXX"]), 1)
        assert_decodes(p)
        self.assertEqual(temp_files(self.dir), [])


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

    def test_added_frame_bytes_are_written_as_given(self):
        p = self.audio("a.mp3", extra_args=["-id3v2_version", "0"])
        comm = b"\x03engmulti\x00first\x00second"  # TagLib's CommentsFrame keeps only "first"
        with taglib_pybind.File(p) as f:
            f.id3v2_add("COMM", comm)
            self.assertEqual(f.id3v2_frames()[0]["data"], comm)
            f.save(4)
            self.assertEqual(f.id3v2_frames()[0]["data"], comm)
        self.assertEqual(raw_id3v2(p.read_bytes())[1], [("COMM", b"\x00\x00", comm)])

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

    def v1_only(self, name, **v1):
        """An MP3 with an ID3v1 tag (built from `v1`) and no ID3v2 tag."""
        p = self.audio(name, extra_args=["-id3v2_version", "0"])
        fields = (v1.get("title", b"").ljust(30, b"\x00") + v1.get("artist", b"").ljust(30, b"\x00")
                  + v1.get("album", b"").ljust(30, b"\x00") + v1.get("year", b"").ljust(4, b"\x00")
                  + v1.get("comment", b"").ljust(30, b"\x00") + bytes([v1.get("genre", 255)]))
        with open(p, "ab") as out:
            out.write(b"TAG" + fields)
        return p

    def test_id3v1_only_tag_survives_a_save_without_edits(self):
        p = self.v1_only("legacy.mp3", title=b"Legacy", artist=b"Old Artist", genre=17)
        before = p.read_bytes()
        with taglib_pybind.File(p) as f:
            self.assertFalse(f.has_id3v2)
            f.save()
        self.assertEqual(p.read_bytes(), before)

    def test_id3v1_fields_the_id3v2_tag_lacks_are_kept(self):
        p = self.v1_only("partial.mp3", title=b"Legacy", artist=b"Old Artist", comment=b"keep me")
        with taglib_pybind.File(p) as f:
            f.id3v2_add("TALB", b"\x03New Album")
            f.save(3)
        tail = p.read_bytes()[-128:]
        self.assertEqual(tail[:3], b"TAG")
        self.assertEqual(tail[3:33].rstrip(b"\x00"), b"Legacy")
        self.assertEqual(tail[33:63].rstrip(b"\x00"), b"Old Artist")
        self.assertEqual(tail[63:93].rstrip(b"\x00"), b"New Album")
        self.assertEqual(tail[97:125].rstrip(b"\x00"), b"keep me")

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
        self.assertEqual(WAVE(p).tags["TIT2"].text, ["Wav ID3"])


class TestId3v2PreservationAndVersions(BindingCase):
    @staticmethod
    def raw_frames(path):
        """[(frame ID, payload)] as stored, in the tag's order."""
        version, frames = raw_id3v2(Path(path).read_bytes())
        for frame_id, flags, _ in frames:
            assert flags == b"\x00\x00", (frame_id, flags)
        return [(frame_id, payload) for frame_id, _, payload in frames]

    @staticmethod
    def payload(frames, frame_id, starts_with=b""):
        (found,) = [p for i, p in frames if i == frame_id and p.startswith(starts_with)]
        return found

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
            self.assertEqual(by_id[("TXXX", "priv:traktor4:dmrt")]["data"],
                             self.payload(before, "TXXX", b"\x00priv:traktor4:dmrt"))
            f.id3v2_add("TXXX", b"\x03ENERGY\x008")
            f.save(4)

        self.assertEqual(self.raw_frames(p), before + [("TXXX", b"\x03ENERGY\x008")])
        self.assertEqual(ID3(p)["TCON"].text, ["(Live) Jazz"])

        # Replacing a frame writes the caller's new value while keeping unrelated odd frames
        with taglib_pybind.File(p) as f:
            f.id3v2_remove([i for i, fr in enumerate(f.id3v2_frames()) if fr["id"] == "TCON"])
            f.id3v2_add("TCON", b"\x03Zouk")
            f.save(4)
        self.assertEqual(ID3(p)["TCON"].text, ["Zouk"])
        after = self.raw_frames(p)
        self.assertEqual(self.payload(after, "TXXX", b"\x00priv:traktor4:dmrt"),
                         self.payload(before, "TXXX", b"\x00priv:traktor4:dmrt"))

    def test_grouped_frame_keeps_its_fields_without_the_group_byte(self):
        p = self.audio("a.mp3", extra_args=["-id3v2_version", "0"])
        audio = p.read_bytes()
        grouped = id3v2_frame("TIT2", b"\x07" + b"\x03Grouped", flags=b"\x00\x40")  # group 7, then the fields
        p.write_bytes(id3v2_tag([grouped, id3v2_frame("TPE1", b"\x03Artist")]) + audio)
        with taglib_pybind.File(p) as f:
            frames = f.id3v2_frames()
            self.assertEqual([(fr["id"], fr["text"]) for fr in frames], [("TIT2", ["Grouped"]), ("TPE1", ["Artist"])])
            self.assertEqual(frames[0]["data"], b"\x03Grouped")
            f.save(4)
        self.assertEqual(self.raw_frames(p), [("TIT2", b"\x03Grouped"), ("TPE1", b"\x03Artist")])
        self.assertEqual(ID3(p)["TIT2"].text, ["Grouped"])

    def test_grouped_frames_with_other_flags_and_without_fields(self):
        p = self.audio("a.mp3", extra_args=["-id3v2_version", "0"])
        audio = p.read_bytes()
        title = "Tïtle".encode("utf-8")
        cases = [
            # ID3v2.4: group byte, then a data length indicator (synchsafe 7), then the fields
            (4, [id3v2_frame("TIT2", b"\x05" + b"\x00\x00\x00\x07" + b"\x03" + title, flags=b"\x00\x41")]),
            # ID3v2.3: grouping is 0x20
            (3, [id3v2_frame("TIT2", b"\x05" + b"\x01" + "Tïtle".encode("utf-16"), version=3,
                             flags=b"\x00\x20")]),
        ]
        for version, frames in cases:
            with self.subTest(version=version):
                p.write_bytes(id3v2_tag(frames + [id3v2_frame("TPE1", b"\x00Artist", version)], version) + audio)
                with taglib_pybind.File(p) as f:
                    self.assertEqual([(fr["id"], fr["text"]) for fr in f.id3v2_frames()],
                                     [("TIT2", ["Tïtle"]), ("TPE1", ["Artist"])])
                    f.save(4)
                self.assertEqual(ID3(p)["TIT2"].text, ["Tïtle"])
                self.assertEqual(ID3(p)["TPE1"].text, ["Artist"])

        # a grouped frame holding only its group byte has no fields: it is read empty and not written back, whichever
        # version the tag is saved as (TCON takes its own path to ID3v2.3)
        for frame_id in ("TIT2", "TCON"):
            for version in (4, 3):
                with self.subTest(frame_id=frame_id, save_as=version):
                    p.write_bytes(id3v2_tag([id3v2_frame(frame_id, b"\x05", flags=b"\x00\x40"),
                                             id3v2_frame("TPE1", b"\x03Artist")]) + audio)
                    with taglib_pybind.File(p) as f:
                        self.assertEqual([(fr["id"], fr["data"]) for fr in f.id3v2_frames()],
                                         [(frame_id, b""), ("TPE1", b"\x03Artist")])
                        f.save(version)
                    self.assertEqual([i for i, _ in self.raw_frames(p)], ["TPE1"])

    def test_refused_save_leaves_the_tags_as_they_were(self):
        p = self.audio("a.mp3", extra_args=["-id3v2_version", "0"])
        audio = p.read_bytes()
        odd = id3v2_frame("TIT2", b"\x03Title\x00")  # a trailing zero byte, which TagLib would drop
        secret = id3v2_frame("PRIV", b"\x80" + b"ciphertext", flags=b"\x00\x04")
        v1 = b"TAG" + b"Old".ljust(30, b"\0") + b"\0" * 30 * 2 + b"\0" * 4 + b"\0" * 30 + b"\xff"
        p.write_bytes(id3v2_tag([odd, id3v2_frame("TPE1", b"\x03Artist"), secret]) + audio + v1)
        with taglib_pybind.File(p) as f:
            before = f.id3v2_frames()
            self.assertRaisesRegex(taglib_pybind.Error, "PRIV is encrypted", f.save)
            self.assertEqual(f.id3v2_frames(), before)
            # the refused save didn't copy the title to the ID3v1 tag: without TIT2 it keeps its own
            f.id3v2_remove([i for i, fr in enumerate(before) if fr["id"] in ("TIT2", "PRIV")])
            f.save()
        self.assertEqual(p.read_bytes()[-128:][3:33].rstrip(b"\0"), b"Old")

    def test_encrypted_frame_blocks_save_until_removed(self):
        p = self.audio("a.mp3", extra_args=["-id3v2_version", "0"])
        audio = p.read_bytes()
        secret = id3v2_frame("PRIV", b"\x80" + b"ciphertext", flags=b"\x00\x04")  # method 0x80, then data
        p.write_bytes(id3v2_tag([secret, id3v2_frame("TIT2", b"\x03Title")]) + audio)
        before = p.read_bytes()
        with taglib_pybind.File(p) as f:
            f.id3v2_add("TPE1", b"\x03x")
            self.assertRaisesRegex(taglib_pybind.Error, "PRIV is encrypted", f.save)
            self.assertEqual(p.read_bytes(), before)
            f.id3v2_remove([i for i, fr in enumerate(f.id3v2_frames()) if fr["id"] == "PRIV"])
            f.save()
        self.assertEqual([i for i, _ in self.raw_frames(p)], ["TIT2", "TPE1"])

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
        traktor_before = self.payload(self.raw_frames(p), "TXXX", b"\x00priv:traktor4:dmrt")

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
        self.assertEqual(self.payload(self.raw_frames(p), "TXXX", b"\x00priv:traktor4:dmrt"), traktor_before)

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
        mp3.write_bytes(id3v2_tag([zero_frame, id3v2_frame("TPE1", b"\x03Artist")]) + audio_bytes)

        with taglib_pybind.File(mp3) as f:
            frames = f.id3v2_frames()
            self.assertEqual([fr["id"] for fr in frames], ["TPE1"])
            self.assertEqual(frames[0]["text"], ["Artist"])
            f.save(4)

    def test_tag_larger_than_its_size_field_is_refused(self):
        p = self.audio("a.mp3", extra_args=["-id3v2_version", "0"])
        p.write_bytes(id3v2_tag([id3v2_frame("TIT2", b"\x03Title\x00")]) + p.read_bytes())  # TagLib would drop the 0
        before = p.read_bytes()
        with taglib_pybind.File(p) as f:
            f.id3v2_add("PRIV", b"a\x00" + b"x" * (150 << 20))
            f.id3v2_add("PRIV", b"b\x00" + b"x" * (150 << 20))  # each fits; together they don't
            frames = f.id3v2_frames()
            self.assertRaisesRegex(taglib_pybind.Error, "256 MiB", f.save)
            self.assertEqual(p.read_bytes(), before)
            self.assertEqual(f.id3v2_frames(), frames)  # still with their "text"
            f.id3v2_remove([2])
            f.save()
        self.assertEqual(self.raw_frames(p)[0], ("TIT2", b"\x03Title\x00"))


class TestMp4Items(BindingCase):
    def test_text_with_nul_is_neither_accepted_nor_silently_rewritten(self):
        p = self.audio("a.m4a")
        tags = MP4(p)
        tags["©nam"] = ["before\x00after"]
        tags.save()
        before = p.read_bytes()
        with taglib_pybind.File(p) as f:
            for key in ("©nam", "----:example:title"):
                self.assertRaisesRegex(ValueError, "zero byte", f.mp4_set, key, ["before\x00after"])
            for key in ("a\x00bc", "----:example:t\x00itle"):
                self.assertRaisesRegex(ValueError, "zero byte", f.mp4_set, key, ["title"])
            f.mp4_set("©alb", ["New"])
            self.assertRaisesRegex(taglib_pybind.Error, "has text TagLib would change", f.save)
            self.assertEqual(p.read_bytes(), before)
            f.mp4_set("©nam", ["Fixed"])
            f.save()
        self.assertEqual(MP4(p)["©nam"], ["Fixed"])

    def test_mp4_set_uses_builtin_operations_on_container_subclasses(self):
        p = self.audio("a.m4a")
        child = textwrap.dedent("""
            import sys, taglib_pybind
            with taglib_pybind.File(sys.argv[1]) as f:
                class ReentrantList(list):
                    def __len__(self):
                        return len(f.mp4_items())
                    def __iter__(self):
                        return iter(f.mp4_items())
                class ReentrantTuple(tuple):
                    def __len__(self):
                        return len(f.mp4_items())
                f.mp4_set("©nam", ReentrantList(["Title"]))
                f.mp4_set("trkn", ReentrantTuple((1, 2)))
                f.save()
        """)
        subprocess.run([sys.executable, "-c", child, str(p)], check=True, timeout=10)
        self.assertEqual(MP4(p)["©nam"], ["Title"])
        self.assertEqual(MP4(p)["trkn"], [(1, 2)])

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
            f.mp4_set("\xa9ART", [])  # an empty list removes the item
            self.assertNotIn("\xa9ART", f.mp4_items())
            f.save()
            self.assertNotIn("cpil", f.mp4_items())

        m = MP4(p)
        self.assertEqual(m["\xa9nam"], ["Title"])
        self.assertNotIn("\xa9ART", m)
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

    def test_mp4_values_are_checked_against_what_taglib_writes_for_that_name(self):
        p = self.audio("a.m4a")
        with taglib_pybind.File(p) as f:
            # values TagLib's 16-bit renderers would wrap around
            self.assertRaisesRegex(ValueError, "out of range", f.mp4_set, "tmpo", 40000)
            self.assertRaisesRegex(ValueError, "out of range", f.mp4_set, "trkn", (70000, 123))
            self.assertRaisesRegex(ValueError, "out of range", f.mp4_set, "disk", (1, 32768))
            # names TagLib can't write
            self.assertRaisesRegex(ValueError, "four Latin-1", f.mp4_set, "toolong", ["x"])
            self.assertRaisesRegex(ValueError, "four Latin-1", f.mp4_set, "€123", ["x"])
            self.assertRaisesRegex(ValueError, "no other ':'", f.mp4_set, "----:com.x:a:b", ["x"])
            self.assertRaisesRegex(ValueError, "no other ':'", f.mp4_set, "----:com.x", ["x"])
            self.assertRaisesRegex(ValueError, "no other ':'", f.mp4_set, "----", ["x"])
            self.assertRaisesRegex(ValueError, "gnre", f.mp4_set, "gnre", 5)
            # nor removed under that name: it would leave the genre where it is
            self.assertRaisesRegex(ValueError, "gnre", f.mp4_set, "gnre", [])
            self.assertRaisesRegex(ValueError, "gnre", f.mp4_remove, "gnre")
            # kinds of value the name's renderer would drop or misread
            self.assertRaises(TypeError, f.mp4_set, "\xa9nam", [b"bytes"])
            self.assertRaises(TypeError, f.mp4_set, "tmpo", True)
            self.assertRaises(TypeError, f.mp4_set, "cpil", 1)
            self.assertRaises(TypeError, f.mp4_set, "\xa9nam", (1, 2))
            self.assertRaises(TypeError, f.mp4_set, "----:com.x:y", 5)
            self.assertRaises(TypeError, f.mp4_set, "stem", [b"x"])
            # cover formats TagLib keeps
            self.assertRaisesRegex(ValueError, "covr format", f.mp4_set, "covr", [(1, b"not an image")])
            # nothing was set by any of that
            self.assertEqual(set(f.mp4_items()) & {"tmpo", "trkn", "disk", "toolong", "cpil", "covr"}, set())

            # the edges of what each kind holds, read back by an independent parser
            f.mp4_set("tmpo", 32767)
            f.mp4_set("trkn", (32767, 1))
            f.mp4_set("disk", (0, 32767))
            f.mp4_set("rtng", 255)
            f.mp4_set("tvsn", 2 ** 32 - 1)
            f.mp4_set("plID", -(2 ** 63))
            f.mp4_set("covr", [(0, b"raw"), (12, b"GIF89a"), (27, b"BM")])
            f.mp4_set("\xa9cmt", ["c"])
            f.save()
            self.assertEqual(f.mp4_items()["covr"], [(0, b"raw"), (12, b"GIF89a"), (27, b"BM")])
        m = MP4(p)
        self.assertEqual(m["tmpo"], [32767])
        self.assertEqual(m["trkn"], [(32767, 1)])
        self.assertEqual(m["disk"], [(0, 32767)])
        self.assertEqual(m["tvsn"][0] & 0xFFFFFFFF, 2 ** 32 - 1)  # mutagen reads 4-byte integers as signed
        data = p.read_bytes()  # mutagen reports every format it doesn't know as JPEG: look at the data atoms
        for fmt, payload in ((0, b"raw"), (12, b"GIF89a"), (27, b"BM")):
            self.assertIn(struct.pack(">I", 16 + len(payload)) + b"data" + struct.pack(">I", fmt) + b"\0" * 4 + payload,
                          data)
        self.assertEqual(m["\xa9cmt"], ["c"])

    def test_negative_tempo_round_trips(self):
        p = self.audio("a.m4a")
        with taglib_pybind.File(p) as f:
            f.mp4_set("tmpo", -32768)
            f.save()
            self.assertEqual(f.mp4_items()["tmpo"], -32768)

    def test_stored_numbers_are_compared_by_value_and_data_type(self):
        # TagLib reads tmpo's first two bytes as a signed number and writes it as two bytes of data type 21 (signed)
        cases = [
            # 4-byte -1 of type 21: written back as 2-byte -1, the same number
            (0x12345, b"\xff\xff\xff\xff", 21, True),
            # 2-byte 65535 of type 22 (unsigned): written back as -1
            (0x1234, b"\xff\xff", 22, False),
        ]
        for placeholder, stored, data_type, saves in cases:
            with self.subTest(stored=stored, data_type=data_type):
                p = self.audio("a.m4a")
                m = MP4(p)
                m["tmpo"] = [placeholder]  # mutagen writes it in as many bytes as `stored` has
                m.save()
                data = p.read_bytes()
                old = struct.pack(">I", 0x15) + b"\0" * 4 + placeholder.to_bytes(len(stored), "big")
                at = data.index(old, data.index(b"tmpo"))
                p.write_bytes(data[:at] + struct.pack(">I", data_type) + b"\0" * 4 + stored + data[at + len(old):])
                with taglib_pybind.File(p) as f:
                    f.mp4_set("\xa9alb", ["Album"])
                    if saves:
                        self.assertEqual(f.mp4_items()["tmpo"], -1)
                        f.save()
                    else:
                        self.assertRaisesRegex(taglib_pybind.Error, "'tmpo' holds a number", f.save)
                if saves:
                    self.assertEqual(MP4(p)["tmpo"], [-1])

    def test_stem_is_bytes(self):
        p = self.audio("a.m4a")
        manifest = b'{"stems": []}'
        with taglib_pybind.File(p) as f:
            f.mp4_set("stem", manifest)
            f.save()
            self.assertEqual(f.mp4_items()["stem"], manifest)
        with taglib_pybind.File(p) as f:
            self.assertEqual(f.mp4_items()["stem"], manifest)

    def test_mixed_type_free_form_item_blocks_save_until_replaced(self):
        p = self.audio("a.m4a")
        m = MP4(p)
        m["----:com.example:mixed"] = [
            MP4FreeForm(b"\x01\x02", dataformat=AtomDataType.IMPLICIT),
            MP4FreeForm(b"\x00\x2a", dataformat=AtomDataType.INTEGER),
        ]
        m["----:com.example:binary"] = [MP4FreeForm(b"\x00\x07", dataformat=AtomDataType.INTEGER)]
        m["\xa9alb"] = ["Album"]
        m.save()
        before = p.read_bytes()
        with taglib_pybind.File(p) as f:
            self.assertEqual(f.mp4_items()["----:com.example:mixed"], [b"\x01\x02", b"\x00\x2a"])
            f.mp4_set("\xa9alb", ["Edited"])
            self.assertRaisesRegex(taglib_pybind.Error, "----:com.example:mixed' has values of different", f.save)
            self.assertEqual(p.read_bytes(), before)
            f.mp4_set("----:com.example:mixed", [b"\x00\x2b"])
            f.mp4_set("----:com.example:binary", [b"\x00\x08"])  # new bytes keep the stored data type
            f.save()
        m = MP4(p)
        self.assertEqual(m["\xa9alb"], ["Edited"])
        self.assertEqual([(bytes(v), v.dataformat) for v in m["----:com.example:binary"]],
                         [(b"\x00\x08", AtomDataType.INTEGER)])
        self.assertEqual([bytes(v) for v in m["----:com.example:mixed"]], [b"\x00\x2b"])

    def test_untouched_items_keep_their_data_types(self):
        p = self.audio("a.m4a")
        m = MP4(p)
        m["----:com.example:int"] = [MP4FreeForm(b"\x00\x07", dataformat=AtomDataType.INTEGER)]
        m.save()
        with taglib_pybind.File(p) as f:
            f.mp4_set("\xa9alb", ["Album"])
            f.save()
        self.assertEqual(MP4(p)["----:com.example:int"][0].dataformat, AtomDataType.INTEGER)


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
                assert_decodes(p)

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
        def with_comments(name, packet):
            p = self.audio(name)
            replace_ogg_packet(p, 1, packet)
            return p

        # 1. Truncated vendor length
        p = with_comments("short.ogg", b"\x03vorbis" + struct.pack("<I", 10 ** 6))
        self.assertRaisesRegex(taglib_pybind.Error, "cut short", taglib_pybind.File, p)

        # 2. Integer-overflow vendor length (0xFFFFFFFF)
        p = with_comments("ovf.ogg", b"\x03vorbis" + struct.pack("<I", 0xFFFFFFFF) + b"abc\x01")
        self.assertRaisesRegex(taglib_pybind.Error, "cut short", taglib_pybind.File, p)

        # 3. Huge comment count (0xFFFFFFFF)
        p = with_comments("cnt.ogg", b"\x03vorbis" + struct.pack("<I", 1) + b"v" + struct.pack("<I", 0xFFFFFFFF) + b"\x01")
        self.assertRaisesRegex(taglib_pybind.Error, "cut short", taglib_pybind.File, p)

        # 4. Bad prefix in packet 1
        p = with_comments("bad_prefix.ogg", b"\x03NOTVOR" + b"\x00" * 16)
        self.assertRaises(taglib_pybind.Error, taglib_pybind.File, p)

        # 5. Entry without '=' and invalid UTF-8 bytes in key & value survive save verbatim; the file stays valid
        entry_no_eq = b"MALFORMED_NO_EQUALS"
        entry_bad_utf8 = b"BAD\xffKEY=val\xfeue"
        p = with_comments("raw.ogg", ogg_comment_packet(b"\x03vorbis", b"vend", [entry_no_eq, entry_bad_utf8], b"\x01"))
        assert_decodes(p)  # the fixture itself is valid Vorbis
        with taglib_pybind.File(p) as f:
            fields = f.xiph_fields()
            self.assertEqual(fields[0], ("MALFORMED_NO_EQUALS", ""))
            self.assertEqual(fields[1], ("BAD�KEY", "val�ue"))
            # Removing a name matching the no-'=' entry must NOT delete it
            f.xiph_remove("MALFORMED_NO_EQUALS")
            f.xiph_set("TITLE", ["Clean"])
            f.save()
        raw_after = p.read_bytes()
        self.assertIn(struct.pack("<I", len(entry_no_eq)) + entry_no_eq, raw_after)
        self.assertIn(struct.pack("<I", len(entry_bad_utf8)) + entry_bad_utf8, raw_after)
        assert_decodes(p)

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

    def test_empty_values_nuls_and_case_behave_the_same_in_flac_and_ogg(self):
        for ext in (".flac", ".ogg", ".opus"):
            with self.subTest(ext):
                p = self.audio(f"a{ext}")
                with taglib_pybind.File(p) as f:
                    f.xiph_set("myField", ["first\x00second", ""])
                    f.xiph_set("Empty", [""])
                    f.save()
                with taglib_pybind.File(p) as f:
                    f.xiph_set("TITLE", ["t"])
                    f.save()
                    self.assertEqual(f.xiph_fields()[-4:], [
                        ("myField", "first\x00second"), ("myField", ""), ("Empty", ""), ("TITLE", "t"),
                    ])
                assert_decodes(p)

    def test_flac_comments_pictures_and_padding(self):
        p = self.audio("a.flac")
        tags = FLAC(p)
        pic = Picture()
        pic.type, pic.mime, pic.data = 3, "image/jpeg", b"\xff\xd8 jpeg-ish"
        tags.add_picture(pic)
        tags["serato_markers_v2"] = ["YXBwbGljYXRpb24="]
        tags.save()

        with taglib_pybind.File(p) as f:
            self.assertIn(("serato_markers_v2", "YXBwbGljYXRpb24="), f.xiph_fields())  # names as written
            f.xiph_set("genre", ["Zouk", "Kompa"])
            f.xiph_remove("NOT_THERE")
            f.save()
            self.assertIn(("genre", "Zouk"), f.xiph_fields())
            self.assertIn(("genre", "Kompa"), f.xiph_fields())
            f.xiph_set("GENRE", [])
            f.save()
            self.assertNotIn("genre", [k.lower() for k, _ in f.xiph_fields()])

        tags = FLAC(p)
        self.assertEqual([x.data for x in tags.pictures], [b"\xff\xd8 jpeg-ish"])
        self.assertEqual(tags["serato_markers_v2"], ["YXBwbGljYXRpb24="])
        self.assertNotIn("genre", tags)

    def test_flac_edit_keeps_other_fields_blocks_and_id3_byte_for_byte(self):
        p = self.audio("a.flac", tags={"TITLE": ["Old"]})
        md5 = audio_md5(p)
        blocks, _ = flac_blocks(p.read_bytes())
        vendor, entries = comment_entries(dict(blocks)[4])
        odd = [b"myField=first\x00second", b"myField=", b"lower=case", b"NOEQUALS"]
        app = (2, b"TEST" + b"application data")
        write_flac_blocks(p, [b for b in blocks if b[0] not in (1, 4)]
                          + [(4, ogg_comment_packet(b"", vendor, entries + odd)), app, (1, b"\x00" * 64)])
        id3 = id3v2_tag([id3v2_frame("TIT2", b"\x00In ID3", version=3)], version=3)
        p.write_bytes(id3 + p.read_bytes())  # an ID3v2.3 tag before fLaC
        id3_before = p.read_bytes()[:len(id3)]

        with taglib_pybind.File(p) as f:
            self.assertEqual(f.xiph_fields()[-4:], [
                ("myField", "first\x00second"), ("myField", ""), ("lower", "case"), ("NOEQUALS", ""),
            ])
            f.xiph_set("TITLE", ["New"])
            f.save()

        data = p.read_bytes()
        self.assertEqual(data[:len(id3)], id3_before)
        blocks_after, _ = flac_blocks(data)
        self.assertIn(app, blocks_after)
        self.assertEqual(blocks_after[0], blocks[0])  # STREAMINFO
        _, entries_after = comment_entries(dict(blocks_after)[4])
        self.assertEqual(entries_after, [e for e in entries if not e.upper().startswith(b"TITLE=")] + odd
                         + [b"TITLE=New"])
        self.assertEqual(audio_md5(p), md5)
        assert_decodes(p)

    def test_flac_save_without_edits_leaves_the_file_alone(self):
        p = self.audio("a.flac", tags={"TITLE": ["Same"]})
        before = p.read_bytes()
        mtime = p.stat().st_mtime_ns
        with taglib_pybind.File(p) as f:
            f.save()
        self.assertEqual(p.read_bytes(), before)
        self.assertEqual(p.stat().st_mtime_ns, mtime)

    def test_flac_without_a_comment_block_gets_one(self):
        p = self.audio("a.flac")
        blocks, _ = flac_blocks(p.read_bytes())
        write_flac_blocks(p, [b for b in blocks if b[0] != 4])
        md5 = audio_md5(p)
        with taglib_pybind.File(p) as f:
            self.assertEqual(f.xiph_fields(), [])
            f.xiph_set("TITLE", ["Added"])
            f.save()
        self.assertEqual(FLAC(p)["title"], ["Added"])
        self.assertEqual(audio_md5(p), md5)

    def test_flac_comments_too_big_for_a_block_are_refused(self):
        p = self.audio("a.flac", tags={"TITLE": ["Kept"], "ENCODER": ["enc"]})
        before = p.read_bytes()
        with taglib_pybind.File(p) as f:
            f.xiph_set("NOTE", ["x" * (16 << 20)])
            self.assertRaisesRegex(taglib_pybind.Error, "FLAC metadata block", f.save)
            f.xiph_set("NOTE", ["x" * (9 << 20)])
            f.xiph_set("OTHER", ["y" * (8 << 20)])  # each fits; together they don't
            self.assertRaisesRegex(taglib_pybind.Error, "FLAC metadata block", f.save)
        self.assertEqual(p.read_bytes(), before)
        self.assertEqual(FLAC(p)["title"], ["Kept"])

    def test_ogg_with_multiplexed_streams_is_not_written(self):
        require_ffmpeg("vorbis")
        p = self.dir / "two.ogg"
        subprocess.run([
            FFMPEG, "-nostdin", "-v", "error", "-y",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=0.5",
            "-f", "lavfi", "-i", "sine=frequency=880:duration=0.5",
            "-map", "0:a", "-map", "1:a", "-ac", "2", "-c:a", "vorbis", "-strict", "-2", str(p),
        ], check=True)
        self.assertEqual(audio_stream_count(p), 2)
        before = p.read_bytes()
        with taglib_pybind.File(p) as f:
            self.assertGreater(len(f.xiph_fields()), 0)
            f.xiph_set("TITLE", ["x"])
            self.assertRaisesRegex(taglib_pybind.Error, "multiplexed", f.save)
        self.assertEqual(p.read_bytes(), before)

    def test_tagged_stream_need_not_be_the_first(self):
        require_ffmpeg("vorbis")
        require_ffmpeg("libopus")
        p = self.dir / "opus_then_vorbis.ogg"
        subprocess.run([
            FFMPEG, "-nostdin", "-v", "error", "-y",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=1.5",
            "-f", "lavfi", "-i", "sine=frequency=880:duration=0.5",
            "-map", "0:a", "-map", "1:a", "-c:a:0", "libopus", "-c:a:1", "vorbis", "-ac:a:1", "2", "-strict", "-2",
            "-metadata:s:a:1", "TITLE=The Vorbis one", str(p),
        ], check=True)
        with taglib_pybind.File(p) as f:  # TagLib reads the Vorbis stream, the second one
            self.assertIn(("TITLE", "The Vorbis one"), f.xiph_fields())
            self.assertAlmostEqual(f.length, 0.5, delta=0.05)
            self.assertEqual(f.sample_rate, 44100)
            f.xiph_set("TITLE", ["x"])
            self.assertRaisesRegex(taglib_pybind.Error, "multiplexed", f.save)

    def test_chained_ogg_reports_the_first_streams_length_and_saves(self):
        for ext in (".ogg", ".opus"):
            with self.subTest(ext):
                first = self.audio(f"first{ext}", seconds=0.6)
                second = self.audio(f"second{ext}", seconds=1.2, extra_args=["-serial_offset", "1000"])
                chained = self.dir / f"chained{ext}"
                tail = second.read_bytes()
                chained.write_bytes(first.read_bytes() + tail)
                with taglib_pybind.File(first) as f:
                    expected = f.length
                with taglib_pybind.File(chained) as f:
                    self.assertAlmostEqual(f.length, expected, delta=0.002)
                    self.assertAlmostEqual(f.length, 0.6, delta=0.05)
                    f.xiph_set("TITLE", ["x" * 9000])  # more comment pages than before
                    f.save()
                    self.assertAlmostEqual(f.length, expected, delta=0.002)
                data = chained.read_bytes()
                self.assertTrue(data.endswith(tail))  # the second stream untouched
                # ffmpeg reports timestamp errors for any chained file, so decode the edited first link alone
                first_link = self.dir / f"link{ext}"
                first_link.write_bytes(data[:-len(tail)])
                assert_decodes(first_link)


class TestWav(BindingCase):
    def test_duplicate_id3_chunks_refuse_save(self):
        p = self.audio("a.wav")
        wav = p.read_bytes()
        body = wav[8:]
        for chunk_id, title in ((b"ID3 ", b"First"), (b"id3 ", b"Second")):
            tag = id3v2_tag([id3v2_frame("TIT2", b"\x03" + title)])
            body += chunk_id + struct.pack("<I", len(tag)) + tag + b"\0" * (len(tag) % 2)
        before = b"RIFF" + struct.pack("<I", len(body)) + body
        p.write_bytes(before)
        with taglib_pybind.File(p) as f:
            self.assertEqual([frame["text"] for frame in f.id3v2_frames()], [["First"]])
            f.id3v2_remove([0])
            self.assertRaisesRegex(taglib_pybind.Error, "multiple ID3v2 chunks", f.save)
        self.assertEqual(p.read_bytes(), before)

    def test_chunk_crossing_riff_boundary_is_rejected(self):
        p = self.audio("a.wav")
        wav = p.read_bytes()
        p.write_bytes(wav[:4] + struct.pack("<I", len(wav) - 8 - 100) + wav[8:])
        self.assertRaisesRegex(taglib_pybind.Error, "beyond the declared RIFF size", taglib_pybind.File, p)

    def test_bytes_outside_riff_container_are_not_treated_as_chunks(self):
        p = self.audio("a.wav")
        tag = id3v2_tag([id3v2_frame("TIT2", b"\x03Outside")])
        trailing = b"ID3 " + struct.pack("<I", len(tag)) + tag + b"\0" * (len(tag) % 2)
        p.write_bytes(p.read_bytes() + trailing)
        with taglib_pybind.File(p) as f:
            self.assertFalse(f.has_id3v2)
            f.id3v2_add("TIT2", b"\x03Inside")
            f.save()
        data = p.read_bytes()
        end = struct.unpack_from("<I", data, 4)[0] + 8
        self.assertEqual(data[end:], trailing)
        self.assertEqual(WAVE(p).tags["TIT2"].text, ["Inside"])

    def test_header_only_and_audio_less_wav_are_rejected(self):
        p = self.dir / "empty.wav"
        p.write_bytes(b"RIFF" + struct.pack("<I", 4) + b"WAVE")
        self.assertRaisesRegex(taglib_pybind.Error, "WAVE", taglib_pybind.File, p)
        wav = self.audio("a.wav").read_bytes()
        chunks, _ = riff_chunks(wav)
        fmt_only = b"WAVE" + b"".join(cid + struct.pack("<I", len(d)) + d for cid, d in chunks if cid == b"fmt ")
        p.write_bytes(b"RIFF" + struct.pack("<I", len(fmt_only)) + fmt_only)
        self.assertRaisesRegex(taglib_pybind.Error, "no WAVE audio", taglib_pybind.File, p)
        # RF64 (over 4 GiB): its sizes are in a ds64 chunk, which saving would have to update
        p.write_bytes(b"RF64" + b"\xff" * 4 + wav[8:])
        self.assertRaisesRegex(taglib_pybind.Error, "RF64 and BW64", taglib_pybind.File, p)

    def test_id3_edit_leaves_ixml_bext_and_other_chunks_alone(self):
        p = self.audio("a.wav")
        md5 = audio_md5(p)
        data = p.read_bytes()
        ixml = "<?xml version='1.0'?><BWFXML><NOTE>é</NOTE></BWFXML>".encode("utf-16")
        bext = b"description".ljust(256, b"\x00") + b"\x01" * 346 + b"odd"
        extra = b"".join(cid + struct.pack("<I", len(d)) + d + (b"\x00" if len(d) & 1 else b"")
                         for cid, d in ((b"bext", bext), (b"iXML", ixml)))
        body = data[12:] + extra
        p.write_bytes(b"RIFF" + struct.pack("<I", len(body) + 4) + b"WAVE" + body)
        before_chunks, _ = riff_chunks(p.read_bytes())

        for title in ("First", "A much longer second title than the first"):
            with taglib_pybind.File(p) as f:
                f.id3v2_remove(list(range(len(f.id3v2_frames()))))
                f.id3v2_add("TIT2", b"\x03" + title.encode())
                f.save(4)
            after = p.read_bytes()
            chunks, riff_size = riff_chunks(after)
            self.assertEqual(riff_size, len(after) - 8)
            self.assertEqual([c for c in chunks if c[0].upper() != b"ID3 "], before_chunks)
            self.assertEqual(len([c for c in chunks if c[0].upper() == b"ID3 "]), 1)
            self.assertEqual(WAVE(p).tags["TIT2"].text, [title])
            self.assertEqual(audio_md5(p), md5)

        with taglib_pybind.File(p) as f:  # removing every frame removes the chunk
            f.id3v2_remove(list(range(len(f.id3v2_frames()))))
            f.save()
        self.assertEqual(riff_chunks(p.read_bytes())[0], before_chunks)


if __name__ == "__main__":
    unittest.main()
