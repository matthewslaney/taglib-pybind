"""Make tests/data/multiplex-interleaved.ogg from tests/data/multiplex.ogg.

The Vorbis comment header is padded with a COMMENT field so that it spans two pages, and a page of the Theora
stream is moved between those two pages. Every page stays valid (CRCs and the Vorbis stream's sequence numbers are
recomputed); the Theora pages are copied unchanged.

    python3 make_multiplex_interleaved.py tests/data/multiplex.ogg tests/data/multiplex-interleaved.ogg
"""
import struct
import sys


def crc32(data):
    crc = 0
    for byte in data:
        crc ^= byte << 24
        for _ in range(8):
            crc = ((crc << 1) ^ 0x04C11DB7) & 0xFFFFFFFF if crc & 0x80000000 else (crc << 1) & 0xFFFFFFFF
    return crc


def read_pages(data):
    pages, pos = [], 0
    while data[pos:pos + 4] == b"OggS":
        flags, granule, serial, seq = data[pos + 5], *struct.unpack_from("<qII", data, pos + 6)
        nseg = data[pos + 26]
        segs = list(data[pos + 27:pos + 27 + nseg])
        body = data[pos + 27 + nseg:pos + 27 + nseg + sum(segs)]
        pages.append({"flags": flags, "granule": granule, "serial": serial, "seq": seq, "segs": segs, "body": body})
        pos += 27 + nseg + sum(segs)
    assert pos == len(data)
    return pages


def render(page):
    head = struct.pack("<4sBBqIIIB", b"OggS", 0, page["flags"], page["granule"], page["serial"], page["seq"], 0,
                       len(page["segs"]))
    raw = bytearray(head + bytes(page["segs"]) + page["body"])
    raw[22:26] = struct.pack("<I", crc32(raw))
    return bytes(raw)


def lacing(size):
    return [255] * (size // 255) + [size % 255]


def packets_of(pages):
    packets, current = [], b""
    for page in pages:
        at = 0
        for seg in page["segs"]:
            current += page["body"][at:at + seg]
            at += seg
            if seg < 255:
                packets.append(current)
                current = b""
    return packets


def main(src, dst):
    pages = read_pages(open(src, "rb").read())
    vorbis = next(p["serial"] for p in pages if p["flags"] & 2 and p["body"].startswith(b"\x01vorbis"))
    vorbis_pages = [p for p in pages if p["serial"] == vorbis]
    header_pages = []
    for page in vorbis_pages[1:]:
        header_pages.append(page)
        if len(packets_of(header_pages)) >= 2:
            break
    comment, setup = packets_of(header_pages)[:2]
    assert comment.startswith(b"\x03vorbis") and comment.endswith(b"\x01")

    # pad the comment header: vendor, count, fields..., framing bit
    vendor_len = struct.unpack_from("<I", comment, 7)[0]
    count_at = 11 + vendor_len
    count = struct.unpack_from("<I", comment, count_at)[0]
    field = b"COMMENT=" + b"Interleaved with a Theora page. " * 24
    comment = (comment[:count_at] + struct.pack("<I", count + 1) + comment[count_at + 4:-1]
               + struct.pack("<I", len(field)) + field + b"\x01")
    assert len(comment) > 510

    first_seq = header_pages[0]["seq"]
    page_a = {"flags": 0, "granule": -1, "serial": vorbis, "seq": first_seq, "segs": [255, 255],
              "body": comment[:510]}
    rest = comment[510:]
    page_b = {"flags": 1, "granule": 0, "serial": vorbis, "seq": first_seq + 1,
              "segs": lacing(len(rest)) + lacing(len(setup)), "body": rest + setup}
    delta = 2 - len(header_pages)

    out, pulled = [], None
    for page in pages:
        if page is pulled:
            continue
        if page is header_pages[0]:
            out.append(page_a)
            # the next Theora page not yet written goes between the two comment pages
            pulled = next(p for p in pages[pages.index(page):] if p["serial"] != vorbis and not p["flags"] & 2)
            out.append(pulled)
            out.append(page_b)
        elif any(page is h for h in header_pages):
            continue
        else:
            if page["serial"] == vorbis and page["seq"] > header_pages[-1]["seq"]:
                page = dict(page, seq=page["seq"] + delta)
            out.append(page)
    open(dst, "wb").write(b"".join(render(p) for p in out))


if __name__ == "__main__":
    main(*sys.argv[1:3])
