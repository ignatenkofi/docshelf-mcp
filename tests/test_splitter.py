"""Tests for clean_markdown / split_by_h2 / write_split_files."""

import os
from pathlib import Path

import pytest

from docshelf_mcp.core.splitter import (
    SplitDirConflictError,
    clean_markdown,
    inspect_split_dir,
    is_split_dir,
    lint_sections,
    plan_split,
    should_split,
    split_by_h2,
    write_split_files,
)

SAMPLE = """# Title

Some preamble.

## Intro

Hello world.

## Chapter Two

Body of chapter two.

## Chapter Three

End.
"""


def test_split_returns_three_sections():
    sections = split_by_h2(SAMPLE)
    assert len(sections) == 4  # preamble + 3 H2
    titles = [s[0] for s in sections]
    assert titles == ["preamble", "Intro", "Chapter Two", "Chapter Three"]


def test_split_section_body_starts_with_heading():
    sections = split_by_h2(SAMPLE)
    # Non-preamble sections should start with their `## ` line.
    for _title, body in sections[1:]:
        first_line = body.splitlines()[0]
        assert first_line.startswith("## ")


def test_clean_markdown_collapses_blank_runs():
    noisy = "Para 1\n\n\n\n\nPara 2\n"
    cleaned = clean_markdown(noisy)
    # Should have at most one blank line between paragraphs.
    assert "\n\n\n" not in cleaned


def test_clean_markdown_demotes_fake_h1():
    text = "# 0 X chain=forward action=accept\n# Real Heading\n"
    cleaned = clean_markdown(text)
    # "# 0 X" should be demoted (no longer starts with "# ")
    lines = cleaned.splitlines()
    assert any("0 X chain=forward" in ln and not ln.startswith("# ") for ln in lines)
    # "# Real Heading" survives untouched.
    assert "# Real Heading" in lines


def test_should_split_threshold():
    # Small text — never split.
    assert should_split("## a\n## b\n", threshold_bytes=100) is False
    # Big text with H2s — split.
    big = "## a\n" + ("body\n" * 1000) + "## b\nmore\n"
    assert should_split(big, threshold_bytes=50) is True
    # Big text with too few H2s — don't split.
    big_no_h2 = "body\n" * 5000
    assert should_split(big_no_h2, threshold_bytes=50) is False


def test_write_split_files_creates_numbered_files(tmp_path: Path):
    sections = split_by_h2(SAMPLE)
    out = tmp_path / "out"
    paths = write_split_files(sections, out)

    assert out.is_dir()
    assert len(paths) == len(sections)
    # Files are numbered NNN-...
    names = sorted(p.name for p in out.iterdir())
    assert names[0].startswith("001-")
    assert all(p.suffix == ".md" for p in paths)


def test_write_split_files_idempotent(tmp_path: Path):
    sections = split_by_h2(SAMPLE)
    out = tmp_path / "out"
    write_split_files(sections, out)
    paths_first = sorted(p.name for p in out.iterdir())

    # Re-run with fewer sections — directory should be wiped, not appended to.
    write_split_files(sections[:2], out)
    paths_second = sorted(p.name for p in out.iterdir())

    assert paths_second != paths_first
    assert len(paths_second) == 2


# ------------------------------------------------- foreign directories (is_split_dir)


def test_is_split_dir_accepts_what_docshelf_writes(tmp_path: Path):
    out = tmp_path / "doc"
    write_split_files(split_by_h2(SAMPLE), out)
    assert is_split_dir(out)
    # The per-document navigation page and Finder/Explorer litter are still ours.
    (out / "SUBINDEX.md").write_text("# nav\n", encoding="utf-8")
    for litter in (".DS_Store", "Thumbs.db", "desktop.ini"):
        (out / litter).write_bytes(b"\0")
    assert is_split_dir(out)
    # A section number past 999 is still a section (f"{idx:03d}" widens).
    (out / "1000-late.md").write_text("x\n", encoding="utf-8")
    assert is_split_dir(out)
    empty = tmp_path / "empty"
    empty.mkdir()
    assert is_split_dir(empty)


@pytest.mark.parametrize(
    "foreign",
    # "009-nested.md/" is a directory named like a section: only the
    # no-subdirectories rule can tell it apart. A backup copy of a section and
    # a number narrower than write_split_files ever writes are not sections.
    [
        "diagram.png",
        "notes.md",
        "001-x.txt",
        "001-x.md.bak",
        "001-x.md~",
        "1-x.md",
        "sub/",
        "009-nested.md/",
    ],
)
def test_is_split_dir_rejects_anything_else(tmp_path: Path, foreign: str):
    target = tmp_path / "doc"
    write_split_files(split_by_h2(SAMPLE), target)
    if foreign.endswith("/"):
        nested = target / foreign.rstrip("/")
        nested.mkdir()
        (nested / "keep.txt").write_text("not a section\n", encoding="utf-8")
    else:
        (target / foreign).write_text("not a section\n", encoding="utf-8")
    assert not is_split_dir(target)


