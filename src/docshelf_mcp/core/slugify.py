"""Filename slug normalizer.

Maps an arbitrary heading or title like "Chapter 4: I²C Timing & Drift"
into a safe, lowercase, hyphen-joined slug usable as a filename.

Algorithm:

1. Unicode NFKD normalization (decomposes accents, fullwidths, sub/superscripts).
2. Drop the combining marks that follow a Latin letter (``Café`` → ``Cafe``),
   then NFC, which composes every other letter back with its marks: ``й``,
   ``ё``, ``ї``, ``ў`` are letters of their alphabets, not an ``и`` or ``е``
   with an accent (#128).
3. Strip trailing dots/whitespace.
4. Drop characters that aren't word chars, whitespace, or hyphens (keeps
   unicode letters thanks to `re.UNICODE` — works for Cyrillic, CJK, etc.).
5. Collapse runs of whitespace to single hyphens.
6. Lowercase, then truncate to ``max_len`` (without leaving a trailing hyphen).
"""

from __future__ import annotations

import re
import unicodedata

__all__ = ["slugify", "legacy_slugify"]


def _is_latin(char: str) -> bool:
    return unicodedata.name(char, "").startswith("LATIN ")


def _fold_latin_marks(text: str) -> str:
    """NFKD, without the combining marks on Latin letters, recomposed (NFC)."""
    kept: list[str] = []
    latin_base = False
    for char in unicodedata.normalize("NFKD", text):
        if unicodedata.category(char).startswith("M"):
            if latin_base:
                continue
        else:
            latin_base = _is_latin(char)
        kept.append(char)
    return unicodedata.normalize("NFC", "".join(kept))


def _slug(text: str, max_len: int) -> str:
    text = re.sub(r"\.+$", "", text.strip())
    text = re.sub(r"[^\w\s-]", "", text, flags=re.UNICODE)
    text = re.sub(r"\s+", "-", text).strip("-")
    text = text.lower()
    if len(text) > max_len:
        text = text[:max_len].rstrip("-")
    return text


def slugify(text: str, max_len: int = 60) -> str:
    """Normalize ``text`` into a filename-safe slug.

    Args:
        text: Arbitrary text — heading, title, anything.
        max_len: Maximum slug length in characters. Default 60.

    Returns:
        The slug, or ``""`` when the input slugifies to nothing (pure
        punctuation or whitespace). An empty return lets each call site apply
        its own meaningful fallback (e.g. ``slugify(title) or "document"``);
        callers that build a path from the result must guard against ``""``.

    Example:
        >>> slugify("Chapter 4: Power Supplies")
        'chapter-4-power-supplies'
        >>> slugify("Быстрый старт")
        'быстрый-старт'
        >>> slugify("   ")
        ''
    """
    return _slug(_fold_latin_marks(text), max_len)


def legacy_slugify(text: str, max_len: int = 60) -> str:
    """The slug docshelf made before #128, for names already on disk.

    It dropped every combining mark after NFKD, so ``й`` became ``и``, ``ё``
    ``е``, ``ї`` ``і``, ``ў`` ``у`` — and a Greek ``ά`` or a Japanese ``が`` lost
    its mark too. Shelves built then hold such names; lookups try this form
    when :func:`slugify`'s finds nothing. Never used to name anything new.
    """
    return _slug(unicodedata.normalize("NFKD", text), max_len)
