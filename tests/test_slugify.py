"""Tests for the slugify helper."""

import pytest

from docshelf_mcp.core.slugify import slugify


@pytest.mark.parametrize(
    "input_text, expected",
    [
        ("Chapter 4: Power Supplies", "chapter-4-power-supplies"),
        ("  Trailing dots.....", "trailing-dots"),
        ("Multiple   spaces  here", "multiple-spaces-here"),
        ("UPPER_case_TEXT", "upper_case_text"),
        ("punctuation!@#$%^&*()", "punctuation"),
        ("kebab-already-good", "kebab-already-good"),
    ],
)
def test_basic_slugify(input_text, expected):
    assert slugify(input_text) == expected


def test_unsluggable_input_returns_empty_string():
    # Empty / whitespace-only / punctuation-only input slugifies to nothing;
    # slugify returns "" so each call site can apply its own meaningful fallback
    # (e.g. `slugify(title) or "document"`) instead of a generic "section" stem.
    assert slugify("") == ""
    assert slugify("   ") == ""
    assert slugify("!!!") == ""


def test_max_length_is_respected():
    long = "a" * 100
    assert len(slugify(long, max_len=20)) == 20


def test_max_length_does_not_leave_trailing_hyphen():
    # A truncation that would land on a hyphen should strip it.
    text = "abcdef-ghijkl-mnopqr-stu"
    out = slugify(text, max_len=14)
    assert not out.endswith("-")


def test_unicode_input_does_not_crash():
    # Cyrillic — NFKD doesn't transliterate, but `\w` under re.UNICODE keeps
    # the letters. We just care that it doesn't crash and returns *something*.
    out = slugify("Маршрутизатор: настройка")
    assert out  # non-empty
    assert " " not in out


@pytest.mark.parametrize(
    "text, expected",
    [
        ("Быстрый старт", "быстрый-старт"),
        ("Настройка сети", "настройка-сети"),
        ("Ёлка", "ёлка"),
        ("Їжак", "їжак"),
        ("Ўзбек", "ўзбек"),
        ("Café", "cafe"),
    ],
)
def test_letters_of_other_alphabets_keep_their_marks(text, expected):
    # #128: NFKD split й into и + U+0306 and the mark was dropped as non-\w,
    # so й became и, ё е, ї і, ў у. Marks over Latin letters still go.
    assert slugify(text) == expected


def test_words_that_differ_only_in_those_letters_get_different_slugs():
    assert slugify("Все") != slugify("Всё")


def test_composed_and_decomposed_input_give_the_same_slug():
    import unicodedata

    for text in ("Быстрый старт", "Ёлка", "Crème brûlée"):
        nfd = unicodedata.normalize("NFD", text)
        assert nfd != text
        assert slugify(nfd) == slugify(text)


def test_latin_slugs_are_unchanged():
    # The new rule only keeps marks a non-Latin letter carries, so any text in
    # the Latin blocks slugifies exactly as before #128.
    from docshelf_mcp.core.slugify import legacy_slugify

    latin = [chr(c) for c in (*range(0x20, 0x250), *range(0x300, 0x370), *range(0x1E00, 0x1F00))]
    for char in latin:
        assert slugify(f"a{char}b") == legacy_slugify(f"a{char}b"), hex(ord(char))
    for text in ("Crème brûlée à la carte", "Ångström Ærø Øresund", "I²C ﬁnal Ｆｕｌｌ"):
        assert slugify(text) == legacy_slugify(text)


def test_legacy_slugify_is_the_rule_before_128():
    from docshelf_mcp.core.slugify import legacy_slugify

    assert legacy_slugify("Быстрый старт") == "быстрыи-старт"
    assert legacy_slugify("Ёлка") == "елка"
    assert legacy_slugify("Café") == "cafe"


def test_other_scripts_keep_the_letters_unicode_composes():
    # The CHANGELOG's claim for scripts besides Cyrillic, pinned.
    from docshelf_mcp.core.slugify import legacy_slugify

    for text in ("Ελληνικά", "がっこう", "한국어"):
        assert slugify(text) == text.lower()
        assert legacy_slugify(text) != text.lower()
