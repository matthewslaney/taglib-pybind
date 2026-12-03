# taglib-pybind

A Python binding to [TagLib](https://taglib.org)'s tags as they are stored: ID3v2 frames (MP3, AAC, WAV), MP4
items (M4A) and Vorbis comments (FLAC, Ogg Vorbis, Opus), plus each file's length, bitrate, sample rate and FLAC audio
MD5. It doesn't map field names between formats: the caller decides which frame or item a field goes in.

Pre-release: this is the first, low-level part of a complete binding to TagLib; see docs/plan.md.

```python
import taglib_pybind
with taglib_pybind.File("song.mp3") as f:
    f.id3v2_version                      # 3 or 4, None without a tag
    f.id3v2_frames()                     # [{"id": "TIT2", "text": ["Song"], "data": b"..."}, ...] in the file's order
    f.id3v2_remove([0])                  # by position in that list
    f.id3v2_add("TXXX", b"\x03ENERGY\x008")   # a frame's ID3v2.4 field bytes; TagLib parses them
    f.save(id3v2_version=3)              # TagLib converts frames and text encodings for ID3v2.3
```

`taglib_pybind.Error` (a `ValueError`) is raised for a file TagLib can't read or save; a missing or unreadable file raises
Python's own `OSError`.

Built with scikit-build-core and pybind11; TagLib 2.3.2 is downloaded (checked against its SHA-256) and built in as a
static library. Building from source needs a C++17 compiler, Git (to apply the changes in patches/), network access
for TagLib's archive, and CMake 3.24 or later (pip installs one if the system's is older):

```bash
pip install .                                    # this machine's architecture
ARCHFLAGS="-arch arm64 -arch x86_64" pip wheel .  # a macOS universal2 wheel
```

## Licences

taglib-pybind is MIT licensed (LICENSE). TagLib is used under the Mozilla Public License 1.1
(licenses/TagLib-COPYING.MPL); licenses/TagLib-SOURCE.txt says where its source is and which changes were made to
it, and those changes (patches/) are included with every wheel. pybind11 is BSD licensed (licenses/pybind11-LICENSE).

## Changes to TagLib

- `0001-rfind-matches-across-buffers.patch`: `File::rfind` (searching backwards) missed a match spanning two of its
  1024-byte buffers. Ogg files lost their last page to it: about 1 in 340 reported a length a page short, or 0 when
  the file had one audio page. To be offered to TagLib.

Ogg Vorbis and Opus comments are read and written by taglib-pybind itself from the comment packet (TagLib's XiphComment
upper-cases field names and ends values at a zero byte, which would change other apps' fields on every save).
