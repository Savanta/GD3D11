#!/usr/bin/env python3
"""Bake a height map from a brick/block diffuse, with the bevel matched to the plate size.

Why this exists: the current --masonry bake thresholds luminance into a *speckled* mask and then blurs it
with a fixed 9 px kernel. On a wall texture that averages the faces away - measured on STEINWAECHTER:
mask 37 % faces, blurred max 0.384, mean 0.000, std 0.012, so the written map is an almost constant 0 and
the domain stage sinks the surface by ReliefScale instead of raising bricks.

This version: median-filter the luminance (kills the speckle so a face is a plate), threshold at its own
Otsu, then pick the bevel radius that MAXIMISES the height variance - the kernel size that best matches the
plate size - and refuse the texture if the result still carries no structure.

Usage: bake_masonry_plates.py <diffuse.dds> <out_heights.dds> [--invert] [--min-std 0.10]
Prints one line: "<min_std> <std> <mean> <blur> <faces%>" and exits 1 if the map was rejected.
"""
import argparse
import math
import struct
import sys

import numpy as np
from PIL import Image, ImageDraw, ImageFilter

DDS_MAGIC = b"DDS "
HEADER_DX10 = 148


def luminance(img):
    a = np.asarray(img.convert("RGB"), dtype=np.float64)
    return (0.2126 * a[:, :, 0] + 0.7152 * a[:, :, 1] + 0.0722 * a[:, :, 2]) / 255.0


def otsu(u8):
    hist = np.bincount(u8.ravel(), minlength=256).astype(np.float64)
    total = hist.sum()
    sum_all = (np.arange(256) * hist).sum()
    sum_b = w_b = 0.0
    best, thr = -1.0, 128
    for t in range(256):
        w_b += hist[t]
        if w_b == 0:
            continue
        w_f = total - w_b
        if w_f == 0:
            break
        sum_b += t * hist[t]
        between = w_b * w_f * ((sum_b / w_b) - ((sum_all - sum_b) / w_f)) ** 2
        if between > best:
            best, thr = between, t
    return thr


def wrap_blur(mask_img, radius, w, h):
    r = int(max(1, math.ceil(3 * radius)))
    padded = Image.new("L", (w + 2 * r, h + 2 * r))
    for ty in (0, 1, 2):
        for tx in (0, 1, 2):
            padded.paste(mask_img, (tx * w, ty * h))
    return padded.filter(ImageFilter.GaussianBlur(radius)).crop((w, h, w + w, h + h))


def normalize(arr):
    lo, hi = float(arr.min()), float(arr.max())
    if hi - lo < 1e-9:
        return np.full_like(arr, 0.5)
    return (arr - lo) / (hi - lo)


def write_r8(path, values_u8, w, h):
    flags = 0x1 | 0x2 | 0x4 | 0x8 | 0x1000 | 0x80000
    header = bytearray(128)
    header[0:4] = DDS_MAGIC
    struct.pack_into("<I", header, 4, 124)
    struct.pack_into("<I", header, 8, flags)
    struct.pack_into("<I", header, 12, h)
    struct.pack_into("<I", header, 16, w)
    struct.pack_into("<I", header, 20, w)
    struct.pack_into("<I", header, 76, 32)
    struct.pack_into("<I", header, 80, 0x4)          # DDPF_FOURCC
    struct.pack_into("<I", header, 84, 0x30315844)   # 'DX10'
    struct.pack_into("<I", header, 108, 0x1000)
    dx10 = struct.pack("<IIIII", 61, 3, 0, 1, 0)     # R8_UNORM, TEXTURE2D, no array, no mips
    with open(path, "wb") as f:
        f.write(header)
        f.write(dx10)
        f.write(values_u8.tobytes())


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("src")
    ap.add_argument("out")
    ap.add_argument("--invert", action="store_true")
    ap.add_argument("--min-std", type=float, default=0.10)
    ap.add_argument("--median", type=int, default=3)
    ap.add_argument("--preview", default=None)
    args = ap.parse_args()

    img = Image.open(args.src).convert("RGB")
    w, h = img.size
    lum = luminance(img)
    u8 = (lum * 255).astype(np.uint8)
    smooth = u8
    if args.median >= 3:
        smooth = np.asarray(Image.fromarray(u8).filter(ImageFilter.MedianFilter(args.median)), dtype=np.uint8)
    thr = otsu(smooth)
    mask = (smooth > thr)
    if args.invert:
        mask = ~mask
    faces = float(mask.mean())
    mask_img = Image.fromarray((mask * 255).astype(np.uint8))

    # The bevel must match the plate size, and the plate size is not known in advance: sweep a few radii
    # and keep the one whose height field has the most structure. A too-large kernel flattens the faces
    # (std collapses), a too-small one leaves a one-pixel cliff that tessellates into spikes.
    best = None
    for radius in (0.7, 1.0, 1.5, 2.0, 3.0, 4.0, 6.0):
        field = np.asarray(wrap_blur(mask_img, radius, w, h), dtype=np.float64) / 255.0
        norm = normalize(field)
        std = float(norm.std())
        if best is None or std > best[0]:
            best = (std, radius, norm)
    std, radius, norm = best

    out = np.clip(np.round(norm * 255.0), 0, 255).astype(np.uint8)
    write_r8(args.out, out, w, h)
    if args.preview:
        Image.fromarray(out).resize((512, 512)).save(args.preview)
    print("%.3f %.3f %.3f %.1f %.1f" % (args.min_std, std, float(norm.mean()), radius, 100 * faces))
    if std < args.min_std:
        sys.exit(1)


if __name__ == "__main__":
    main()
