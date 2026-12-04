"""Markdown cleanup + heading splitter.

The PDF→Markdown step (e.g. ``pymupdf4llm``) routinely produces a few
artefacts that make the result hard for an LLM (or a human) to read:

* Stray ``# ...`` "headings" that are really CLI dumps or table rows.
* 5–20 consecutive blank lines from page breaks.

:func:`clean_markdown` smooths those out. :func:`split_by_h2` then breaks
a long document into one section per ``## `` heading, returning
``[(title, body), ...]`` so the caller can write each section to its own
file. :func:`write_split_files` is the on-disk variant that handles
collisions, numbered prefixes, and an idempotent directory rewrite. Given a
threshold, it also divides a section larger than it at its ``### `` headings
(then ``#### ``), so one chapter is not one file however big it is (#129):
the pieces stay in the same directory as ``NNN-MM-slug.md`` (see
:func:`plan_split`).

All three of cleanup, H2 counting, and H2 slicing are **fence-aware**: a
``## `` or ``# `` line inside a fenced code block (```` ``` ```` or
``~~~``) is code, not structure, so it is never counted as a heading, never
used as a split boundary, and never demoted by the fake-H1 heuristic. This
matters for the CLI dumps and config exports this project routinely
ingests, where ``## `` comment lines are common.
"""

from __future__ import annotations

import re
import shutil
import stat
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path

from docshelf_mcp.core.indexer import SUBINDEX_FILENAME
from docshelf_mcp.core.slugify import slugify

__all__ = [
    "clean_markdown",
    "split_by_h2",
    "plan_split",
    "write_split_files",
    "is_split_dir",
    "inspect_split_dir",
    "SplitDirConflictError",
    "should_split",
    "lint_sections",
    "SectionWarning",
    "body_char_count",
    "is_empty_conversion",
    "EMPTY_BODY_THRESHOLD",
]

# Heuristic for "this `# ...` line is not really a chapter heading":
# CLI output and routing tables that the PDF extractor mistook for H1.
# Real H1s start with a letter/word; CLI noise starts with a digit + uppercase
# flag (e.g. "# 0 X chain=...", "# 12 ADC ...", "# 0 R ether1 ...").
_FAKE_H1 = re.compile(
    r"^# (?:"
    r"\d+\s+[A-Z]+\b"  # # 12 ADC ...
    r"|\d+\s+[A-Z]\b"  # # 0 X ...
    r")",
)

_H2_RE = re.compile(r"^## (.+?)\s*$")

#: The deepest heading a section is divided at: ``###``, then ``####`` (#129).
MAX_SPLIT_LEVEL = 4

#: A heading line of each level :func:`write_split_files` cuts at.
_HEADING_AT = {
    level: re.compile(rf"^{'#' * level} (.+?)\s*$") for level in range(2, MAX_SPLIT_LEVEL + 1)
}

#: A fenced-code delimiter line: up to 3 leading spaces, then a run of >=3
#: backticks or tildes, then an optional info string. Follows CommonMark
#: closely enough for PDF-extracted Markdown.
_FENCE_RE = re.compile(r"^(?P<indent> {0,3})(?P<marker>`{3,}|~{3,})(?P<info>.*)$")

#: Files smaller than this are not auto-split. 50 KB is a good empirical
#: cutoff — small enough that a Claude project tolerates the whole file,
#: large enough that we don't fragment a normal user guide.
DEFAULT_SPLIT_THRESHOLD_BYTES = 50 * 1024


def _iter_code_flags(lines: Iterable[str]) -> Iterator[tuple[str, bool]]:
    """Yield ``(line, in_code)`` for each input line.

    ``in_code`` is True for every line inside a fenced code block, *including*
    the opening and closing fence-marker lines themselves — so a caller can
    treat "``in_code`` is False" as "this line is eligible to be a heading".

    Fence rules (CommonMark, trimmed for robustness on messy extractor
    output): a fence opens on a line of >=3 backticks or tildes indented <=3
    spaces; a backtick opener whose info string contains a backtick is not a
    valid fence. It closes on a later line using the *same* character, a run
    at least as long as the opener, and only whitespace after the run (a
    closing fence carries no info string). An unterminated fence runs to EOF.
    """
    in_fence = False
    fence_char = ""
    fence_len = 0
    for line in lines:
        m = _FENCE_RE.match(line)
        if not in_fence:
            if m:
                marker = m.group("marker")
                char = marker[0]
                # A backtick opener's info string may not contain a backtick.
                if char == "`" and "`" in m.group("info"):
                    yield line, False
                    continue
                in_fence, fence_char, fence_len = True, char, len(marker)
                yield line, True  # the opener line is itself code
            else:
                yield line, False
        else:
            if (
                m
                and m.group("marker")[0] == fence_char
                and len(m.group("marker")) >= fence_len
                and not m.group("info").strip()
            ):
                in_fence, fence_char, fence_len = False, "", 0
                yield line, True  # the closer line is itself code
            else:
                yield line, True  # still inside the fence


