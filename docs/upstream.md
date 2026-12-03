# Offering fixes to TagLib

taglib-pybind works around these TagLib bugs today. Each one is either a branch ready to become a pull request or an
issue to raise first (a behaviour or API change the maintainers should decide on).

| | What | Where it stands |
|---|---|---|
| 1 | `File::rfind()` misses a match spanning two buffers | **Merged upstream** as #1497 (2026-11-27, another contributor). Drop `patches/0001` once a TagLib release includes it; the local branch `fix-rfind-across-buffers` is no longer needed |
| 2 | Ogg: saving a multiplexed file overwrites and renumbers other streams' pages | PR ready: branch `ogg-multiplexed-write` |
| 3 | Ogg: length taken from another stream's pages in multiplexed and chained files | PR ready: branch `ogg-multiplexed-length` |
| 4 | ID3v2: grouping byte read as a field; ID3v2.3 decompressed size read as synchsafe | PR ready: branch `id3v2-grouping-identity` (2 commits) |
| 5 | FLAC: a metadata block over 16 MiB is dropped and `save()` returns true | PR ready: branch `flac-too-large-block` |
| 6 | `FileStream` ignores failed writes, so a save on a full disk reports success | Issue to raise |
| 7 | WAV: every save rewrites the iXML and bext chunks (a UTF-16 iXML chunk is removed) | Issue to raise |
| 8 | MP4: items TagLib can't read are dropped on save; mixed value types merged | Issue to raise |
| 9 | XiphComment upper-cases field names and ends values at a zero byte | Issue to raise |
| 10 | Some ID3v2 frames don't survive a read and save unchanged | Issue to raise |

## The branches

All four are in the TagLib clone at `~/devstuff/taglib-upstream`, one commit each (two for the ID3v2 branch) on top of
master `f151d86c`. They are independent, merge with each other in any order, and with all four merged the whole suite
passes (659 tests). Each new test fails on master and passes with its fix.

To run TagLib's tests without installing CppUnit on the Mac, use a Debian container (the image is two lines:
`FROM debian:bookworm` and `apt-get install cmake g++ make libcppunit-dev zlib1g-dev ffmpeg`, tagged `taglib-dev`):

```bash
cd ~/devstuff/taglib-upstream
git checkout <branch>
docker run --rm -v "$PWD":/src:ro -v taglib-build:/build taglib-dev bash -c \
  'cmake -S /src -B /build -DBUILD_TESTING=ON -DWITH_ZLIB=ON >/dev/null && cmake --build /build -j8 && /build/tests/test_runner'
```

To submit: fork taglib/taglib on GitHub, push a branch to the fork, and open a pull request with the text below. The
commit messages already explain each change; the PR text is the same story, shorter.

One thing found on the way, not worth a PR of its own: in TagLib's own test suite,
`FrameFactory::setDefaultTextEncoding()` also turns on `useDefaultEncoding`, and `testSaveUTF16Comment` restores the
encoding but can't turn that back off, so every text frame parsed by a later ID3v2 test gets its encoding forced to
Latin-1. The ID3v2 test below avoids depending on it. Worth a sentence in that PR if a reviewer asks.

---

### PR 2: Ogg: Keep other streams' pages when writing a packet of a multiplexed stream

Since #1370, `Ogg::File` reads its packets from one logical bitstream, but `writePacket()` still works on the
physical file:

- It replaces every byte from the packet's first page to its last. If a page of another stream lies between them,
  that page is overwritten. In the new `tests/data/multiplex-interleaved.ogg`, a Theora page sits between the two
  pages of the Vorbis comment header; after setting the title, ffprobe finds no video stream in the file.
- When the packet takes a different number of pages, it renumbers the pages that follow, including other streams'
  pages, and it stops at the first end-of-stream page of any stream. So the edited stream's own later pages can keep
  their old numbers. Setting a 70,000-character title in `multiplex.ogg` does both: the Theora pages are renumbered,
  and the last Vorbis page isn't.

With this change, other streams' pages in the replaced range are kept, after the new pages, and only the edited
stream's pages are renumbered, up to its own last page (none, when the replaced pages end the stream). Files with
one logical bitstream are written exactly as before.

Tests: `testMultiplexedSaveRenumbersOnlyItsStream` and `testMultiplexedSaveKeepsInterleavedPages` check that the
Theora pages are byte-for-byte unchanged and that each stream's pages are numbered 0, 1, 2, … in file order. I also
edited both files with the `tagwriter` example: on master, ffprobe loses the video stream of the interleaved file;
with the fix, ffmpeg decodes both streams of every edited file.

