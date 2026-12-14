# taglib-pybind

A Python binding to [TagLib](https://taglib.org)'s tags as they are stored: ID3v2 frames (MP3, AAC, WAV), MP4
items (M4A) and Vorbis comments (FLAC, Ogg Vorbis, Opus), plus each file's length, bitrate, sample rate and FLAC audio
MD5. It doesn't map field names between formats: the caller decides which frame or item a field goes in.

Pre-release: this is the first, low-level part of a complete binding to TagLib; see docs/plan.md.

```python
import taglib_pybind
with taglib_pybind.File("song.mp3") as f:
    f.id3v2_version                      # 2, 3 or 4, None without a tag
    f.id3v2_frames()                     # [{"id": "TIT2", "text": ["Song"], "data": b"..."}, ...] in the file's order
    f.id3v2_remove([0])                  # by position in that list
    f.id3v2_add("TXXX", b"\x03ENERGY\x008")   # a frame's ID3v2.4 field bytes, written as given
    f.save(id3v2_version=3)              # TagLib converts frames and text encodings for ID3v2.3
```

`taglib_pybind.Error` (a `ValueError`) is raised for a file TagLib can't read, or a save that would lose or damage
data; a missing or unreadable file, or a failed write, raises Python's own `OSError`.

## Saving

`save()` never writes the file in place. It copies the file next to itself, writes the copy, flushes it to disk,
reads it back to check it and only then renames it over the original, so a failed write (a full disk, a quota) raises
`OSError` and leaves the original as it was. After a failed save the `File` is read again from disk, and its unsaved
edits are gone. (If the rename succeeds but flushing the directory afterwards fails, the save has happened; `OSError`
says so.) A `save()` with nothing changed writes nothing, unless it's given an ID3v2 version: `save(3)` rewrites an
ID3v2 tag as version 3, and an edited ID3v2 tag is saved as version 4 by default. Because of the rename:

- saving needs permission to create files in the file's directory, not only to write the file;
- the file keeps its permissions, and its owner and group where the process may set them; also its ACLs and extended
  attributes on macOS and Linux, and its ACL, attributes and NTFS named streams on Windows. A hard link to the file
  keeps the old contents; a symbolic link is followed, so the file it points to is the one replaced;
- `save()` refuses (with `Error`) to write a file that was replaced, moved or changed since it was opened or last
  saved, for example by another `File` on the same path: open it again to edit it. Saves by taglib-pybind take turns,
  across processes on the same machine, where the filesystem supports locking; another program that writes the file
  can still change it between the last check and the rename;
- on Windows the file is replaced while other programs have it open, as on macOS and Linux, if they let it be deleted
  (most do). Before Windows 10 1709, and on FAT drives, a file another program has open can't be saved.

A `File` can be shared between threads: its methods run one at a time, and `save()` lets other Python threads run
while it writes.

## What is written back as it was

- **ID3v2**: frames the caller didn't change, and frames added with `id3v2_add()`, keep their field bytes. TagLib
  writes every frame header without flags, so a frame's grouping byte is dropped (its fields are kept), and a tag
  holding an encrypted or compressed frame isn't saved until that frame is removed. Saving as ID3v2.3, TagLib converts
  ID3v2.4-only text encodings and date frames, and writes TCON again from its text at the end of the tag. An MP3's
  ID3v1 tag, when it has one, takes the fields the ID3v2 tag has; fields the ID3v2 tag lacks stay as they were.
- **MP4**: values are checked against the way TagLib writes an item of that name, so one TagLib would truncate or
  drop is refused when it is set (`tmpo` and `trkn` hold 16-bit numbers; free-form names are `----:mean:name`). An
  empty list removes an item; `stem` is bytes. A file with items TagLib would drop or merge when it writes the tag
  (values of different data types in one item, items it can't read) isn't saved until those items are set or removed.
- **Vorbis comments**: read and written by taglib-pybind itself, byte for byte, for FLAC as well as Ogg: names keep
  their case, values may hold zero bytes and be empty, and new fields go at the end. A FLAC file's other metadata
  blocks and any ID3 tag are left as they are; comments that don't fit a FLAC metadata block (16 MiB) are refused.
  An Ogg file whose logical streams are multiplexed (interleaved) isn't saved, as TagLib's Ogg layer would write over
  the other streams' pages. In a chained Ogg file, `length` and `bitrate` are those of the first stream, whose tags
  these are.
- **WAV**: the ID3v2 chunk is written by taglib-pybind; the file's other chunks (bext, iXML, LIST, ...) are left as
  they are. The reader requires `fmt ` and `data` chunks inside the declared RIFF container. Saving a WAV with multiple
  ID3v2 chunks raises `Error`. RF64 and BW64 are unsupported.

## Building

Wheels are built for CPython 3.9 and later on Linux (glibc and musl), macOS and Windows, x86-64 and ARM64. The
Windows module has the C++ runtime built in, so it doesn't need the Visual C++ Redistributable; Windows has no
free-threaded wheels.

Built with scikit-build-core and pybind11; TagLib 2.3.2 is built in as a static library, from the archive in the
sdist or, from a git checkout, downloaded (and checked against its SHA-256). Building from source needs a C++17
compiler, Git (to apply the changes in patches/) and CMake 3.24 or later (pip installs one if the system's is older):

```bash
pip install .                                    # this machine's architecture
ARCHFLAGS="-arch arm64 -arch x86_64" pip wheel .  # a macOS universal2 wheel
```

`.github/workflows/release.yml` builds and tests the sdist and the wheels, and publishes them when a GitHub release is
published: see docs/releasing.md.

## Tests

The tests need mutagen (an independent reader) and ffmpeg and ffprobe on `PATH`, which make the test audio. Install
the extension first, then run the tests against the installed copy:

```bash
pip install . && pip install --group test        # or: pip install mutagen
python -m unittest -v
```

The tests need ffmpeg, with the encoders for every format, to make their audio, and fail without it. A few test what
only some platforms or filesystems have and are skipped elsewhere; one needs more than 1 GiB of memory.
`.github/workflows/tests.yml` runs the suite on Linux (x86-64 and ARM), macOS and Windows on every push, and builds
once with the oldest build tools the project declares; the release workflow runs it against every wheel.

## Licences

taglib-pybind is MIT licensed (LICENSE). TagLib is used under the Mozilla Public License 1.1
(licenses/TagLib-COPYING.MPL); licenses/TagLib-SOURCE.txt says where its source is and which changes were made to
it, and those changes (patches/) are included with every wheel. pybind11 is BSD licensed (licenses/pybind11-LICENSE).

## Changes to TagLib

- `0001-rfind-matches-across-buffers.patch`: `File::rfind` (searching backwards) missed a match spanning two of its
  1024-byte buffers. Ogg files lost their last page to it: about 1 in 340 reported a length a page short, or 0 when
  the file had one audio page. TagLib merged the same fix (#1497) after 2.3.2; the patch goes when a release has it.