def _clean_lines(lines: Iterable[str]) -> list[str]:
    """Run the line-level cleanup heuristics. Returns the cleaned list."""
    out: list[str] = []
    blank_run = 0
    for line, in_code in _iter_code_flags(raw.rstrip("\n") for raw in lines):
        # Demote fake H1s to indented code (preserves content, kills the false
        # header) — but never touch lines inside a fenced block, where a
        # "# 12 ADC ..." is verbatim CLI output, not a stray heading.
        if not in_code and _FAKE_H1.match(line):
            line = "    " + line[2:]

        # Collapse 3+ blank lines into one — but preserve blank lines inside
        # fences, where they are meaningful code formatting.
        if not in_code and not line.strip():
            blank_run += 1
            if blank_run >= 2:
                continue
        else:
            blank_run = 0

        out.append(line)
    return out


def clean_markdown(text: str) -> str:
    """Smooth out common PDF-extraction artefacts in a Markdown string.

    Returns the cleaned text (always ends with a single trailing newline).
    """
    return "\n".join(_clean_lines(text.splitlines())) + "\n"


#: A Markdown heading line (``#`` … ``######``) — excluded from the body-text
#: count, so a document that is *only* a title reads as empty.
_HEADING_LINE_RE = re.compile(r"^\s{0,3}#{1,6}\s")

#: Below this many non-whitespace body characters (headings excluded), a
#: converted document is treated as effectively empty — the typical signature
#: of a scanned / image-only PDF with no text layer. Detection only.
EMPTY_BODY_THRESHOLD = 16


def body_char_count(text: str) -> int:
    """Count non-whitespace characters in ``text``, ignoring heading lines.

    Used to tell a real document from a conversion that yielded only a title
    (or nothing) — e.g. an image-only PDF. Heading lines are excluded so a bare
    ``# Title`` with no body counts as zero.
    """
    count = 0
    for line in text.splitlines():
        if _HEADING_LINE_RE.match(line):
            continue
        count += len(re.sub(r"\s+", "", line))
    return count


def is_empty_conversion(text: str, threshold: int = EMPTY_BODY_THRESHOLD) -> bool:
    """Whether ``text`` has essentially no body content (scanned/image source).

    True when the non-whitespace body character count (see
    :func:`body_char_count`) is below ``threshold``. Detection only — the caller
    still keeps the file; this just lets it warn.
    """
    return body_char_count(text) < threshold


def should_split(text: str, threshold_bytes: int = DEFAULT_SPLIT_THRESHOLD_BYTES) -> bool:
    """Heuristic: does this document warrant a chapter-by-chapter split?

    True if the UTF-8 byte length exceeds ``threshold_bytes`` AND the document
    has at least two H2 headings to split on. Returning False here means the
    caller should keep the document as a single file.
    """
    if len(text.encode("utf-8")) <= threshold_bytes:
        return False
    h2_count = sum(
        1
        for line, in_code in _iter_code_flags(text.splitlines())
        if not in_code and _H2_RE.match(line)
    )
    return h2_count >= 2


def _cut_at(text: str, level: int, head_title: str) -> list[tuple[str, str]]:
    """Cut ``text`` before every heading of ``level`` outside a code fence.

    The first piece is what comes before the first such heading, titled
    ``head_title`` — returned even when blank, so a caller knows whether
    there was one. Every other piece starts at its heading line.
    """
    pattern = _HEADING_AT[level]
    pieces: list[tuple[str, list[str]]] = [(head_title, [])]
    for line, in_code in _iter_code_flags(text.splitlines()):
        m = None if in_code else pattern.match(line)
        if m:
            pieces.append((m.group(1).strip(), [line]))
        else:
            # Fenced heading lines and both fence markers land here, so each
            # piece keeps balanced fences (no orphan closer next door).
            pieces[-1][1].append(line)
    return [(title, "\n".join(body).rstrip() + "\n") for title, body in pieces]


