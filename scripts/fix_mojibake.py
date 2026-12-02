"""Detecta y repara texto UTF-8 double-encoded (mojibake) en archivos HTML/texto.

Síntoma: "EmisiÃ³n" en vez de "Emisión", "Muito Work Â· Worldwide" en vez de
"Muito Work · Worldwide", "MWT â€” INTERNAL" en vez de "MWT — INTERNAL".

Uso:
    python scripts/fix_mojibake.py archivo.html            # solo diagnostico
    python scripts/fix_mojibake.py archivo.html --write    # repara in-place
    python scripts/fix_mojibake.py archivo.html --out out.html
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

# Bytes 0x80-0x9F de cp1252 (Windows-1252); el resto coincide con latin-1.
CP1252_EXTRA = {
    0x80: "\u20ac", 0x82: "\u201a", 0x83: "\u0192", 0x84: "\u201e",
    0x85: "\u2026", 0x86: "\u2020", 0x87: "\u2021", 0x88: "\u02c6",
    0x89: "\u2030", 0x8A: "\u0160", 0x8B: "\u2039", 0x8C: "\u0152",
    0x8E: "\u017d", 0x91: "\u2018", 0x92: "\u2019", 0x93: "\u201c",
    0x94: "\u201d", 0x95: "\u2022", 0x96: "\u2013", 0x97: "\u2014",
    0x98: "\u02dc", 0x99: "\u2122", 0x9A: "\u0161", 0x9B: "\u203a",
    0x9C: "\u0153", 0x9E: "\u017e", 0x9F: "\u0178",
}
REV = {v: k for k, v in CP1252_EXTRA.items()}
REV.update({chr(i): i for i in range(256) if i not in CP1252_EXTRA})

PATTERN = r"[\u00c2-\u00df\u00e0-\u00ef\u00f0-\u00f4][\u0080-\u00ff\u2018-\u203a]"


def _seq_len(ch: str) -> int:
    code = ord(ch)
    if 0xC2 <= code <= 0xDF:
        return 1
    if 0xE0 <= code <= 0xEF:
        return 2
    if 0xF0 <= code <= 0xF4:
        return 3
    return 0


def count_mojibake(text: str) -> int:
    import re

    return len(re.findall(PATTERN, text))


def repair(text: str) -> str:
    """Deshace UN nivel de double-encoding cp1252↔utf-8, secuencia por secuencia."""
    out: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        need = _seq_len(ch)
        if need:
            chunk = text[i:i + 1 + need]
            if len(chunk) == 1 + need and all(c in REV for c in chunk):
                try:
                    decoded = bytes(REV[c] for c in chunk).decode("utf-8")
                except UnicodeDecodeError:
                    decoded = None
                if decoded is not None:
                    out.append(decoded)
                    i += 1 + need
                    continue
        out.append(ch)
        i += 1
    return "".join(out)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("path")
    ap.add_argument("--write", action="store_true")
    ap.add_argument("--out")
    args = ap.parse_args()

    p = Path(args.path)
    raw = p.read_bytes()
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        print("ERROR: el archivo no es UTF-8 valido; no lo toco.", file=sys.stderr)
        return 2

    before = count_mojibake(text)
    print(f"{p}: {len(raw)} bytes, {before} secuencias mojibake")
    if not before:
        print("nada que reparar")
        return 0

    fixed = repair(text)
    print(f"tras reparar: {count_mojibake(fixed)} secuencias mojibake")
    idx = fixed.find("Emisi")
    if idx >= 0:
        print("muestra:", ascii(fixed[idx:idx + 60]))

    if args.out:
        Path(args.out).write_text(fixed, encoding="utf-8")
        print("escrito:", args.out)
    elif args.write:
        p.write_text(fixed, encoding="utf-8")
        print("reparado in-place")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
