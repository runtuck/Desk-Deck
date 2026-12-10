"""Draws the Desk Deck app icon (four rounded tiles on dark) as PNGs, standard library only."""
import struct
import sys
import zlib
from pathlib import Path


def png(size: int) -> bytes:
    bg, tile, accent = (11, 13, 18), (40, 46, 60), (217, 119, 87)
    pad, gap = size * 0.18, size * 0.07
    cell = (size - 2 * pad - gap) / 2
    r = cell * 0.22
    tiles = [(pad, pad, accent), (pad + cell + gap, pad, tile), (pad, pad + cell + gap, tile), (pad + cell + gap, pad + cell + gap, tile)]

    def inside(x, y, tx, ty):
        cx, cy = min(max(x, tx + r), tx + cell - r), min(max(y, ty + r), ty + cell - r)
        return (x - cx) ** 2 + (y - cy) ** 2 <= r * r

    rows = []
    for y in range(size):
        row = bytearray([0])
        for x in range(size):
            c = bg
            for tx, ty, col in tiles:
                if inside(x + 0.5, y + 0.5, tx, ty):
                    c = col
                    break
            row += bytes(c)
        rows.append(bytes(row))
    chunk = lambda t, d: struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(b"".join(rows), 9)) + chunk(b"IEND", b""))


out = Path(sys.argv[1])
for s in (180, 192, 512):
    (out / f"icon-{s}.png").write_bytes(png(s))