def split_by_h2(text: str) -> list[tuple[str, str]]:
    """Split a Markdown string on H2 boundaries.

    Returns a list of ``(title, body)`` pairs. Content before the first H2
    is returned with title ``"preamble"`` and is omitted if it is entirely
    whitespace.

    Each body starts at its ``## `` heading line — so writing the body verbatim
    to a file preserves the heading.
    """
    sections = _cut_at(text, 2, "preamble")
    if not sections[0][1].strip():
        sections.pop(0)
    return sections


def _divide(title: str, body: str, level: int, threshold_bytes: int) -> list[tuple[int, str, str]]:
    """The numbered pieces of a section over ``threshold_bytes``, cut at the
    first heading level below ``level`` that yields two pieces or more.

    The head — what precedes the first such heading, the section's own
    heading included — is piece 0 and keeps the section's title; a blank one
    is left out. Returns ``[]`` when the section is small enough or has no
    deeper heading to cut at. The last element of each piece is the level it
    was cut at, so its own pieces are looked for one level further down.
    """
    if len(body.encode("utf-8")) <= threshold_bytes:
        return []
    for deeper in range(level + 1, MAX_SPLIT_LEVEL + 1):
        head, *rest = _cut_at(body, deeper, title)
        if not rest:
            continue
        pieces = ([(0, *head)] if head[1].strip() else []) + [
            (number, *piece) for number, piece in enumerate(rest, start=1)
        ]
        if len(pieces) >= 2:
            return [(number, t, b, deeper) for number, t, b in pieces]
    return []


def _plan_section(
    prefix: str,
    title: str,
    slug: str,
    body: str,
    level: int,
    threshold_bytes: int | None,
    out: list[tuple[str, str, str]],
) -> None:
    pieces = _divide(title, body, level, threshold_bytes) if threshold_bytes is not None else []
    if not pieces:
        out.append((f"{prefix}-{slug}.md", title, body))
        return
    # One width for the whole group, so the names sort in piece order.
    width = max(2, len(str(pieces[-1][0])))
    for number, piece_title, piece_body, cut_level in pieces:
        piece_slug = slug if number == 0 else (slugify(piece_title) or "section")
        _plan_section(
            f"{prefix}-{number:0{width}d}",
            piece_title,
            piece_slug,
            piece_body,
            cut_level,
            threshold_bytes,
            out,
        )


def plan_split(
    sections: list[tuple[str, str]],
    *,
    threshold_bytes: int | None = None,
) -> list[tuple[str, str, str]]:
    """The files :func:`write_split_files` writes: ``[(filename, title, body)]``.

    Section ``N`` of :func:`split_by_h2` is ``NNN-<slug>.md``. With
    ``threshold_bytes``, a section larger than it is divided at its ``### ``
    headings — or ``#### `` when it has no ``### `` — outside code fences,
    and each piece larger than the threshold again one level down, to
    ``####`` (#129). The pieces stay in the same directory, numbered under
    the section's: ``003-00-<slug>.md`` holds the section's heading and
    whatever precedes its first ``### ``, ``003-01-…``, ``003-02-…`` the
    subsections, ``003-05-00-…`` a subsection divided further. A section no
    larger than the threshold, or with no deeper heading, stays one file.
    ``None`` (the default) divides nothing — the H2 split as it always was.

    Names sort in document order: every number in a group has the same
    width (two digits, more past 99). Sharing a leading number is what makes
    files one group, since every section's number is its own.
    """
    out: list[tuple[str, str, str]] = []
    used_slugs: set[str] = set()
    for idx, (title, body) in enumerate(sections, start=1):
        # slugify() returns "" for an unsluggable heading; fall back to
        # "section" so the filename stays "NNN-section.md" rather than "NNN-.md".
        slug = slugify(title) or "section"
        if slug in used_slugs:
            slug = f"{slug}-{idx:03d}"
        used_slugs.add(slug)
        _plan_section(f"{idx:03d}", title, slug, body, 2, threshold_bytes, out)
    return out


#: A section file as :func:`write_split_files` names it. ``\d{3,}``, not
#: ``\d{3}``: ``f"{idx:03d}"`` widens past section 999.
_SECTION_FILE_RE = re.compile(r"^\d{3,}-.+\.md$")

#: Files a split directory may hold besides its sections: the per-document
#: navigation page, and the litter Finder/Explorer leave in any opened folder.
_SPLIT_DIR_EXTRAS = frozenset({SUBINDEX_FILENAME, ".DS_Store", "Thumbs.db", "desktop.ini"})