def test_is_split_dir_false_for_missing_path_and_file(tmp_path: Path):
    assert not is_split_dir(tmp_path / "absent")
    a_file = tmp_path / "doc"
    a_file.write_text("x\n", encoding="utf-8")
    assert not is_split_dir(a_file)


def test_is_split_dir_false_for_a_symlinked_directory(tmp_path: Path):
    # docshelf never writes a symlink, and rmtree refuses one outright — a
    # caller would crash half-way instead of leaving it alone.
    real = tmp_path / "real"
    write_split_files(split_by_h2(SAMPLE), real)
    link = tmp_path / "doc"
    try:
        link.symlink_to(real, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks are not available on this filesystem/account")
    assert is_split_dir(real)
    assert not is_split_dir(link)


@pytest.mark.parametrize("denied", ["listing", "stat"])
def test_is_split_dir_false_for_an_unreadable_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, denied: str
):
    # A directory the process may not read proves nothing is docshelf's: it is
    # someone else's, not an OSError out of doctor(fix=False). Both ways the OS
    # refuses: no read bit (the listing fails) and no search bit (the listing
    # works, but stat of an entry fails — lstat raises EACCES on every Python,
    # Path.is_dir only up to 3.13). chmod does neither as root or on Windows,
    # so the refusal is simulated here; the next test asks the OS itself.
    target = tmp_path / "doc"
    write_split_files(split_by_h2(SAMPLE), target)
    assert is_split_dir(target)
    denial = PermissionError(13, "Permission denied")
    if denied == "listing":
        real_iterdir = Path.iterdir

        def iterdir(self: Path):
            if self == target:
                raise denial
            return real_iterdir(self)

        monkeypatch.setattr(Path, "iterdir", iterdir)
    else:
        real_lstat = Path.lstat

        def lstat(self: Path):
            if self.parent == target:
                raise denial
            return real_lstat(self)

        monkeypatch.setattr(Path, "lstat", lstat)

    assert is_split_dir(target) is False


@pytest.mark.skipif(
    os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0),
    reason="chmod refuses nothing to root, and Windows has no search bit",
)
@pytest.mark.parametrize(
    ("denied", "mode"), [("listing", 0o300), ("stat", 0o600)], ids=["listing", "stat"]
)
def test_is_split_dir_false_when_the_os_really_refuses(tmp_path: Path, denied: str, mode: int):
    # The simulation above pins the mechanism; this asks the OS, on whichever
    # Python runs it. Without a search bit Path.is_dir raises EACCES up to 3.13
    # but answers False from 3.14 — where a faked raise stayed green while a
    # real denied split read as docshelf's own (#121).
    target = tmp_path / "doc"
    write_split_files(split_by_h2(SAMPLE), target)
    section = next(target.iterdir())
    target.chmod(mode)
    try:
        try:
            if denied == "listing":
                os.listdir(target)
            else:
                os.lstat(section)
        except PermissionError:
            pass
        else:
            pytest.skip(f"chmod {mode:o} did not refuse the {denied} on this filesystem")
        assert is_split_dir(target) is False
    finally:
        target.chmod(0o755)


def test_inspect_split_dir_reads_sections_past_files_docshelf_did_not_write(tmp_path: Path):
    # The index reads the NNN-*.md sections whatever else the directory holds:
    # a figure dropped into a split hid every section of it (#118 review).
    # The directory is still not docshelf's to rewrite, and the problem names
    # what is in the way.
    target = tmp_path / "doc"
    sections = write_split_files(split_by_h2(SAMPLE), target)
    (target / "figure.png").write_bytes(b"\x89PNG")

    found, problem = inspect_split_dir(target)

    assert found == sorted(sections)
    assert problem == "holds figure.png, which docshelf did not write"
    assert not is_split_dir(target)
    for name in ("a.txt", "b.txt", "c.txt"):
        (target / name).write_text("x\n", encoding="utf-8")
    assert inspect_split_dir(target)[1] == (
        "holds a.txt, b.txt, c.txt and 1 more, which docshelf did not write"
    )


