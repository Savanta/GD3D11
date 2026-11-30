#!/usr/bin/env python3
"""Decode Gothic GOTHIC ZTEX textures to DDS, without the game.

Header (36 bytes, little endian):
    0  "ZTEX"
    4  version (0)
    8  format code
   12  width           (the full-resolution level)
   16  height
   20  mip count
   24  reference width
   28  reference height
   32  average colour (4 bytes)
   36  payload - block data, smallest mip first

The format code is not stable across the game/mod builds (7, 8, 9, 10, 16 and 32 all occur), so the
block kind is taken from the payload size instead: a BC1 chain is w*h/2 for the top level (8 bytes per
4x4 block), BC3 is w*h, RGBA8 is w*h*4. A file that stores only the top mip matches the same numbers
divided by the chain factor, so both layouts are accepted.

An earlier version of this tool read the mip count as the format, took the format from +20 and started
the payload at +32; it "worked" only when the mip count happened to be 8/16/32 and produced noise for
everything else.
"""
import argparse
import math
import pathlib
import struct
import sys

import numpy as np

MAGIC = b"ZTEX"
HEADER = 36


def level_dims(width, height, mips):
    out = []
    w, h = width, height
    for _ in range(max(mips, 1)):
        out.append((max(w, 1), max(h, 1)))
        w, h = max(w // 2, 1), max(h // 2, 1)
    return out


def expected_sizes(width, height, mips):
    """Payload size per block kind and layout, for the whole chain and for the top mip alone."""
    dims = level_dims(width, height, mips)
    bc1_chain = sum(math.ceil(w / 4) * math.ceil(h / 4) * 8 for w, h in dims)
    bc3_chain = sum(math.ceil(w / 4) * math.ceil(h / 4) * 16 for w, h in dims)
    rgba_chain = sum(w * h * 4 for w, h in dims)
    bc1_top = math.ceil(width / 4) * math.ceil(height / 4) * 8
    bc3_top = math.ceil(width / 4) * math.ceil(height / 4) * 16
    rgba_top = width * height * 4
    return {
        ("BC1", "chain"): bc1_chain,
        ("BC3", "chain"): bc3_chain,
        ("RGBA8", "chain"): rgba_chain,
        ("BC1", "top"): bc1_top,
        ("BC3", "top"): bc3_top,
        ("RGBA8", "top"): rgba_top,
    }


def parse_ztex(blob: bytes):
    if not blob.startswith(MAGIC):
        raise ValueError("not a ZTEX texture")
    fmt, width, height, mips = struct.unpack_from("<IIII", blob, 8)
    raw = blob[HEADER:]
    mips = max(mips, 1)
    sizes = expected_sizes(width, height, mips)
    # 16 bytes of slack: some builds align the payload.
    best = min(sizes.items(), key=lambda kv: abs(kv[1] - len(raw)))
    if abs(best[1] - len(raw)) > 16:
        raise ValueError(
            "payload %d B nie pasuje do zadnego ukladu %dx%d/%d mips (format %d)"
            % (len(raw), width, height, mips, fmt))
    (kind, layout) = best[0]
    # The chain is SMALLEST FIRST - lib/ZenKit/src/Texture.cc, the vendored reference implementation
    # of this container: 1x1, 2x2, ... width x height. Level 0 is therefore the LAST block run, and a
    # reader that starts at the payload's first byte decodes small mips as if they were the wall.
    # Do not decide this by eye or by colour count: both ends of a wall texture look like masonry, and
    # noise has the most unique colours of all. The header offset is 36 (not 40, not 32): reading at
    # 40 is what produces pure colour noise.
    unit = 8 if kind == "BC1" else (16 if kind == "BC3" else 4)
    top = (math.ceil(width / 4) * math.ceil(height / 4) * unit) if kind != "RGBA8" else width * height * 4
    payload = raw[len(raw) - top:] if len(raw) >= top else raw
    return kind, width, height, mips, layout, payload, fmt


def dds_header(width: int, height: int) -> bytes:
    flags = 0x1 | 0x2 | 0x4 | 0x1000 | 0x8       # caps|height|width|pixfmt|pitch
    caps = 0x1000
    pf = struct.pack("<IIIIIIII", 32, 0x41, 0, 32, 0x00FF0000, 0x0000FF00, 0x000000FF, 0xFF000000)
    return (b"DDS " + struct.pack("<IIIIIII", 124, flags, height, width, width * 4, 0, 1)
            + b"\0" * 44 + pf + struct.pack("<IIIII", caps, 0, 0, 0, 0))


def _expand565(c: np.ndarray) -> np.ndarray:
    r = ((c >> 11) & 0x1F) * 255 // 31
    g = ((c >> 5) & 0x3F) * 255 // 63
    b = (c & 0x1F) * 255 // 31
    return np.dstack([r, g, b]).astype(np.uint8)


def _blocks(payload: bytes, width: int, height: int, stride: int):
    bw, bh = math.ceil(width / 4), math.ceil(height / 4)
    need = bw * bh * stride
    data = np.frombuffer(payload[:need].ljust(need, b"\0"), dtype=np.uint8).reshape(bh, bw, stride)
    return data, bw, bh


def decode_bc1(payload: bytes, width: int, height: int) -> np.ndarray:
    data, bw, bh = _blocks(payload, width, height, 8)
    c0 = data[..., 0:2].copy().view("<u2")[..., 0].astype(np.uint32)
    c1 = data[..., 2:4].copy().view("<u2")[..., 0].astype(np.uint32)
    idx = np.frombuffer(data[..., 4:8].tobytes(), dtype=np.uint8).reshape(bh, bw, 4)
    bits = np.unpackbits(idx, axis=2)[..., ::-1].reshape(bh, bw, 16, 2)
    sel = (bits[..., 0] * 1 + bits[..., 1] * 2).astype(np.uint8)   # 2-bit indices
    e0, e1 = _expand565(c0).astype(np.int16), _expand565(c1).astype(np.int16)
    # Two legal modes: c0 > c1 gives four opaque colours, otherwise the third is a 1/2 mix and the
    # fourth is transparent black. Opaque walls normally use the first, but reading only that one
    # shifts every gradient on a map authored the other way round.
    four = np.stack([e0, e1, (2 * e0 + e1) // 3, (e0 + 2 * e1) // 3], axis=2)
    three = np.stack([e0, e1, (e0 + e1) // 2, np.zeros_like(e0)], axis=2)
    table = np.where((c0 > c1)[..., None, None], four, three)
    picked = np.take_along_axis(table, sel[..., None].repeat(3, axis=-1), axis=2)
    return picked.reshape(bh, 4, bw, 4, 3).transpose(0, 2, 1, 3, 4).reshape(bh * 4, bw * 4, 3)[:height, :width].astype(np.uint8)


def decode_bc3(payload: bytes, width: int, height: int) -> np.ndarray:
    data, bw, bh = _blocks(payload, width, height, 16)
    a0 = data[..., 0].astype(np.int16)[..., None]
    a1 = data[..., 1].astype(np.int16)[..., None]
    aidx = np.frombuffer(data[..., 2:8].tobytes(), dtype=np.uint8).reshape(bh, bw, 6)
    abits = np.unpackbits(aidx, axis=2)[..., ::-1].reshape(bh, bw, 16, 3)
    asel = (abits[..., 0] * 1 + abits[..., 1] * 2 + abits[..., 2] * 4).astype(np.int16)
    # Eight-step interpolation when a0 > a1, six steps + 0/255 when it is not (DXT5 alpha block).
    eight = np.concatenate(
        [a0, a1, a0 + (a1 - a0) * np.arange(1, 7, dtype=np.int16) / 7.0], axis=2).astype(np.int16)
    six = np.concatenate(
        [a0, a1, a0 + (a1 - a0) * np.arange(1, 5, dtype=np.int16) / 5.0,
         np.zeros_like(a0), np.full_like(a0, 255)], axis=2).astype(np.int16)
    atlas = np.where((a0 > a1)[..., None], eight, six)
    alpha = np.take_along_axis(atlas, asel, axis=2)
    amap = alpha.reshape(bh, 4, bw, 4).transpose(0, 2, 1, 3).reshape(bh * 4, bw * 4)[:height, :width]
    color = decode_bc1(np.ascontiguousarray(data[..., 8:16]).tobytes(), width, height)
    return np.dstack([color, amap]).astype(np.uint8)


def convert(src: pathlib.Path, outdir: pathlib.Path) -> bool:
    blob = src.read_bytes()
    try:
        kind, width, height, mips, layout, payload, fmt = parse_ztex(blob)
    except ValueError as exc:
        print("  %s: %s" % (src.name, exc), file=sys.stderr)
        return False
    if kind == "BC1":
        img = decode_bc1(payload, width, height)
    elif kind == "BC3":
        img = decode_bc3(payload, width, height)
    else:
        img = np.frombuffer(payload[:width * height * 4].ljust(width * height * 4, b"\0"),
                            dtype=np.uint8).reshape(height, width, -1)[..., :4]
    if img.shape[2] == 3:
        img = np.dstack([img, np.full(img.shape[:2] + (1,), 255, np.uint8)])
    bgra = img[..., [2, 1, 0, 3]]
    outdir.mkdir(parents=True, exist_ok=True)
    (outdir / (src.stem + ".DDS")).write_bytes(dds_header(width, height) + bgra.tobytes())
    print("  %-42s %s %dx%d format %d -> %s.DDS" % (src.name, kind, width, height, fmt, src.stem))
    return True


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("src")
    ap.add_argument("outdir")
    ap.add_argument("--match", default=None)
    ap.add_argument("--limit", type=int, default=0)
    args = ap.parse_args()
    src = pathlib.Path(args.src)
    files = sorted(src.glob("*.TEX")) if src.is_dir() else [src]
    if args.match:
        files = [f for f in files if args.match.lower() in f.name.lower()]
    if args.limit:
        files = files[:args.limit]
    done = sum(1 for f in files if convert(f, pathlib.Path(args.outdir)))
    print("przekonwertowane: %d z %d" % (done, len(files)))
    return 0 if done == len(files) else 1


if __name__ == "__main__":
    sys.exit(main())