class SplitDirConflictError(FileExistsError):
    """A split's target directory exists and is not a docshelf split directory.

    The split rewrites its directory wholesale, so a same-named directory
    holding anything else (an ``images/`` folder, a sidecar of originals, the
    user's notes) would be deleted. Raised instead, before anything is touched.
    A :class:`FileExistsError` rather than a ``DocumentExistsError``: no
    ``overwrite`` flag resolves it — the directory has to be moved aside.
    """


def inspect_split_dir(path: Path) -> tuple[list[Path], str | None]:
    """Look at ``path`` as a document's split directory: ``(sections, problem)``.

    ``sections`` are the regular ``NNN-*.md`` files in it, sorted by name —
    what the index lists, whatever else the directory holds. ``problem`` says
    why the directory is not docshelf's to rewrite, and is None for one
    :func:`write_split_files` could have written (sections, ``SUBINDEX.md``
    and OS litter, nothing else; an empty one counts) and for a path that does
    not exist. A symlink — the directory itself or any entry — and a directory
    that cannot be read have no sections at all. Never raises: every entry is
    ``lstat``-ed, which refuses on every Python, where ``Path.is_dir`` answers
    EACCES with False from 3.14 (#121).
    """
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return [], None
    except OSError:
        return [], "cannot be read"
    if stat.S_ISLNK(mode):
        return [], "is a symlink"
    if not stat.S_ISDIR(mode):
        return [], "is not a directory"
    sections: list[Path] = []
    foreign: list[str] = []
    try:
        for child in sorted(path.iterdir(), key=lambda p: p.name):
            child_mode = child.lstat().st_mode
            if stat.S_ISLNK(child_mode):
                return [], f"holds a symlink ({child.name})"
            if stat.S_ISREG(child_mode) and _SECTION_FILE_RE.match(child.name):
                sections.append(child)
            elif not (stat.S_ISREG(child_mode) and child.name in _SPLIT_DIR_EXTRAS):
                foreign.append(child.name)
    except OSError:
        return [], "cannot be read"
    if not foreign:
        return sections, None
    more = f" and {len(foreign) - 3} more" if len(foreign) > 3 else ""
    return sections, f"holds {', '.join(foreign[:3])}{more}, which docshelf did not write"


def is_split_dir(path: Path) -> bool:
    """Whether ``path`` is a directory :func:`write_split_files` could have written.

    True only for a real (non-symlink) directory with no subdirectories or
    symlinks whose files are all ``NNN-*.md`` sections, plus optionally
    ``SUBINDEX.md`` and OS litter (``.DS_Store`` and the like). An empty
    directory counts. This is the line docshelf may delete up to: anything
    else is someone else's — including a directory that cannot be read, which
    gives False, never an :class:`OSError` (``doctor()`` calls this).
    """
    try:
        if not stat.S_ISDIR(path.lstat().st_mode):
            return False
    except OSError:
        return False
    return inspect_split_dir(path)[1] is None


def write_split_files(
    sections: list[tuple[str, str]],
    target_dir: Path,
    *,
    clean_existing: bool = True,
    threshold_bytes: int | None = None,
) -> list[Path]:
    """Write each ``(title, body)`` section to ``target_dir/NNN-slug.md``.

    Args:
        sections: Output of :func:`split_by_h2`.
        target_dir: Output directory. Created if missing.
        clean_existing: If True (default), nukes ``target_dir`` first so the
            split is fully idempotent on re-run — but only when it is a split
            directory (:func:`is_split_dir`).
        threshold_bytes: Divide a section larger than this at its deeper
            headings, into ``NNN-MM-slug.md`` files (:func:`plan_split`).
            ``None`` (default) writes one file per section.

    Returns:
        List of written :class:`Path` objects, in section order.

    Raises:
        SplitDirConflictError: ``clean_existing`` and ``target_dir`` exists but
            is not a split directory. Nothing is deleted or written.
    """
    if clean_existing and target_dir.exists():
        if not is_split_dir(target_dir):
            raise SplitDirConflictError(
                f"{target_dir} exists and is not a docshelf split directory (it "
                "holds something other than NNN-*.md sections and SUBINDEX.md, "
                "or cannot be read); writing the split would delete it. Move it "
                "aside or pick another name."
            )
        shutil.rmtree(target_dir)
    target_dir.mkdir(parents=True, exist_ok=True)

    written: list[Path] = []
    for filename, title, body in plan_split(sections, threshold_bytes=threshold_bytes):
        path = target_dir / filename

        # If the body doesn't already start with a heading and the slice has a
        # real title (not "preamble"), prepend one so the standalone file is
        # self-explanatory.
        if title != "preamble" and not body.lstrip().startswith("#"):
            body = f"# {title}\n\n{body}"

        path.write_text(body, encoding="utf-8")
        written.append(path)
    return written


