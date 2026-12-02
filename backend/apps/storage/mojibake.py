"""
=====================================================================
MWT.ONE · apps/storage/mojibake.py

Detección y reparación de texto UTF-8 double-encoded ("mojibake").

Síntoma típico en los documentos HTML de la consola:

    EmisiÃ³n                    →  Emisión
    NacionalizaciÃ³n             →  Nacionalización
    Muito Work Â· Worldwide     →  Muito Work · Worldwide
    MWT â€” INTERNAL              →  MWT — INTERNAL

Causa: el texto UTF-8 se decodificó como cp1252/latin-1 y se volvió a
codificar como UTF-8. La reparación es exactamente la inversa y es
determinista: no hay adivinanza semántica.

Sólo se reporta como "roto" lo que la reparación puede revertir de verdad,
así que texto sano (con tildes, ·, —, ₡ legítimos) nunca se marca.

Se usa en dos lugares:
  · `DocumentoViewSet.create`  → sanea el archivo antes de subirlo a MinIO
                                 (cubre navegador, MCP y agentes).
  · `fix_documento_mojibake`   → repara los documentos ya guardados.
=====================================================================
"""
from __future__ import annotations

from typing import Iterator

# Bytes 0x80-0x9F de cp1252 (Windows-1252); el resto coincide con latin-1.
_CP1252_EXTRA = {
    0x80: "\u20ac", 0x82: "\u201a", 0x83: "\u0192", 0x84: "\u201e",
    0x85: "\u2026", 0x86: "\u2020", 0x87: "\u2021", 0x88: "\u02c6",
    0x89: "\u2030", 0x8A: "\u0160", 0x8B: "\u2039", 0x8C: "\u0152",
    0x8E: "\u017d", 0x91: "\u2018", 0x92: "\u2019", 0x93: "\u201c",
    0x94: "\u201d", 0x95: "\u2022", 0x96: "\u2013", 0x97: "\u2014",
    0x98: "\u02dc", 0x99: "\u2122", 0x9A: "\u0161", 0x9B: "\u203a",
    0x9C: "\u0153", 0x9E: "\u017e", 0x9F: "\u0178",
}

# char -> byte (inverso de cp1252)
_TO_BYTE: dict[str, int] = {v: k for k, v in _CP1252_EXTRA.items()}
_TO_BYTE.update({chr(i): i for i in range(256) if i not in _CP1252_EXTRA})

# Tipos de archivo donde tiene sentido intentar reparar texto.
TEXT_EXTS = ("html", "htm", "txt", "csv", "json", "md", "xml", "svg")


def _seq_len(ch: str) -> int:
    """Chars de continuación que espera un lead byte mojibake.

    El char es la representación cp1252 del byte; 0xC2-0xDF abre una
    secuencia UTF-8 de 2 bytes, 0xE0-0xEF de 3, 0xF0-0xF4 de 4.
    """
    code = ord(ch)
    if 0xC2 <= code <= 0xDF:
        return 1
    if 0xE0 <= code <= 0xEF:
        return 2
    if 0xF0 <= code <= 0xF4:
        return 3
    return 0


def _scan(text: str) -> Iterator[tuple[int, int, str]]:
    """Recorre el texto y devuelve (inicio, largo, texto_reparado)."""
    i = 0
    n = len(text)
    while i < n:
        need = _seq_len(text[i])
        if need:
            chunk = text[i:i + 1 + need]
            if len(chunk) == 1 + need and all(c in _TO_BYTE for c in chunk):
                try:
                    decoded = bytes(_TO_BYTE[c] for c in chunk).decode("utf-8")
                except UnicodeDecodeError:
                    decoded = None
                if decoded is not None:
                    yield i, 1 + need, decoded
                    i += 1 + need
                    continue
        i += 1


def count(text: str) -> int:
    """Cantidad de secuencias mojibake realmente reparables."""
    return sum(1 for _ in _scan(text))


def looks_broken(text: str) -> bool:
    return any(True for _ in _scan(text))


def repair(text: str) -> str:
    """Deshace UN nivel de double-encoding cp1252↔utf-8, secuencia por secuencia.

    Las secuencias que no reconstruyen un carácter válido se dejan intactas,
    así que un texto sano (o con caracteres legítimos) no se daña.
    """
    out: list[str] = []
    last = 0
    for start, length, decoded in _scan(text):
        out.append(text[last:start])
        out.append(decoded)
        last = start + length
    out.append(text[last:])
    return "".join(out)


def repair_bytes(data: bytes) -> tuple[bytes, int]:
    """Repara un archivo de texto en bytes. Devuelve (bytes, n_secuencias).

    Si el archivo no es UTF-8 válido, o no tiene mojibake, se devuelve igual.
    """
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return data, 0
    n = count(text)
    if not n:
        return data, 0
    return repair(text).encode("utf-8"), n
