"""Generate ps99/web/icon.ico with no image library.

A rounded dark tile with the cyan pulse mark from the dashboard's own logo, so
the taskbar button, the window and the shortcut all read as the same thing.
Rendered at 4x and box-filtered down, which is enough antialiasing for an icon.
"""
import struct
import zlib
from pathlib import Path

OUT = Path(__file__).resolve().parent.parent / "ps99" / "web" / "icon.ico"
SIZES = [256, 64, 48, 32, 16]
SS = 4  # supersample factor

BG_TOP = (0x2B, 0x34, 0x48)
BG_BOT = (0x14, 0x19, 0x24)
EDGE = (0x3B, 0x47, 0x5E)
CYAN = (0x4F, 0xD0, 0xFF)


def _rounded(x, y, w, h, r):
    """Inside a rounded square?"""
    cx = min(max(x, r), w - r)
    cy = min(max(y, r), h - r)
    return (x - cx) ** 2 + (y - cy) ** 2 <= r * r


def _seg_dist(px, py, x1, y1, x2, y2):
    dx, dy = x2 - x1, y2 - y1
    L = dx * dx + dy * dy
    t = 0.0 if L == 0 else max(0.0, min(1.0, ((px - x1) * dx + (py - y1) * dy) / L))
    qx, qy = x1 + t * dx, y1 + t * dy
    return ((px - qx) ** 2 + (py - qy) ** 2) ** 0.5


def render(size):
    """RGBA rows at `size`, rendered at size*SS and averaged down."""
    S = size * SS
    r = S * 0.23
    stroke = S * 0.085
    # the dashboard's pulse path, in unit coordinates
    pts = [(.12, .52), (.30, .52), (.42, .22), (.58, .80), (.70, .52), (.88, .52)]
    pts = [(x * S, y * S) for x, y in pts]

    big = []
    for y in range(S):
        row = []
        t = y / (S - 1)
        bg = tuple(int(BG_TOP[i] + (BG_BOT[i] - BG_TOP[i]) * t) for i in range(3))
        for x in range(S):
            if not _rounded(x, y, S, S, r):
                row.append((0, 0, 0, 0))
                continue
            px = bg
            # 1px-ish lighter edge
            if not _rounded(x, y, S, S, r - S * 0.035) is True and not _rounded(
                    x - S * 0.02, y, S, S, r):
                px = EDGE
            d = min(_seg_dist(x, y, *pts[i], *pts[i + 1]) for i in range(len(pts) - 1))
            if d <= stroke:
                px = CYAN
            row.append(px + (255,))
        big.append(row)

    out = []
    for y in range(size):
        row = []
        for x in range(size):
            acc = [0, 0, 0, 0]
            for dy in range(SS):
                for dx in range(SS):
                    p = big[y * SS + dy][x * SS + dx]
                    for i in range(4):
                        acc[i] += p[i] * (p[3] if i < 3 else 1)
            a = acc[3] / (SS * SS)
            if a <= 0:
                row.append((0, 0, 0, 0))
            else:
                row.append(tuple(int(acc[i] / max(1, acc[3])) for i in range(3)) + (int(a),))
        out.append(row)
    return out


def png(rows):
    size = len(rows)
    raw = b"".join(b"\x00" + bytes(v for px in row for v in px) for row in rows)

    def chunk(tag, data):
        c = tag + data
        return struct.pack(">I", len(data)) + c + struct.pack(">I", zlib.crc32(c))

    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 9))
            + chunk(b"IEND", b""))


def main():
    images = []
    for s in SIZES:
        print(f"  rendering {s}x{s}")
        images.append((s, png(render(s))))
    header = struct.pack("<HHH", 0, 1, len(images))
    entries, blobs = b"", b""
    offset = 6 + 16 * len(images)
    for s, data in images:
        entries += struct.pack("<BBBBHHII", 0 if s >= 256 else s, 0 if s >= 256 else s,
                               0, 0, 1, 32, len(data), offset)
        offset += len(data)
        blobs += data
    OUT.write_bytes(header + entries + blobs)
    print(f"wrote {OUT} ({OUT.stat().st_size / 1024:.1f} kB)")


if __name__ == "__main__":
    main()