`multiplex-interleaved.ogg` is made from `multiplex.ogg` by this script (the commit message describes what it does):

<details><summary>make_multiplex_interleaved.py</summary>

(paste `docs/upstream/make_multiplex_interleaved.py` from taglib-pybind; it reproduces the committed file byte for
byte)

</details>

### PR 3: Ogg: Take the length from the pages of the stream that is read

Vorbis, Opus and Speex compute their length from the granule positions of `firstPageHeader()` and
`lastPageHeader()`, which are the first and last pages of the *file*. In multiplexed and chained files those can
belong to another logical bitstream:

- `multiplex.ogg` with its last two pages swapped, so the Theora end-of-stream page comes last, reports 1 ms instead
  of 2000 ms, because the Theora granule position is read as a number of audio samples. (The existing test passes only
  because the Vorbis page happens to be last.)
- `empty.ogg` followed by `multiplex.ogg`, a chained file, reports the second link's 2177 ms instead of the first
  link's 3685 ms, although its comment is read from the first link.

With this change, both functions return the first and last pages of the logical bitstream the packets are read from,
once that stream is known. For a file with one logical bitstream they return the same pages as before. Both new tests
build their file from existing test data, so this PR adds no binary files.

### PR 4: ID3v2: grouping identity byte and ID3v2.3 decompressed size

Two bugs in `Frame::fieldData()`, one commit each:

1. **The grouping identity byte was read as part of the fields.** A frame with the grouping flag has a group ID byte
   before its fields in ID3v2.4 (4.1.2), or after a compressed frame's decompressed size in ID3v2.3 (3.3.1).
   `fieldData()` left it at the start of the field data, so in a grouped text frame the group ID was read as the text
   encoding: a UTF-8 "Tïtle" in a TIT2 frame with group 5 comes back as "TÃ¯tle". Saving then wrote the group byte as
   a field, without the flag. The byte is now skipped. Encrypted frames aren't decoded, so they keep their data as is.
2. **The ID3v2.3 decompressed size was read as synchsafe.** In ID3v2.3 it's a plain 32-bit integer. Read as
   synchsafe, a size with no byte above 0x7F comes out smaller: 300 (stored `00 00 01 2C`) becomes 172, and
   `zlib::decompress()` then cuts the frame's data to 172 bytes.

Tests: `testParseGroupedFrame` covers ID3v2.4 with and without a data length indicator, and ID3v2.3.
`testParseCompressedFrame23` checks a 300-byte frame, alone and grouped (the group byte doesn't count against the
decompressed size); built without zlib, it checks for an `UnknownFrame`.

### PR 5: FLAC: Fail to save instead of dropping a metadata block that is too large

A metadata block's length field has 24 bits. `FLAC::File::save()` removed any block that didn't fit and saved the
rest, returning true. Adding a 16 MiB field to the Vorbis comment therefore removed every comment from the file, and
the caller had no way to know. `save()` now returns false before writing anything, so the file keeps its metadata.
(As before, the in-memory block list has been prepared for the save by then; a later `save()` prepares it again the
same way.) Test: `testSaveTooLargeBlock`.

---

### Issue 6: A failed write isn't reported: `save()` returns true on a full disk

> `FileStream::writeBlock()` ignores what `fwrite()`/`WriteFile()` return, and closing the file ignores `fclose()`'s
> result. When a write fails partway (a full disk, a quota, a file-size limit, an I/O error), the formats' `save()`
> carries on and returns true, and the file can be left with its tag half-written and its audio shifted.
>
> To reproduce: limit the process's file size to the current size of an MP3 (`RLIMIT_FSIZE`, with `SIGXFSZ` ignored),
> then add a frame that grows the ID3v2 tag. `save()` returns true, and the file's audio packets no longer match.
>
> `IOStream::writeBlock()` returns void, so a full fix touches the API. Would you prefer an error flag on `IOStream`
> (for example `virtual bool hasWriteError() const`, set by `FileStream` and checked by each `save()`), or
> `writeBlock()`/`insert()` returning bool in a future major version? We worked around it in a binding with an
> `IOStream` that records the first failed read or write, writes to a copy of the file, and renames the copy over the
> original only after flushing it. We're happy to contribute the `FileStream` part either way.

