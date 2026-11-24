# Plan: all of TagLib, from Python

taglib-pybind is to be a complete, permissively licensed (MIT) Python binding to TagLib 2.x, published on PyPI with
wheels for macOS, Windows and Linux.

## Where the API comes from

Only from TagLib's own public headers and documentation: its classes, their names and their methods, made Pythonic
(properties for getters and setters, `snake_case`, lists and dicts for TagLib's lists and maps, Python exceptions
for failures). No other TagLib binding's code is read or used.

## Two layers, one package

**Everyday** (`taglib_pybind.File`, what most users need):
- open any format TagLib reads, from a path, a Python file object or bytes
- `tag`: title, artist, album, comment, genre, year, track
- `properties`: every field by name (TagLib's PropertyMap), read, set and removed; `unsupported` keys
- `complex_properties`: pictures and other binary items (TagLib 2's complex properties)
- `audio`: length, bitrate, sample rate, channels, plus each format's own audio details
- `save()`, `read_only`, a context manager that closes the file

**Full** (a module for each of TagLib's namespaces, with TagLib's class names):
- `mpeg` (File, Properties, Header, XingHeader), `id3v1` (Tag, genres), `id3v2` (Tag, Header, ExtendedHeader,
  Footer, and every frame class: text, user text, comments, unsynchronised and synchronised lyrics, pictures, general
  objects, unique file IDs, private, popularimeter, play counter, relative volume, event timing, ownership, URL and
  user URL, chapters and tables of contents, involved people)
- `ape` (Tag, Item, Footer), `xiph` (XiphComment, FLAC Picture), `flac` (File, metadata blocks, pictures)
- `ogg` (Vorbis, Opus, Speex, FLAC in Ogg; page and packet access), `mp4` (Tag, Item, CoverArt, chapters)
- `asf` (Tag, Attribute, Picture), `riff` (WAV and AIFF, Info tag), `mpc`, `wavpack`, `trueaudio`, `dsf`, `dsdiff`,
  `matroska` (Tag, SimpleTag, attachments, chapters), `shorten`, `mod`, `it`, `s3m`, `xm`

The first release's flat API (`id3v2_frames()`, `mp4_items()`, `xiph_fields()`, ...) stays until the full layer
covers it; ZippyTag pins a version and moves over then.

## Fixes beyond TagLib

TagLib's own behaviour is the default. Two fixes found for ZippyTag are options until TagLib takes them
(`File(path, keep_frames=True, exact_ogg_comments=True)`):
- `keep_frames`: ID3v2 frames the caller doesn't change are written back as read, not rendered again.
- `exact_ogg_comments`: Ogg comments read and written byte for byte, keeping names' case and zero bytes in values.

Plain bug fixes are applied to TagLib's source at build time (`patches/`) and offered upstream; each comes out
once a TagLib release has it.

## Phases

1. Everyday layer, file objects and bytes, the two options (3-4 days).
2. Full layer, format by format, with tests (about 2 weeks).
3. Packaging: wheels with cibuildwheel on GitHub Actions (macOS universal2; Linux manylinux x86_64 and aarch64;
   Windows x64 and arm64), type stubs, API docs, a release workflow (about a week).
4. 1.0 on PyPI.

## Tests

Each format gets files written and read back. Most are made by ffmpeg; formats it can't write (APE, Musepack,
DSF, DSDIFF, Shorten, tracker modules) use the sample files in TagLib's own source archive, which the build
already downloads, read from there rather than copied. mutagen is a test-only reference reader where an independent
check helps; it is never a dependency of the package.

## Upstream

| Fix | Status |
|---|---|
| `File::rfind` misses a match spanning two buffers (`patches/0001`) | patch and test ready to offer |
| XiphComment upper-cases field names and ends values at a zero byte | to raise as an issue first: a behaviour change |
| CommentsFrame ends text at a zero byte; TCON reads a genre starting with "(" as ID3v1 numbers | to raise as an issue first |
