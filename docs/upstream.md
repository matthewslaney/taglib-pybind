# Offering fixes to TagLib

## 1. Pull request: `File::rfind()` misses matches spanning two buffers

Ready on branch `fix-rfind-across-buffers` of a TagLib clone (`~/devstuff/taglib-upstream`), one commit on top of
master: the fix (as `patches/0001`) and `TestFile::testRFindAcrossBuffers`, which places "OggS" at every position
around two buffer boundaries. TagLib's test suite needs CppUnit to run (`brew install cppunit`, then build with
`-DBUILD_TESTING=ON`); check the new test fails without the fix and passes with it before opening the PR.

To submit: fork taglib/taglib on GitHub, push the branch to the fork, open a PR. The commit message explains the bug.

## 2. Issue: XiphComment changes field names and values it didn't need to

Draft:

> **XiphComment upper-cases field names and truncates values at a zero byte when saving**
>
> When a FLAC, Ogg Vorbis or Opus file is saved, `Ogg::XiphComment` writes every field name upper-cased and every
> value up to its first zero byte, even for fields the application never touched. Field names are case-insensitive
> by the Vorbis comment spec, but other software writes and expects particular spellings; and values may legitimately
> contain zero bytes. Serato DJ, for example, stores its cue points in Ogg files as `serato_markers2`, a value padded
> with zero bytes to 470 bytes: after any save through TagLib it becomes `SERATO_MARKERS2` and is cut to its content.
>
> Would you accept a change that keeps each field's name as it was read (lookups stay case-insensitive) and keeps
> values binary-safe, for example by storing them as read and only re-encoding fields that are set through the API?
> We've done this outside TagLib by parsing the comment packet ourselves and are happy to contribute it.

## 3. Issue: ID3v2 frames rewritten differently from how they were read

Draft:

> **Some ID3v2 frames don't survive a read and save unchanged**
>
> Saving a tag renders every frame again from what TagLib parsed, and a few kinds of content change on the way, even
> in frames the application didn't touch:
> - `CommentsFrame` and `UnsynchronizedLyricsFrame` keep their text only up to the first zero byte, so a comment
>   holding several null-separated strings loses all but the first.
> - `TextIdentificationFrame` drops empty strings from its field list, so a TXXX frame whose first value is empty
>   (Traktor stores binary data in such frames) is written back shifted.
> - TCON values starting with "(" are read as ID3v1 genre references, so "(Live) Jazz" becomes " Jazz".
> - UTF-16 text written with a terminating zero is written back without it (harmless, but not byte-identical).
>
> One general approach: keep each parsed frame's original bytes and write those back unless the frame was modified
> through the API. We do this today with a custom `FrameFactory` that compares each frame's rendering with its
> original data and substitutes an `UnknownFrame` holding the original bytes on save. Would something like that be
> welcome in TagLib itself, or would you rather fix the individual cases?