### Issue 7: WAV: every save rewrites the iXML and bext chunks, and a UTF-16 iXML chunk is removed

> `RIFF::WAV::File::save()` removes and re-adds the `bext` and `iXML` chunks on every save, even `save(ID3v2)`, so
> they move to the end of the file. iXML is read with `String(chunkData, String::UTF8)` and written back as UTF-8, so
> an iXML chunk in another encoding is changed. A UTF-16 one decodes to an empty string, and the save then removes the
> chunk.
>
> Would you take a change that keeps both chunks' bytes as read, and rewrites a chunk only when
> `setiXMLData()`/`setBEXTData()` has been called? The same applies to the new iXML and bext APPLICATION blocks in FLAC.

### Issue 8: MP4: items TagLib can't read are dropped on save, and an item's values share one data type

> `MP4::Tag` keeps only the items `ItemFactory::parseItem()` returns as valid, and saving writes the item list from
> those alone, so any other item in the file is deleted, even when the application changed something else:
>
> - A `©nam` atom whose data atom has type 2 (UTF-16) instead of 1 is not read, and setting the album then deletes it.
>   (Reproduced with TagLib 2.3.2: the file had `©nam`, `©alb` and `©too`; after editing only `©alb` it had `©alb` and
>   `©too`.)
> - A free-form item whose name has an extra ':' is read, but `renderFreeForm()` rejects the name and drops it.
> - A free-form item whose values have different data types (each `data` atom has its own type, as mutagen keeps
>   them) is written with the first value's type for all of them; `parseFreeForm()` already logs "We currently don't
>   support values with multiple types".
>
> The renderer is chosen by the item's name, not its value type, so `setItem()` with the wrong kind of `Item` writes
> something else: `setItem("tmpo", Item(40000))` is saved as -25536 (16 bits), `setItem("trkn", Item(70000, 1))` as
> (4464, 1), `setItem("cpil", Item(256))` reads `m_bool` from the union holding `m_int`, and a list of byte vectors
> for `©nam` is saved as an empty atom and disappears.
>
> Proposal, for discussion before a PR: keep each atom's bytes as read and write them back unless the item was set
> through the API (as in issue 10 for ID3v2); give `Item` a list of per-value data types (`ItemPrivate` is behind a
> pointer, so this is ABI-compatible); and have `setItem()` or `save()` reject an item its name's renderer can't
> write. Which parts would you take?

### Issue 9: XiphComment changes field names and values it didn't need to

> When a FLAC, Ogg Vorbis or Opus file is saved, `Ogg::XiphComment` writes every field name upper-cased and every
> value up to its first zero byte, even for fields the application never touched. Field names are case-insensitive by
> the Vorbis comment spec, but other software writes and expects particular spellings, and values may legitimately
> contain zero bytes. Serato DJ, for example, stores its cue points in Ogg files as `serato_markers2`, a value padded
> with zero bytes to 470 bytes: after any save through TagLib it becomes `SERATO_MARKERS2` and is cut to its content.
> Empty values are dropped too.
>
> Would you accept a change that keeps each field's name as it was read (lookups stay case-insensitive) and keeps
> values binary-safe, for example by storing them as read and re-encoding only fields set through the API? We do this
> outside TagLib, by parsing the comment packet ourselves, and are happy to contribute it.

### Issue 10: Some ID3v2 frames don't survive a read and save unchanged

> Saving a tag renders every frame again from what TagLib parsed, and some content changes on the way, even in frames
> the application didn't touch:
>
> - `CommentsFrame` and `UnsynchronizedLyricsFrame` keep their text only up to the first zero byte, so a comment
>   holding several null-separated strings loses all but the first.
> - `TextIdentificationFrame` drops empty strings from its field list, so a TXXX frame whose first value is empty
>   (Traktor stores binary data in such frames) is written back shifted.
> - TCON values starting with "(" are read as ID3v1 genre references, so "(Live) Jazz" becomes " Jazz".
> - UTF-16 text written with a terminating zero is written back without it (harmless, but not byte-identical).
> - `Frame::Header::render()` writes no flags ("just blank for the moment"), so a frame's read-only and
>   discard-if-unknown status flags are lost.
>
> One general approach: keep each parsed frame's original bytes and write them back unless the frame was modified
> through the API. We do this today with a custom `FrameFactory` that compares each frame's rendering with its original
> data and substitutes an `UnknownFrame` holding the original bytes on save. Would something like that be welcome in
> TagLib itself, or would you rather fix the individual cases?