def _expected_split_names(
    sections: list[tuple[str, str]],
    *,
    threshold_bytes: int | None = None,
) -> list[str]:
    """The filenames :func:`write_split_files` would produce, sorted.

    Both come from :func:`plan_split`, so a caller (e.g. the shelf doctor)
    can tell whether an on-disk split matches a fresh one. Pass the
    ``threshold_bytes`` the split is written with. Sorted, like
    ``dir.glob('*.md')`` would list them.
    """
    return sorted(
        name for name, _title, _body in plan_split(sections, threshold_bytes=threshold_bytes)
    )


# --------------------------------------------------------------- section lint

#: A run of dotted leaders (``......``) as a table-of-contents artefact leaks in.
_TOC_LEADER_RE = re.compile(r"\.{4,}|(?:\.\s){3,}")
#: A leading section number like ``2.5`` / ``5.6.1`` followed by the heading text.
_LEADING_NUMBER_RE = re.compile(r"^\d+(?:\.\d+)*\s+(.*)$")
#: A bare measurement/token that reads like body text, not a chapter title.
_SENTENCE_TAIL_RE = re.compile(r"\.\s+\w")


@dataclass
class SectionWarning:
    """A heuristic warning that a split section's heading looks like junk.

    ``index`` is the 1-based section number — it matches the ``NNN`` prefix
    that :func:`write_split_files` assigns, so a warning maps straight onto a
    section file.
    """

    index: int
    heading: str
    rule: str
    detail: str


def _looks_like_toc_leak(title: str) -> bool:
    return bool(_TOC_LEADER_RE.search(title))


def _looks_like_unit_fragment(title: str) -> bool:
    # A real heading may start with a section number ("2.5 Bridging"); the junk
    # case is a number followed by prose that runs into a sentence
    # ("2.5 Gb/s. Full duplex is supported.").
    m = _LEADING_NUMBER_RE.match(title)
    if not m:
        return False
    rest = m.group(1).strip()
    return bool(_SENTENCE_TAIL_RE.search(rest) or rest.endswith("."))


def _looks_like_table_residue(title: str) -> bool:
    if "|" in title or "\t" in title:
        return True
    tokens = title.split()
    if len(tokens) < 3:
        return False
    numeric = sum(1 for t in tokens if re.fullmatch(r"[\d.,%/+-]+", t))
    return numeric / len(tokens) > 0.5


def _normalize_title(title: str) -> str:
    return re.sub(r"\W+", " ", title.lower()).strip()


def lint_sections(sections: list[tuple[str, str]]) -> list[SectionWarning]:
    """Flag split sections whose heading looks like a PDF-extraction artefact.

    Detection only — nothing is rewritten or dropped. Rules:

    * ``toc-leak`` — dotted table-of-contents leader (``5.6 LTR ....... 42``).
    * ``unit-fragment`` — a body sentence mistaken for a heading
      (``2.5 Gb/s. Full duplex ...``).
    * ``table-residue`` — a table row (pipes, tabs, or mostly numbers).
    * ``near-duplicate`` — a heading whose normalized form repeats an earlier
      section in the same document.

    Args:
        sections: Output of :func:`split_by_h2` — the same list handed to
            :func:`write_split_files`, so warning ``index`` values line up with
            the written ``NNN-*.md`` files.

    Returns:
        Warnings in section order.
    """
    warnings: list[SectionWarning] = []
    seen: dict[str, int] = {}
    for idx, (title, _body) in enumerate(sections, start=1):
        if title == "preamble":
            continue
        if _looks_like_toc_leak(title):
            warnings.append(
                SectionWarning(
                    idx, title, "toc-leak", "heading contains a dotted table-of-contents leader"
                )
            )
        elif _looks_like_unit_fragment(title):
            warnings.append(
                SectionWarning(
                    idx,
                    title,
                    "unit-fragment",
                    "heading reads like a body sentence, not a chapter title",
                )
            )
        elif _looks_like_table_residue(title):
            warnings.append(
                SectionWarning(
                    idx,
                    title,
                    "table-residue",
                    "heading looks like a table row (pipes/tabs or mostly numbers)",
                )
            )

        norm = _normalize_title(title)
        if norm:
            if norm in seen:
                warnings.append(
                    SectionWarning(
                        idx, title, "near-duplicate", f"heading duplicates section {seen[norm]:03d}"
                    )
                )
            else:
                seen[norm] = idx
    return warnings