def test_inspect_split_dir_without_a_problem(tmp_path: Path):
    # What docshelf wrote, and a path that does not exist: nothing in the way.
    target = tmp_path / "doc"
    sections = write_split_files(split_by_h2(SAMPLE), target)
    (target / "SUBINDEX.md").write_text("# nav\n", encoding="utf-8")
    (target / ".DS_Store").write_bytes(b"\0")

    assert inspect_split_dir(target) == (sorted(sections), None)
    assert inspect_split_dir(tmp_path / "absent") == ([], None)
    a_file = tmp_path / "file"
    a_file.write_text("x\n", encoding="utf-8")
    assert inspect_split_dir(a_file) == ([], "is not a directory")


@pytest.mark.parametrize("linked", ["the-directory", "a-section", "a-foreign-file"])
def test_inspect_split_dir_reads_nothing_through_a_symlink(tmp_path: Path, linked: str):
    # docshelf never writes a symlink, and rmtree refuses one: a symlinked
    # split, or a split holding one, is not a split — no sections, and the
    # problem says "symlink" (#118 review).
    real = tmp_path / "real"
    write_split_files(split_by_h2(SAMPLE), real)
    outside = tmp_path / "outside.md"
    outside.write_text("## Elsewhere\n", encoding="utf-8")
    try:
        if linked == "the-directory":
            target = tmp_path / "doc"
            target.symlink_to(real, target_is_directory=True)
        else:
            target = real
            name = "999-linked.md" if linked == "a-section" else "notes.md"
            (target / name).symlink_to(outside)
    except OSError:
        pytest.skip("symlinks are not available on this filesystem/account")

    found, problem = inspect_split_dir(target)

    assert found == []
    assert problem is not None and "symlink" in problem
    assert not is_split_dir(target)


@pytest.mark.skipif(
    os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0),
    reason="chmod refuses nothing to root, and Windows has no search bit",
)
def test_a_symlink_to_a_denied_target_is_not_a_split_on_any_python(tmp_path: Path):
    # A section entry linking into a directory without a search bit: is_dir()
    # through the link raises EACCES up to 3.13 and answers False from 3.14,
    # so the verdict differed by Python. lstat of the entry does not follow
    # the link: the same "not a split" on every version.
    locked = tmp_path / "locked"
    locked.mkdir()
    (locked / "real.md").write_text("## x\n", encoding="utf-8")
    target = tmp_path / "doc"
    write_split_files(split_by_h2(SAMPLE), target)
    try:
        (target / "009-link.md").symlink_to(locked / "real.md")
    except OSError:
        pytest.skip("symlinks are not available on this filesystem/account")
    locked.chmod(0o600)
    try:
        assert inspect_split_dir(target) == ([], "holds a symlink (009-link.md)")
        assert is_split_dir(target) is False
    finally:
        locked.chmod(0o755)


def test_write_split_files_refuses_a_foreign_directory(tmp_path: Path):
    # The idempotent rewrite deletes the target first. A directory holding
    # anything but sections is not a previous split — it must survive intact.
    target = tmp_path / "projects"
    target.mkdir()
    (target / "my-unrelated-notes.txt").write_text("precious\n", encoding="utf-8")

    with pytest.raises(SplitDirConflictError, match="not a docshelf split directory"):
        write_split_files(split_by_h2(SAMPLE), target)
    assert sorted(p.name for p in target.iterdir()) == ["my-unrelated-notes.txt"]
    assert issubclass(SplitDirConflictError, FileExistsError)


# --------------------------------------------------------------- fence-awareness


def _titles(text):
    return [t for t, _ in split_by_h2(text)]


def test_hash_lines_inside_backtick_fence_are_not_headings():
    md = "```bash\n# install deps\n## reconfigure the daemon\nfoo --init\n```\n"
    # Zero H2s -> not enough to split even when big.
    assert should_split("body\n" * 5000 + md, threshold_bytes=50) is False
    assert _titles(md) == ["preamble"]


def test_hash_lines_inside_tilde_fence_are_not_headings():
    md = "~~~\n## [global]\nkey = value\n~~~\n"
    assert _titles(md) == ["preamble"]


def test_info_string_opener_and_bare_closer():
    md = "```ini\n## section markers start with double-hash\nport = 8080\n```\n"
    assert _titles(md) == ["preamble"]


def test_real_h2_before_and_after_fence_still_split():
    md = (
        "## Configuration\n\nEdit the file:\n\n"
        "```bash\nvim /etc/foo.conf\n```\n\n"
        "## Verification\n\nRun the check.\n"
    )
    # Doc starts with an H2, so there is no preamble section.
    titles = _titles(md)
    assert titles == ["Configuration", "Verification"]
    # Each section body keeps balanced fences.
    for _title, body in split_by_h2(md):
        assert body.count("```") % 2 == 0


