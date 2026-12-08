"""Génère les icônes PNG de la PWA sans dépendance (encodeur PNG minimal, anticrénelage analytique).

Motif : deux cercles qui se chevauchent — camp A (bleu), camp B (orange) — et leur intersection violette,
la couleur de l'arbitre.

    .venv\\Scripts\\python scripts\\make_icons.py
"""
from __future__ import annotations

import math
import struct
import zlib
from pathlib import Path

OUT = Path(__file__).resolve().parent.parent / "static" / "icons"

BG = (246, 244, 239)
A = (47, 95, 208)
B = (217, 100, 26)
ARB = (106, 66, 184)


def coverage(x: float, y: float, cx: float, cy: float, r: float) -> float:
    """Part du pixel couverte par le disque (distance signée au bord, largeur ~1 px)."""
    return max(0.0, min(1.0, r - math.hypot(x - cx, y - cy) + 0.5))


def blend(ca: float, cb: float) -> bytes:
    """Pondère directement les 4 régions (fond, A seul, B seul, intersection) : pas de liseré sur les bords."""
    both = min(ca, cb)
    wa, wb = ca - both, cb - both
    wbg = max(0.0, 1.0 - wa - wb - both)
    return bytes(round(wbg * g + wa * a + wb * b + both * v) for g, a, b, v in zip(BG, A, B, ARB))


def render(size: int, scale: float = 1.0) -> bytes:
    r = size * 0.25 * scale
    cy = size / 2
    cxa, cxb = size * (0.5 - 0.12 * scale), size * (0.5 + 0.12 * scale)
    rows = []
    for j in range(size):
        row = bytearray([0])  # filtre PNG « None »
        y = j + 0.5
        for i in range(size):
            x = i + 0.5
            row += blend(coverage(x, y, cxa, cy, r), coverage(x, y, cxb, cy, r))
        rows.append(bytes(row))
    return b"".join(rows)


def write_png(path: Path, size: int, scale: float = 1.0) -> None:
    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    raw = render(size, scale)
    png = (b"\x89PNG\r\n\x1a\n"
           + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0))
           + chunk(b"IDAT", zlib.compress(raw, 9))
           + chunk(b"IEND", b""))
    path.write_bytes(png)
    print(f"{path.name} ({size}px, {len(png) // 1024} Ko)")


if __name__ == "__main__":
    OUT.mkdir(parents=True, exist_ok=True)
    write_png(OUT / "icon-192.png", 192)
    write_png(OUT / "icon-512.png", 512)
    write_png(OUT / "apple-touch-icon.png", 180)          # iOS applique son propre arrondi
    write_png(OUT / "icon-maskable-512.png", 512, 0.82)   # motif réduit : reste dans la zone sûre des masques Android