def test_unterminated_fence_runs_to_eof():
    md = (
        "## Router Config\n\n```rsc\n/ip firewall filter\n"
        "## the export dump runs to end of file\nadd chain=input\n"
    )
    # Only the real H2 before the fence counts; the interior one is code.
    # Doc starts with the H2, so no preamble section.
    assert _titles(md) == ["Router Config"]


def test_fake_h1_inside_fence_is_not_demoted():
    md = "```text\n# 12 ADC chain=input action=accept\n# 0 X ether1 mtu=1500\n```\n"
    cleaned = clean_markdown(md)
    # Verbatim: no 4-space indent added, no leading "# " stripped.
    assert "# 12 ADC chain=input action=accept" in cleaned
    assert "# 0 X ether1 mtu=1500" in cleaned
    assert "    12 ADC" not in cleaned


def test_cross_char_fence_markers_do_not_close():
    md = (
        "~~~\nfirst tilde block\n```\n## backtick line does not close tilde\n~~~\n\n"
        "## Real Heading\n\n"
        "```\nsecond block\n~~~\n## tilde line does not close backtick\n```\n"
    )
    assert _titles(md) == ["preamble", "Real Heading"]


def test_indented_fence_is_recognized():
    md = "1. Edit:\n\n   ```ini\n## not a heading\n   port = 22\n   ```\n"
    assert _titles(md) == ["preamble"]


def test_closing_fence_with_trailing_whitespace():
    md = "```bash\necho hi\n```   \n## Real Heading After Fence\n"
    assert _titles(md) == ["preamble", "Real Heading After Fence"]


def test_consecutive_fences_with_hash_between():
    md = "```bash\necho one\n```\n## Real Heading Between Fences\n```bash\necho two\n```\n"
    assert _titles(md) == ["preamble", "Real Heading Between Fences"]


def test_longer_outer_fence_not_closed_by_shorter_interior():
    md = (
        "````markdown\n```bash\n## example code inside outer fence\n```\n"
        "## still inside the 4-backtick fence\n````\n"
    )
    assert _titles(md) == ["preamble"]


def test_two_backticks_are_not_a_fence():
    md = "``inline snippet not a fence``\n\n## Real Heading\n"
    assert _titles(md) == ["preamble", "Real Heading"]


def test_fake_h1_outside_fence_still_demoted():
    # Regression guard: the fix must not disable demotion for real stray H1s.
    cleaned = clean_markdown("# 0 X chain=forward action=accept\n# Real Heading\n")
    assert "    0 X chain=forward" in cleaned
    assert "# Real Heading" in cleaned


# ------------------------------------------------------------- section lint


def _lint(*titles):
    sections = [(t, f"## {t}\n\nbody\n") for t in titles]
    return lint_sections(sections)


def test_lint_flags_toc_leak():
    w = _lint("5.6 LTR ........ 42")
    assert [x.rule for x in w] == ["toc-leak"]
    assert w[0].index == 1 and w[0].heading == "5.6 LTR ........ 42"


def test_lint_flags_unit_fragment():
    w = _lint("2.5 Gb/s. Full duplex operation is supported.")
    assert w[0].rule == "unit-fragment"


def test_lint_flags_table_residue():
    assert _lint("Voltage | Current | Power")[0].rule == "table-residue"
    assert _lint("3.3 5.0 12.0 24.0")[0].rule == "table-residue"


def test_lint_flags_near_duplicate():
    w = _lint("Firewall", "Bridging", "firewall")
    dups = [x for x in w if x.rule == "near-duplicate"]
    assert len(dups) == 1
    assert dups[0].index == 3 and "001" in dups[0].detail


def test_lint_clean_headings_produce_no_warnings():
    # Legit chapter titles, including a section-numbered one, stay silent.
    assert _lint("Introduction", "2.5 Bridging", "Firewall Rules", "Appendix A") == []


def test_lint_skips_preamble_and_aligns_index():
    sections = [
        ("preamble", "intro\n"),
        ("Real Chapter", "## Real Chapter\n\nx\n"),
        ("9.9 Gb/s. sentence here.", "## 9.9 ...\n"),
    ]
    w = lint_sections(sections)
    assert len(w) == 1
    # Index 3 -> matches the NNN=003 the writer would assign.
    assert w[0].index == 3 and w[0].rule == "unit-fragment"


# ------------------------------------------------- dividing big sections (#129)

PARA = "Lorem ipsum dolor sit amet. " * 120  # ~3.4 KB


def _chapter(title: str, parts: int, *, level: int = 3, intro: str = "Intro.") -> str:
    hashes = "#" * level
    return f"## {title}\n\n{intro}\n\n" + "".join(
        f"{hashes} Part {i}\n\n{PARA}\n\n" for i in range(1, parts + 1)
    )


def _names(text: str, threshold: int | None = 10_000) -> list[str]:
    return [name for name, _t, _b in plan_split(split_by_h2(text), threshold_bytes=threshold)]


def test_a_section_over_the_threshold_is_divided_at_its_h3_headings():
    text = "# Manual\n\n## Small\n\nIntro.\n\n" + _chapter("Big", 20)
    names = _names(text)
    assert names[:3] == ["001-preamble.md", "002-small.md", "003-00-big.md"]
    assert names[3:] == [f"003-{i:02d}-part-{i}.md" for i in range(1, 21)]
    assert names == sorted(names)


def test_pieces_hold_the_whole_section_each_under_the_threshold():
    text = "# Manual\n\n" + _chapter("Big", 20)
    plan = plan_split(split_by_h2(text), threshold_bytes=10_000)
    pieces = [(n, b) for n, _t, b in plan if n.startswith("002-")]
    assert all(len(b.encode()) < 10_000 for _n, b in pieces)
    assert pieces[0][1].startswith("## Big\n\nIntro.")
    assert [b.splitlines()[0] for _n, b in pieces[1:]] == [f"### Part {i}" for i in range(1, 21)]
    joined = "".join(b for _n, b in pieces)
    assert joined.count(PARA.strip()) == 20


@pytest.mark.parametrize(
    "chapter",
    [
        _chapter("Small", 2),  # ~7 KB: under the threshold
        "## Flat\n\n" + PARA * 5,  # over it, nothing to cut at
    ],
)
def test_a_small_section_or_one_without_subheadings_stays_one_file(chapter: str):
    text = "# M\n\n" + chapter + "\n\n## Other\n\nText.\n"
    assert len(_names(text)) == 3
    assert _names(text) == _names(text, threshold=None)


def test_h3_inside_a_code_fence_is_not_a_boundary():
    fenced = "```\n" + "".join(f"### not a heading {i}\n{PARA}\n" for i in range(5)) + "```\n"
    text = "# M\n\n## Code\n\n" + fenced + "\n### Real\n\n" + PARA + "\n\n## End\n\nx\n"
    plan = plan_split(split_by_h2(text), threshold_bytes=10_000)
    assert [n for n, _t, _b in plan] == [
        "001-preamble.md",
        "002-00-code.md",
        "002-01-real.md",
        "003-end.md",
    ]
    head = plan[1][2]
    assert head.count("### not a heading") == 5 and head.rstrip().endswith("```")


def test_h4_divides_a_piece_still_over_the_threshold_and_a_section_without_h3():
    big_part = "### Huge\n\nLead.\n\n" + "".join(f"#### Sub {i}\n\n{PARA}\n\n" for i in range(4))
    text = "# M\n\n## A\n\nIntro.\n\n### Tiny\n\nx\n\n" + big_part
    text += "\n\n" + _chapter("B", 4, level=4)
    names = _names(text)
    assert names == [
        "001-preamble.md",
        "002-00-a.md",
        "002-01-tiny.md",
        "002-02-00-huge.md",
        "002-02-01-sub-0.md",
        "002-02-02-sub-1.md",
        "002-02-03-sub-2.md",
        "002-02-04-sub-3.md",
        "003-00-b.md",
        "003-01-part-1.md",
        "003-02-part-2.md",
        "003-03-part-3.md",
        "003-04-part-4.md",
    ]


def test_a_group_of_more_than_99_pieces_keeps_document_order():
    short = "Short part text. " * 10
    chapter = "## Long\n\n" + "".join(f"### P{i}\n\n{short}\n\n" for i in range(1, 121))
    names = _names("# M\n\n" + chapter)
    assert names[1] == "002-000-long.md" and names[-1] == "002-120-p120.md"
    assert names == sorted(names)


def test_write_split_files_and_expected_names_agree_on_divided_sections(tmp_path: Path):
    from docshelf_mcp.core.splitter import _expected_split_names

    sections = split_by_h2("# Manual\n\n## Small\n\nIntro.\n\n" + _chapter("Big", 6))
    written = write_split_files(sections, tmp_path / "out", threshold_bytes=10_000)
    assert [p.name for p in written] == sorted(p.name for p in (tmp_path / "out").iterdir())
    assert _expected_split_names(sections, threshold_bytes=10_000) == [p.name for p in written]
    assert is_split_dir(tmp_path / "out")
    # Without a threshold nothing is divided: the split as before #129.
    assert _expected_split_names(sections) == ["001-preamble.md", "002-small.md", "003-big.md"]
