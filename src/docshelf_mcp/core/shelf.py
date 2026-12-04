"""The :class:`Shelf` — high-level façade for one document collection.

A shelf is a directory shaped like::

    my-shelf/
    ├── .docshelf.json        # metadata: name, remote, branch, category order
    ├── INDEX.md              # auto-generated navigation page
    ├── docs/
    │   ├── motherboards/
    │   │   ├── .meta.json    # optional title/description overrides
    │   │   ├── asus-x870.md
    │   │   └── asus-x870/    # split sections if asus-x870.md is large
    │   │       ├── 001-preamble.md
    │   │       └── 002-bios.md
    │   └── psu/
    │       └── seasonic-gx-1000.md
    └── .gitignore

This module never writes to git — the user (or the caller) stays in charge of
staging, committing, and pushing, and the shelf only manages the disk state.
The one exception is a read: ``doctor`` asks ``core.gitstate`` what git tracks,
because "this directory exists only in your working copy" (#97) has no
filesystem answer and the wrong diagnosis there costs the caller a commit full
of dead links.
"""

from __future__ import annotations

import json
import re
from collections import OrderedDict
from collections.abc import Iterable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Literal

import yaml

from docshelf_mcp.core.converter import (
    SUPPORTED_INPUT_GLOBS,
    SUPPORTED_INPUT_SUFFIXES,
    Quality,
    source_to_markdown,
)
from docshelf_mcp.core.fsutil import atomic_write_text
from docshelf_mcp.core.gitstate import uncommitted_split_dirs
from docshelf_mcp.core.indexer import (
    DEFAULT_HINTS,
    DEFAULT_PREAMBLE,
    DEFAULT_PREAMBLES,
    DEFAULT_SUBINDEX_THRESHOLD,
    SUBINDEX_FILENAME,
    URL_PROVIDERS,
    DocumentEntry,
    IndexHints,
    _title_from_filename,
    build_index,
    default_preamble,
    scan_shelf,
    write_subindexes,
)
from docshelf_mcp.core.slugify import legacy_slugify, slugify
from docshelf_mcp.core.splitter import (
    DEFAULT_SPLIT_THRESHOLD_BYTES,
    SectionWarning,
    SplitDirConflictError,
    _expected_split_names,
    clean_markdown,
    inspect_split_dir,
    is_empty_conversion,
    is_split_dir,
    lint_sections,
    should_split,
    split_by_h2,
    write_split_files,
)

__all__ = [
    "Shelf",
    "ShelfConfig",
    "AddResult",
    "RemoveResult",
    "RenameResult",
    "ReadResult",
    "DoctorFinding",
    "DocumentExistsError",
    "SplitDirConflictError",
]

#: Process-wide search corpus cache: absolute path → (mtime, size, text).
#: Shared across :class:`Shelf` instances so a repeat ``search`` skips re-reading
#: unchanged files even when each MCP tool call builds a fresh ``Shelf`` via
#: ``tools._resolve_shelf`` (#50) — an instance attribute never survived across
#: calls. Bounded LRU so a long-running server doesn't grow without limit; each
#: entry is re-validated against the file's ``(mtime, size)`` before use, so a
#: stale entry is never served.
_CORPUS_CACHE_MAX = 512
_corpus_cache: OrderedDict[Path, tuple[float, int, str]] = OrderedDict()


class DocumentExistsError(Exception):
    """A different document already occupies the target slug.

    Raised by :meth:`Shelf.add_document` when the filename derived from the
    title (and category) collides with an existing document whose stored title
    differs — i.e. two distinct documents would map to the same
    ``docs/<category>/<slug>.md``. Without this guard the second add would
    silently overwrite the first. Re-adding the *same* title (an in-place
    update) is not a collision; pass ``overwrite=True`` to replace a colliding
    document on purpose.
    """


SHELF_METADATA_FILENAME = ".docshelf.json"

#: The shelf-spec v0 manifest (openshelf). docshelf-mcp is the reference
#: implementation of the spec (ADR-0005): it can scaffold this file and, when
#: one is present, reconciles it against ``.docshelf.json`` in
#: :meth:`Shelf.doctor`. A shelf without a manifest stays valid here — the
#: manifest requirement is openshelf's, not docshelf's (#63). See openshelf
#: ``spec/SPEC.md`` §3.
SHELF_MANIFEST_FILENAME = "shelf.yml"

#: shelf-spec version this implementation targets (manifest ``spec_version``).
SPEC_VERSION = "0.1"

#: Extra weight per query-token occurrence found on a heading line, so a
#: document whose title/chapter names the query ranks above body-only matches.
_HEADING_BOOST = 5


def _is_utf8_continuation(byte: int) -> bool:
    """True for a UTF-8 continuation byte (``0b10xxxxxx``) — a byte that is the
    middle of a multibyte character, never the start of one."""
    return (byte & 0xC0) == 0x80


def _utf8_safe_bounds(data: bytes, offset: int, max_bytes: int) -> tuple[int, int]:
    """Return ``(start, end)`` byte bounds for a slice snapped to UTF-8 chars.

    Given a raw ``offset`` and a ``max_bytes`` budget (0 = to EOF), the returned
    range never splits a multibyte character: the start is advanced past any
    leading continuation bytes, and — when the slice is cut short of EOF — the
    end is pulled back to a character boundary. If the budget is smaller than
    the first whole character, the end is instead extended to cover it, so a
    pager always makes forward progress. Decoding ``data[start:end]`` yields no
    boundary-induced replacement characters.
    """
    size = len(data)
    start = min(offset, size)
    # Snap the start forward off any continuation bytes (a mid-character offset).
    if start > 0:
        while start < size and _is_utf8_continuation(data[start]):
            start += 1

    end = size if not max_bytes else min(start + max_bytes, size)

    if end < size:
        # We cut mid-stream: pull the end back to the start of the character
        # that straddles the cut, so it lands whole in the next page.
        while end > start and _is_utf8_continuation(data[end]):
            end -= 1
        if end == start:
            # max_bytes was smaller than the first character — return that whole
            # character anyway (over budget by a few bytes) so paging advances.
            end = start + 1
            while end < size and _is_utf8_continuation(data[end]):
                end += 1

    return start, end


def _make_snippet(text: str, pos: int, width: int = 200) -> str:
    """Return a whitespace-collapsed excerpt around ``pos``, snapped to word
    boundaries and marked with ellipses when truncated."""
    start = max(pos - width // 3, 0)
    end = min(pos + (2 * width) // 3, len(text))
    frag = text[start:end]
    # Drop partial words at the trimmed edges.
    if start > 0 and " " in frag:
        frag = frag[frag.find(" ") + 1 :]
    if end < len(text) and " " in frag:
        frag = frag[: frag.rfind(" ")]
    frag = re.sub(r"\s+", " ", frag).strip()
    return f"{'…' if start > 0 else ''}{frag}{'…' if end < len(text) else ''}"


@dataclass
class ShelfConfig:
    """Persistent shelf metadata, stored as ``.docshelf.json`` at the root."""

    name: str = "Document Shelf"
    remote: str = ""
    branch: str = "main"
    preamble: str = DEFAULT_PREAMBLE
    category_order: list[str] = field(default_factory=list)
    split_threshold_bytes: int = DEFAULT_SPLIT_THRESHOLD_BYTES
    #: How split documents render in INDEX.md: "inline" lists every section,
    #: "subindex" links the per-document SUBINDEX.md, "auto" (default)
    #: inlines small splits and switches to SUBINDEX beyond the threshold.
    index_style: str = "auto"
    subindex_threshold_sections: int = DEFAULT_SUBINDEX_THRESHOLD
    #: URL provider for generated links: "github" (default), "gitlab",
    #: "gitea", "custom" (uses ``url_template``), or "none" (relative links).
    provider: str = "github"
    #: Template for ``provider="custom"`` — placeholders {owner}/{repo}/
    #: {branch}/{path}. Covers S3, R2, or any static host.
    url_template: str = ""

    def url_for(self, relative_path: str) -> str:
        """Resolve a shelf-relative path to a fetch URL under this config."""
        from docshelf_mcp.core.indexer import shelf_url

        return shelf_url(self.provider, self.remote, self.branch, self.url_template, relative_path)

    @classmethod
    def load(cls, shelf_root: Path) -> ShelfConfig:
        meta_path = shelf_root / SHELF_METADATA_FILENAME
        if not meta_path.is_file():
            return cls()
        data = json.loads(meta_path.read_text(encoding="utf-8"))
        return cls(**{k: v for k, v in data.items() if k in cls.__dataclass_fields__})

    def save(self, shelf_root: Path) -> None:
        meta_path = shelf_root / SHELF_METADATA_FILENAME
        atomic_write_text(meta_path, json.dumps(asdict(self), indent=2) + "\n")


def _spec_manifest(name: str) -> dict:
    """The shelf-spec v0 manifest docshelf-mcp scaffolds for a document shelf.

    Minimal by design: the two REQUIRED fields (``spec_version``, ``mode``)
    plus the document-profile identity docshelf-mcp actually is. ``categories``
    is left **implicit** (the field is omitted) on purpose — docshelf-mcp
    creates category directories on demand, so a declared list would go stale
    the moment a new one is added and trip openshelf's ``category-undeclared``
    rule. openshelf ``spec/SPEC.md`` §2.1, §3.
    """
    return {
        "spec_version": SPEC_VERSION,
        "mode": "single",
        "name": name,
        "profile": "document",
        "docs_root": "docs",
        "index": {"path": "INDEX.md", "generated_by": "docshelf-mcp"},
    }


def _read_spec_manifest(shelf_root: Path) -> dict | None:
    """Load ``shelf.yml`` as a mapping, or ``None`` when it is absent,
    unreadable, not valid YAML, or not a mapping.

    docshelf-mcp treats the manifest as advisory: schema-validating it is
    openshelf's job (its ``shelf_validate`` reports ``manifest-invalid``).
    Here a manifest that can't be read simply gives the config-conflict check
    nothing to compare against, so it stays silent rather than erroring.
    """
    manifest_path = shelf_root / SHELF_MANIFEST_FILENAME
    if not manifest_path.is_file():
        return None
    try:
        data = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        return None
    return data if isinstance(data, dict) else None


def _manifest_extra_dirs(manifest: dict | None) -> set[str]:
    """Sidecar directories declared in ``shelf.yml`` ``extra_dirs``, as
    shelf-root-relative posix strings.

    Normalized the way openshelf's validator does it (``Path(d).as_posix()``),
    so a trailing slash in the manifest still matches. Entries that are not
    strings are ignored — schema validation is openshelf's job. SPEC §2, §9.1.
    """
    declared = manifest.get("extra_dirs") if manifest else None
    if not isinstance(declared, list):
        return set()
    return {Path(d).as_posix() for d in declared if isinstance(d, str) and d}


def _split_path_entries(category_dir: Path, md_files: Iterable[Path]) -> dict[Path, Path]:
    """The entry of ``category_dir`` each document's split path names, as spelt on disk.

    ``category_dir / md.stem`` is the path add_document writes and the index
    reads. On a case-insensitive filesystem it also names ``Images/`` next to
    ``images.md``; matching ``lstat`` (device, inode) finds that entry, and on
    a case-sensitive one only the exact name. A split path that names nothing,
    or cannot be looked at, is left out.
    """
    by_id: dict[tuple[int, int], Path] = {}
    try:
        entries = list(category_dir.iterdir())
    except OSError:
        return {}
    for entry in entries:
        try:
            st = entry.lstat()
        except OSError:
            continue
        by_id[(st.st_dev, st.st_ino)] = entry
    found: dict[Path, Path] = {}
    for md in md_files:
        try:
            st = (category_dir / md.stem).lstat()
        except OSError:
            continue
        entry = by_id.get((st.st_dev, st.st_ino))
        if entry is not None:
            found[md] = entry
    return found


def _manifest_config_conflicts(manifest: dict, config: ShelfConfig) -> list[str]:
    """Overlapping-field disagreements between ``shelf.yml`` and ``.docshelf.json``.

    Mirrors openshelf's validator rule ``docshelf-config-conflict`` (same
    comparisons, same wording) so both tools describe the drift in one
    language. Only the two documented overlaps are checked: the manifest
    ``name`` vs the config ``name``, and the manifest ``categories`` (when
    explicitly declared) vs the config ``category_order``. A ``category_order``
    that names a category the manifest does not declare is the conflict — the
    manifest's explicit list is the contract. openshelf ``spec/SPEC.md`` §3.1.
    """
    conflicts: list[str] = []
    manifest_name = manifest.get("name")
    if (
        isinstance(manifest_name, str)
        and manifest_name
        and config.name
        and manifest_name != config.name
    ):
        conflicts.append(f"name: shelf.yml '{manifest_name}' vs .docshelf.json '{config.name}'")
    declared = manifest.get("categories")
    if isinstance(declared, list) and declared and config.category_order:
        extra = sorted(set(config.category_order) - {str(c) for c in declared})
        if extra:
            conflicts.append("category_order lists undeclared categories: " + ", ".join(extra))
    return conflicts


@dataclass
class AddResult:
    """Outcome of :meth:`Shelf.add_document`."""

    document_path: Path
    section_paths: list[Path]
    was_split: bool
    converted_from_pdf: bool
    #: Heuristic warnings about suspicious section headings (detection only).
    warnings: list[SectionWarning] = field(default_factory=list)
    #: True when this add replaced an existing document at the same path
    #: (an in-place update, or an explicit ``overwrite=True`` replacement).
    overwritten: bool = False
    #: True when this add wiped an existing split directory because the new
    #: content no longer qualifies for splitting (its sections were removed).
    unsplit: bool = False


@dataclass
class RemoveResult:
    """Outcome of :meth:`Shelf.remove_document`."""

    #: Everything that was (or, for a dry run, would be) deleted.
    removed_paths: list[Path]
    was_split: bool
    dry_run: bool


@dataclass
class RenameResult:
    """Outcome of :meth:`Shelf.rename_document`."""

    #: Document path (relative to the shelf root) before the rename/move.
    old_path: str
    #: Document path after the rename/move.
    new_path: str
    was_split: bool
    #: True if the target path differs from the source (a real move happened);
    #: False for a metadata-only update (title/description, same slug).
    moved: bool
    dry_run: bool


@dataclass
class ReadResult:
    """Outcome of :meth:`Shelf.read_document`."""

    #: Normalized path relative to the shelf root.
    relative_path: str
    content: str
    size_bytes: int
    #: True if the file is larger than the returned slice.
    truncated: bool
    #: Byte offset to pass as ``offset`` to read the next page. Because slices
    #: are snapped to UTF-8 character boundaries, this can differ from
    #: ``offset + max_bytes``; page with it (not a hand-computed offset) so no
    #: character is lost or duplicated across pages.
    next_offset: int = 0


@dataclass
class DoctorFinding:
    """One integrity issue found by :meth:`Shelf.doctor`."""

    rule: str
    severity: str  # "error" | "warning" | "info"
    #: Path (relative to the shelf root, posix) the finding is about.
    path: str
    detail: str
    suggested_fix: str
    #: Set True when ``doctor(fix=True)`` resolved this finding.
    fixed: bool = False


class Shelf:
    """High-level shelf operations.

    Instantiate with the path to a shelf directory (the directory itself need
    not exist — :meth:`init` will create it).

    >>> shelf = Shelf("~/Documents/my-docs").init(name="My Docs",
    ...     remote="https://github.com/me/my-docs")
    >>> shelf.add_document("manual.pdf", category="laptops", title="ThinkPad X1")
    >>> shelf.rebuild_index()

    ``hints`` rewords the lines INDEX.md and SUBINDEX.md add around the
    entries, which name docshelf's tools (see :class:`IndexHints`). It belongs
    to the instance, not to one call: every render uses it, and so does
    :meth:`doctor`, whose ``stale-index`` compares INDEX.md with a fresh render
    — a host's own wording must not read as an out-of-date index, and
    ``doctor(fix=True)`` must not put docshelf's wording back.
    """

    #: Class-level default, so a subclass whose own ``__init__`` does not call
    #: ``super().__init__`` still renders docshelf's wording.
    hints: IndexHints = DEFAULT_HINTS

    def __init__(self, root: Path | str, *, hints: IndexHints = DEFAULT_HINTS) -> None:
        self.root = Path(root).expanduser().resolve()
        self.hints = hints
        self._config: ShelfConfig | None = None

    # ------------------------------------------------------------------ config

    @property
    def config(self) -> ShelfConfig:
        if self._config is None:
            self._config = ShelfConfig.load(self.root)
        return self._config

    def save_config(self) -> None:
        self.config.save(self.root)

    # ------------------------------------------------------------- bootstrap

    def init(
        self,
        *,
        name: str = "Document Shelf",
        remote: str = "",
        branch: str = "main",
        default_categories: Iterable[str] | None = None,
        provider: str = "",
        url_template: str = "",
        manifest: bool = False,
    ) -> Shelf:
        """Create the shelf directory layout if it doesn't already exist.

        Idempotent: existing files and directories are preserved.

        When ``manifest=True``, also scaffold a ``shelf.yml`` — the shelf-spec
        v0 manifest (``spec_version "0.1"``, ``mode: single``, ``profile:
        document``) — next to ``.docshelf.json``, making the shelf conformant to
        openshelf's spec (#63). Off by default and never overwrites an existing
        manifest, so a shelf's default shape is unchanged; a shelf without one
        stays valid here (the manifest requirement is openshelf's, not
        docshelf's).
        """
        # Fail fast on a provider config that can only render a link-less
        # INDEX (#67); a hand-edited .docshelf.json is covered by doctor's
        # unknown-provider / custom-without-template rules instead.
        if provider and provider not in URL_PROVIDERS:
            raise ValueError(
                f"unknown provider {provider!r}; expected one of: " + ", ".join(URL_PROVIDERS)
            )
        if provider == "custom" and not url_template:
            raise ValueError(
                "provider 'custom' needs url_template with {owner}/{repo}/"
                "{branch}/{path} placeholders"
            )
        self.root.mkdir(parents=True, exist_ok=True)
        (self.root / "docs").mkdir(exist_ok=True)

        config = ShelfConfig.load(self.root)
        config.name = config.name or name
        if name and config.name == "Document Shelf":
            config.name = name
        if remote:
            config.remote = remote
        if branch:
            config.branch = branch
        if provider:
            config.provider = provider
        if url_template:
            config.url_template = url_template
        # The stored intro follows the provider while it is a docshelf
        # default (#127); the user's own text is left as written.
        if config.preamble in DEFAULT_PREAMBLES:
            config.preamble = default_preamble(config.provider)
        if default_categories:
            # The directory add_document writes to, and its name in
            # category_order (#126): "Zeta Docs" is docs/zeta-docs/, not a
            # second, empty docs/Zeta Docs/ next to it.
            for cat in default_categories:
                cat_dir = self._category_dir(cat)
                cat_dir.mkdir(exist_ok=True)
                if cat_dir.name not in config.category_order:
                    config.category_order.append(cat_dir.name)
        config.save(self.root)
        self._config = config

        # .gitignore — keep the shelf friendly with git users.
        gitignore = self.root / ".gitignore"
        if not gitignore.exists():
            gitignore.write_text(
                "# docshelf — local-only artefacts\n.DS_Store\n*.swp\n__pycache__/\n",
                encoding="utf-8",
            )

        # shelf.yml — the shelf-spec v0 manifest (#63). Opt-in and idempotent:
        # only written when asked, and never clobbers a hand-edited one, so the
        # default shape of a shelf is unchanged. Its name mirrors the resolved
        # config name, so a freshly-scaffolded shelf carries no config-conflict.
        if manifest:
            manifest_path = self.root / SHELF_MANIFEST_FILENAME
            if not manifest_path.exists():
                atomic_write_text(
                    manifest_path,
                    yaml.safe_dump(
                        _spec_manifest(config.name),
                        sort_keys=False,
                        allow_unicode=True,
                    ),
                )

        # Seed INDEX.md so a fresh shelf is browsable immediately.
        self.rebuild_index()
        return self

    # --------------------------------------------------------- add document

    def add_document(
        self,
        source: Path | str,
        *,
        category: str,
        title: str,
        slug: str | None = None,
        description: str = "",
        split: bool = True,
        quality: Quality = "fast",
        rebuild_index: bool = True,
        overwrite: bool = False,
    ) -> AddResult:
        """Add (or replace) a document in the shelf.

        Args:
            source: Path to a ``.pdf`` or ``.md`` file.
            category: Category bucket (e.g. ``"laptops"``). Created if missing.
            title: Human-readable title — used in the INDEX entry.
            slug: Optional filename stem. When given, the document is written to
                ``docs/<category>/<slug>.md`` (the slug is itself slugified for
                filesystem safety) while ``title`` still drives the INDEX entry
                and heading untouched — so a non-latin title can live at a latin,
                date-prefixed path. A ``None`` or blank slug falls back to the
                title-derived filename (the default behavior).
            description: Short description (one sentence). Empty by default.
            split: If True (default) and the document is large enough, split it
                by H2 into a sibling subdirectory; a chapter still larger than
                ``split_threshold_bytes`` is divided at its ``###`` (then
                ``####``) headings into ``NNN-MM-slug.md`` files beside the
                others (:func:`~docshelf_mcp.core.splitter.plan_split`).
            quality: PDF conversion quality preset (``"fast"`` or ``"high"``).
            rebuild_index: If True (default), regenerate INDEX.md after writing
                the document. Batch callers can pass False and call
                :meth:`rebuild_index` once at the end for O(N) instead of
                O(N²) index rebuilds.
            overwrite: Replace an existing *different* document when the title
                (and category) slugify onto a path another document already
                occupies. Off by default so a slug collision can't silently
                destroy the earlier document. Re-adding the **same** title is
                always an in-place update and needs no flag.

        Returns:
            :class:`AddResult` with the on-disk paths.

        Raises:
            FileNotFoundError: ``source`` doesn't exist.
            ValueError: ``source`` is not a supported input type.
            DocumentExistsError: The target slug is occupied by a different
                document and ``overwrite`` is False.
            SplitDirConflictError: ``docs/<category>/<stem>/`` exists and is not
                a docshelf split directory (:func:`inspect_split_dir` names
                why), so writing or wiping the document's sections would
                delete it. Raised whatever ``overwrite`` says.
        """
        source = Path(source).expanduser().resolve()
        if not source.exists():
            raise FileNotFoundError(f"Source not found: {source}")

        suffix = source.suffix.lower()
        if suffix not in SUPPORTED_INPUT_SUFFIXES:
            raise ValueError(
                f"Unsupported source type {suffix!r}; expected one of "
                f"{', '.join(SUPPORTED_INPUT_SUFFIXES)}"
            )

        category_dir = self._category_dir(category)
        category_dir.mkdir(parents=True, exist_ok=True)

        # An explicit slug (#75) decouples the on-disk filename from the display
        # title: `title` still drives the INDEX entry and the prepended heading,
        # while `slug` — slugified for filesystem safety — names the file, so a
        # Cyrillic title can live at a latin, date-prefixed path. A None or blank
        # slug (or one that slugifies to nothing) falls back to the title-derived
        # stem, keeping today's behavior exactly.
        stem_source = slug if slug is not None and slugify(slug, max_len=80) else title
        doc_stem = slugify(stem_source, max_len=80) or "document"
        # A shelf built before #128 holds this document under the old slug
        # (быстрыи-старт.md for "Быстрый старт"): update it there rather than
        # add a second copy next to it. rename_document moves it to the new name.
        legacy_stem = legacy_slugify(stem_source, max_len=80) or "document"
        if (
            legacy_stem != doc_stem
            and not (category_dir / f"{doc_stem}.md").exists()
            and (category_dir / f"{legacy_stem}.md").is_file()
            and self._is_same_document(category_dir, f"{legacy_stem}.md", title)
        ):
            doc_stem = legacy_stem
        doc_path = category_dir / f"{doc_stem}.md"

        # Collision guard: if the target path is already held by a *different*
        # document, refuse (unless overwrite) rather than silently clobber it.
        # Checked before the (possibly expensive) conversion so we fail fast.
        overwritten = doc_path.exists()
        if (
            overwritten
            and not overwrite
            and not self._is_same_document(category_dir, doc_path.name, title)
        ):
            existing_title = self._existing_title(category_dir, doc_path.name)
            raise DocumentExistsError(
                f"{doc_path.relative_to(self.root).as_posix()} already holds a "
                f"different document"
                + (f" (title {existing_title!r})" if existing_title else "")
                + f"; adding title {title!r} would overwrite it. Choose a "
                "distinct title/category, or pass overwrite=True to replace it."
            )

        # Foreign-directory guard: both branches below delete `<stem>/` — the
        # split rewrites it, the unsplit wipes it as stale sections. Only a
        # directory shaped like a split is ours to delete; an images/ folder
        # that happens to share the stem is not, and overwrite=True does not
        # change that (it replaces a document, not a directory). Checked
        # before conversion and before doc_path is written, so a refusal
        # leaves nothing half-added.
        split_dir = category_dir / doc_stem
        problem = inspect_split_dir(split_dir)[1]
        if problem is not None:
            raise SplitDirConflictError(
                f"{split_dir.relative_to(self.root).as_posix()} is not a docshelf "
                f"split directory: it {problem}. Adding title {title!r} would "
                "delete it with the document's sections. Choose a distinct "
                "title/slug, or move it aside — overwrite=True does not apply to it."
            )

        raw_md = source_to_markdown(source, quality=quality)
        converted_from_pdf = suffix == ".pdf"

        cleaned = clean_markdown(raw_md)

        # Flag a conversion that came back with (almost) no text — the typical
        # signature of a scanned / image-only source. Detection only: the file
        # is still written so the caller can decide what to do (e.g. re-run with
        # quality="high" / OCR). Measured before the title is prepended.
        warnings: list[SectionWarning] = []
        if is_empty_conversion(cleaned):
            warnings.append(
                SectionWarning(
                    index=0,
                    heading="",
                    rule="empty-conversion",
                    detail="conversion produced little or no text; the source may "
                    "be a scanned / image-only document — try quality='high' or "
                    "OCR the source before adding it",
                )
            )

        if not cleaned.lstrip().startswith("#"):
            cleaned = f"# {title}\n\n{cleaned}"
        doc_path.write_text(cleaned, encoding="utf-8")

        section_paths: list[Path] = []
        was_split = False
        unsplit = False
        if split and should_split(cleaned, self.config.split_threshold_bytes):
            sections = split_by_h2(cleaned)
            if len(sections) >= 2:
                # A chapter over the threshold is divided at its ### headings
                # too (#129), so no section file is a whole oversized chapter.
                section_paths = write_split_files(
                    sections, split_dir, threshold_bytes=self.config.split_threshold_bytes
                )
                was_split = True
                warnings.extend(lint_sections(sections))
        elif is_split_dir(split_dir) and not should_split(
            cleaned, self.config.split_threshold_bytes
        ):
            # The new content no longer qualifies for splitting, so its old
            # section files are stale — wipe them. Gated on the *content*, not
            # the `split` argument: re-adding still-splittable content with
            # split=False leaves the existing valid split intact instead of
            # silently collapsing it (#47). is_split_dir, not is_dir: the guard
            # above already refused a foreign directory; this keeps the rmtree
            # itself from ever reaching one.
            import shutil

            shutil.rmtree(split_dir)
            unsplit = True

        # Record title/description in .meta.json for the indexer.
        self._update_category_meta(category_dir, doc_path.name, title, description)

        # Auto-rebuild INDEX.md so the on-disk state and the index stay in sync.
        # Batch callers pass rebuild_index=False and rebuild once at the end.
        if rebuild_index:
            self.rebuild_index()

        return AddResult(
            document_path=doc_path,
            section_paths=section_paths,
            was_split=was_split,
            converted_from_pdf=converted_from_pdf,
            warnings=warnings,
            overwritten=overwritten,
            unsplit=unsplit,
        )

    # ------------------------------------------------------ add directory

    def add_directory(
        self,
        source_dir: Path | str,
        *,
        category: str,
        pattern: Iterable[str] = SUPPORTED_INPUT_GLOBS,
        split: bool = True,
        quality: Quality = "fast",
    ) -> list[dict]:
        """Add every matching file in a directory, rebuilding the index once.

        Each file's title defaults to a humanized version of its filename
        stem. Files are processed in sorted order; a per-file failure (e.g. a
        corrupt PDF) is captured and reported, and the remaining files are
        still ingested.

        Args:
            source_dir: Directory to scan (non-recursive).
            category: Category bucket for every file. Created if missing.
            pattern: Glob patterns to include. Defaults to every supported
                input type (Markdown, PDF, DOCX, HTML, EPUB — the globs for
                :data:`~docshelf_mcp.core.converter.SUPPORTED_INPUT_SUFFIXES`).
            split: Passed through to :meth:`add_document`.
            quality: PDF conversion quality preset.

        Returns:
            One result dict per file, each with ``file`` and ``status``
            (``"ok"`` or ``"error"``); ``ok`` entries carry the
            :class:`AddResult`, ``error`` entries carry an ``error`` string.

        Raises:
            FileNotFoundError: ``source_dir`` doesn't exist or isn't a directory.
        """
        source_dir = Path(source_dir).expanduser().resolve()
        if not source_dir.is_dir():
            raise FileNotFoundError(f"Not a directory: {source_dir}")

        matches: list[Path] = []
        seen: set[Path] = set()
        for pat in pattern:
            for p in source_dir.glob(pat):
                if p.is_file() and p not in seen:
                    seen.add(p)
                    matches.append(p)
        matches.sort()

        results: list[dict] = []
        for path in matches:
            title = _title_from_filename(path.stem)
            try:
                result = self.add_document(
                    path,
                    category=category,
                    title=title,
                    split=split,
                    quality=quality,
                    rebuild_index=False,  # defer — rebuild once below
                )
                results.append({"file": path.name, "status": "ok", "result": result})
            except Exception as exc:  # noqa: BLE001 — one bad file must not abort the batch
                results.append({"file": path.name, "status": "error", "error": str(exc)})

        # A single rebuild reflects every successfully-added file.
        self.rebuild_index()
        return results

    # -------------------------------------------------------- read document

    def read_document(
        self,
        relative_path: str,
        *,
        max_bytes: int = 100_000,
        offset: int = 0,
    ) -> ReadResult:
        """Read a document or section file from inside the shelf's ``docs/``.

        Lets an agent fetch exact content over MCP even when the shelf isn't a
        public GitHub repo (the raw-URL trick only works for public repos).

        Args:
            relative_path: Path relative to the shelf root, as returned by
                :meth:`search` / :func:`scan_shelf` (e.g.
                ``"docs/routers/mikrotik/003-firewall.md"``).
            max_bytes: Cap the returned slice so a huge datasheet can't blow up
                the caller's context window. ``truncated`` flags when hit. The
                slice is snapped to UTF-8 character boundaries, so it may come
                back a few bytes under ``max_bytes`` (never over, except when
                ``max_bytes`` is smaller than a single leading character — then
                that whole character is returned so paging makes progress).
            offset: Byte offset to start from, for paging through a big file.
                Use :attr:`ReadResult.next_offset` from the previous page rather
                than a hand-computed ``offset + max_bytes`` so no multibyte
                character is split, lost, or duplicated across pages.

        Raises:
            ValueError: ``offset``/``max_bytes`` negative, or the path resolves
                outside the shelf's ``docs/`` directory (traversal / symlink
                escape).
            FileNotFoundError: No such file under ``docs/``.
        """
        if offset < 0 or max_bytes < 0:
            raise ValueError("offset and max_bytes must be non-negative")

        docs_root = (self.root / "docs").resolve()
        target = (self.root / relative_path).resolve()
        if not target.is_relative_to(docs_root):
            raise ValueError(f"Path escapes the shelf docs/ directory: {relative_path!r}")
        if not target.is_file():
            raise FileNotFoundError(f"Document not found under docs/: {relative_path!r}")

        data = target.read_bytes()
        size = len(data)
        start, end = _utf8_safe_bounds(data, offset, max_bytes)
        chunk = data[start:end]
        return ReadResult(
            relative_path=target.relative_to(self.root).as_posix(),
            content=chunk.decode("utf-8", errors="replace"),
            size_bytes=size,
            truncated=end < size,
            next_offset=end,
        )

    # ------------------------------------------------------ remove document

    def remove_document(
        self,
        *,
        category: str,
        document: str,
        dry_run: bool = False,
    ) -> RemoveResult:
        """Remove a document — and everything the shelf created for it.

        Deletes the document file, its split-section directory (if any),
        and its ``.meta.json`` entry, then rebuilds INDEX.md. With
        ``dry_run=True`` nothing is touched; the result lists what would go.
        A same-stem directory that is not shaped like a split
        (:func:`is_split_dir`) is not the document's: it is left in place and
        not listed, and ``was_split`` is False.

        Args:
            category: Category the document lives in (same form as used
                at ``add_document`` time — it is slugified identically).
            document: Filename (``foo.md``), slug (``foo``), or the
                human title used at add time (it is slugified to find
                the file).
            dry_run: Report without deleting.

        Raises:
            FileNotFoundError: The category or document doesn't exist.
        """
        category_dir = self._category_dir(category)
        category_slug = category_dir.name
        if not category_dir.is_dir():
            raise FileNotFoundError(
                f"Category not found: {category_slug!r} (under {self.root / 'docs'})"
            )

        doc_path = self._resolve_document(category_dir, document)
        if doc_path is None:
            raise FileNotFoundError(
                f"Document not found in {category_slug!r}: {document!r} "
                "(tried the literal filename and its slugified form)"
            )

        split_dir = category_dir / doc_path.stem
        was_split = is_split_dir(split_dir)
        removed: list[Path] = [doc_path] + ([split_dir] if was_split else [])

        if not dry_run:
            doc_path.unlink()
            if was_split:
                import shutil

                shutil.rmtree(split_dir)
            self._prune_category_meta(category_dir, doc_path.name)
            self.rebuild_index()

        return RemoveResult(removed_paths=removed, was_split=was_split, dry_run=dry_run)

    # ------------------------------------------------------ rename document

    def rename_document(
        self,
        *,
        category: str,
        document: str,
        new_title: str | None = None,
        new_category: str | None = None,
        new_description: str | None = None,
        dry_run: bool = False,
    ) -> RenameResult:
        """Retitle, recategorize, or re-describe a document without re-adding it.

        Moves the document ``.md``, its split-section directory (if any), and
        its ``.meta.json`` entry — no re-conversion — then rebuilds INDEX.md.
        At least one of ``new_title`` / ``new_category`` / ``new_description``
        must be given. Changing the title (or category) changes the on-disk slug
        (or directory); a description-only change is an in-place metadata update.

        Args:
            category: Current category the document lives in.
            document: Filename, slug, or current title (resolved like
                :meth:`remove_document`).
            new_title: New display title. Re-slugifies the filename.
            new_category: New category bucket. Created if missing.
            new_description: New one-line description.
            dry_run: Report the planned move without touching disk.

        Raises:
            ValueError: No change requested.
            FileNotFoundError: The source category or document doesn't exist.
            DocumentExistsError: The target path is already held by a different
                document.
        """
        if new_title is None and new_category is None and new_description is None:
            raise ValueError(
                "rename_document needs at least one of new_title / new_category / new_description"
            )

        category_dir = self._category_dir(category)
        category_slug = category_dir.name
        if not category_dir.is_dir():
            raise FileNotFoundError(
                f"Category not found: {category_slug!r} (under {self.root / 'docs'})"
            )
        doc_path = self._resolve_document(category_dir, document)
        if doc_path is None:
            raise FileNotFoundError(f"Document not found in {category_slug!r}: {document!r}")

        # Resolve the effective title/description (fall back to current values).
        cur_title = self._existing_title(category_dir, doc_path.name) or (
            _title_from_filename(doc_path.stem)
        )
        cur_desc = self._existing_description(category_dir, doc_path.name)
        title = new_title if new_title is not None else cur_title
        description = new_description if new_description is not None else cur_desc

        # Resolve the target category dir + filename.
        new_cat_dir = self._category_dir(new_category) if new_category is not None else category_dir
        new_stem = (
            (slugify(new_title, max_len=80) or "document")
            if new_title is not None
            else doc_path.stem
        )
        new_doc_path = new_cat_dir / f"{new_stem}.md"

        moved = new_doc_path != doc_path
        if moved and new_doc_path.exists():
            raise DocumentExistsError(
                f"{new_doc_path.relative_to(self.root).as_posix()} already exists; "
                "choose a distinct new title/category or remove the target first."
            )

        old_split = category_dir / doc_path.stem
        was_split = old_split.is_dir()
        new_split = new_cat_dir / new_stem
        # Pre-flight the split-dir target too (#66): an orphaned directory at
        # the destination would make the second rename below fail AFTER the
        # parent .md already moved, leaving the shelf half-renamed.
        if moved and was_split and new_split.exists():
            raise DocumentExistsError(
                f"{new_split.relative_to(self.root).as_posix()} already exists; "
                "the split directory can't move there — remove or rename the "
                "existing directory first (doctor reports it as "
                "orphaned-split-dir)."
            )

        if not dry_run:
            if moved:
                new_cat_dir.mkdir(parents=True, exist_ok=True)
                doc_path.rename(new_doc_path)
                if was_split:
                    try:
                        old_split.rename(new_split)
                    except OSError:
                        # Roll the parent file back: a failed split move must
                        # not leave the document renamed with its sections,
                        # meta and INDEX stranded at the old slug (#66).
                        new_doc_path.rename(doc_path)
                        raise
                self._prune_category_meta(category_dir, doc_path.name)
                _corpus_cache.pop(doc_path, None)
            self._update_category_meta(new_cat_dir, new_doc_path.name, title, description)
            self.rebuild_index()

        return RenameResult(
            old_path=doc_path.relative_to(self.root).as_posix(),
            new_path=new_doc_path.relative_to(self.root).as_posix(),
            was_split=was_split,
            moved=moved,
            dry_run=dry_run,
        )

    def _category_dir(self, category: str) -> Path:
        """The directory documents of ``category`` live in: ``docs/<slug>``.

        A shelf built before #128 named it by the old slug (``настроики`` for
        "Настройки"). When only that directory exists, it is the category's —
        adding to it, removing from it, finding it — so an upgrade does not
        start a second directory for the same category. Renaming the
        directory to the new slug moves the category over.
        """
        docs_root = self.root / "docs"
        current = docs_root / (slugify(category, max_len=80) or "uncategorized")
        if current.is_dir():
            return current
        legacy = docs_root / (legacy_slugify(category, max_len=80) or "uncategorized")
        return legacy if legacy.is_dir() else current

    def _resolve_document(self, category_dir: Path, document: str) -> Path | None:
        """Find a document file by filename, slug, or (slugified) title.

        Matches against the real directory entries and returns the actual
        on-disk path. That keeps a case-insensitive filesystem (macOS /
        Windows) from resolving ``"Doomed.md"`` to a non-canonical path that
        no longer matches the ``doomed.md`` key in ``.meta.json``. Because only
        real files directly inside ``category_dir`` are eligible, a crafted
        ``"../../other.md"`` can never resolve to anything.

        A shelf built before #128 holds "Быстрый старт" as
        ``быстрыи-старт.md``. That name is tried last, and taken only when the
        title recorded for it is the one asked for: in a category with "Все"
        at ``все.md``, "Всё" finds nothing rather than the other document.
        """
        candidates = [document if document.endswith(".md") else f"{document}.md"]
        slug = slugify(document, max_len=80)
        if slug:
            candidates.append(f"{slug}.md")

        existing = {p.name: p for p in category_dir.glob("*.md") if p.is_file()}
        lower = {n.lower(): p for n, p in existing.items()}

        def lookup(name: str) -> Path | None:
            return existing.get(name) or lower.get(name.lower())

        for name in candidates:  # exact (case-sensitive) match wins
            if name in existing:
                return existing[name]
        for name in candidates:  # then case-insensitive
            hit = lower.get(name.lower())
            if hit is not None:
                return hit
        legacy = legacy_slugify(document, max_len=80)
        hit = lookup(f"{legacy}.md") if legacy and legacy != slug else None
        if hit is not None:
            title = self._existing_title(category_dir, hit.name)
            if title is not None and slugify(title, max_len=80) == slug:
                return hit
        return None

    def _prune_category_meta(self, category_dir: Path, filename: str) -> None:
        meta_path = category_dir / ".meta.json"
        if not meta_path.is_file():
            return
        try:
            data = json.loads(meta_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            return
        if filename not in data:
            return
        del data[filename]
        if data:
            atomic_write_text(meta_path, json.dumps(data, indent=2, ensure_ascii=False) + "\n")
        else:
            meta_path.unlink()

    def _existing_title(self, category_dir: Path, filename: str) -> str | None:
        """Return the title stored in ``.meta.json`` for ``filename``, if any.

        None when there is no meta file, no entry for the file, or the meta is
        unreadable — callers treat "unknown" as "not the same document".
        """
        meta_path = category_dir / ".meta.json"
        if not meta_path.is_file():
            return None
        try:
            data = json.loads(meta_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            return None
        entry = data.get(filename) if isinstance(data, dict) else None
        if isinstance(entry, dict):
            title = entry.get("title")
            return title if isinstance(title, str) else None
        return None

    def _existing_description(self, category_dir: Path, filename: str) -> str:
        """Return the stored description for ``filename`` (``""`` if none)."""
        meta_path = category_dir / ".meta.json"
        if not meta_path.is_file():
            return ""
        try:
            data = json.loads(meta_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            return ""
        entry = data.get(filename) if isinstance(data, dict) else None
        if isinstance(entry, dict):
            desc = entry.get("description")
            return desc if isinstance(desc, str) else ""
        return ""

    def _is_same_document(self, category_dir: Path, filename: str, title: str) -> bool:
        """Whether an existing file at ``filename`` is the same logical document.

        True only when the stored title matches ``title`` (case-insensitively,
        whitespace-trimmed) — i.e. an in-place update. A file with no recorded
        title (hand-dropped, unknown provenance) is treated as a *different*
        document, so it is not silently overwritten.
        """
        existing = self._existing_title(category_dir, filename)
        if existing is None:
            return False
        return existing.strip().lower() == title.strip().lower()

    def _update_category_meta(
        self,
        category_dir: Path,
        filename: str,
        title: str,
        description: str,
    ) -> None:
        meta_path = category_dir / ".meta.json"
        data: dict = {}
        if meta_path.is_file():
            try:
                data = json.loads(meta_path.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                data = {}
        data[filename] = {"title": title, "description": description}
        atomic_write_text(meta_path, json.dumps(data, indent=2, ensure_ascii=False) + "\n")

    # ------------------------------------------------------- index helpers

    def scan(self) -> list[DocumentEntry]:
        """List every document currently on the shelf."""
        return scan_shelf(self.root)

    def _index_text(self, entries: list[DocumentEntry]) -> str:
        """Render the INDEX.md text from ``entries`` — no side effects."""
        cfg = self.config
        return build_index(
            cfg.name,
            entries,
            remote=cfg.remote,
            branch=cfg.branch,
            preamble=cfg.preamble,
            category_order=cfg.category_order,
            index_style=cfg.index_style,
            subindex_threshold=cfg.subindex_threshold_sections,
            provider=cfg.provider,
            url_template=cfg.url_template,
            hints=self.hints,
        )

    def rebuild_index(self) -> Path:
        """(Re)generate ``INDEX.md`` — and a ``SUBINDEX.md`` per split
        document — from the on-disk state. Returns the INDEX path."""
        cfg = self.config
        entries = self.scan()
        write_subindexes(
            self.root,
            entries,
            remote=cfg.remote,
            branch=cfg.branch,
            provider=cfg.provider,
            url_template=cfg.url_template,
            hints=self.hints,
        )
        index_path = self.root / "INDEX.md"
        atomic_write_text(index_path, self._index_text(entries))
        return index_path

    def lint_shelf(self) -> dict[str, list[SectionWarning]]:
        """Scan every split document for suspicious section headings.

        Re-splits each split document's parent ``.md`` (the same input the
        original split saw) and runs :func:`lint_sections`, so the result
        matches what :meth:`add_document` reported. Returns a mapping of
        document relative path → warnings, omitting documents with none.
        """
        result: dict[str, list[SectionWarning]] = {}
        for entry in self.scan():
            if not entry.section_paths:
                continue
            try:
                text = (self.root / entry.relative_path).read_text(
                    encoding="utf-8", errors="replace"
                )
            except OSError:
                continue
            warnings = lint_sections(split_by_h2(text))
            if warnings:
                result[entry.relative_path] = warnings
        return result

    # ------------------------------------------------------------- doctor

    def doctor(self, *, fix: bool = False) -> list[DoctorFinding]:
        """Check the shelf for drift and (optionally) apply the safe fixes.

        Detects: stale ``.meta.json`` entries, orphaned split directories,
        split sections out of sync with their parent document, split sections
        git does not track, something other than a split at a document's
        split path, a stale ``INDEX.md``, duplicate titles within a
        category, and empty categories. With ``fix=True`` the *safe* subset is
        applied — prune stale meta entries, delete orphaned split dirs, write
        out-of-sync splits again from their parent documents, and rebuild the
        index — and those findings are marked ``fixed``.
        Everything else is report-only. Findings are returned sorted for stable
        diffing.

        An orphaned directory is only deleted when it is shaped like a split
        (:func:`is_split_dir` — ``NNN-*.md`` sections and ``SUBINDEX.md``, no
        subdirectories). Any other directory without a parent document — an
        ``images/`` folder, a sidecar of originals — is still reported as
        ``orphaned-split-dir`` but left in place, ``fixed=False``. One that
        does have a parent document is ``split-dir-conflict`` — re-adding the
        document refuses, so it is reported whatever ``shelf.yml`` declares —
        and is never deleted; only its ``NNN-*.md`` sections are read.
        Directories declared in ``shelf.yml`` ``extra_dirs`` are neither
        categories nor orphans here — never reported as such, never deleted —
        as in the shelf-spec validator (SPEC §2, §9.1).

        Uncommitted split directories suppress both the ``stale-index`` finding
        and the rebuild (#97): while they are there the index on disk and a
        render of the working tree describe different trees, so "out of date"
        is the wrong name for the difference and rebuilding publishes links no
        other checkout has. ``uncommitted-split-dir`` names the real choice
        instead, and once it is acted on the index check applies again.
        """
        import shutil

        findings: list[DoctorFinding] = []
        docs_root = self.root / "docs"
        if not docs_root.is_dir():
            return findings

        def rel(p: Path) -> str:
            return p.relative_to(self.root).as_posix()

        # Declared sidecars (shelf.yml extra_dirs) are neither categories nor
        # orphaned splits — skipped here as openshelf's validator skips them.
        manifest = _read_spec_manifest(self.root)
        extra_dirs = _manifest_extra_dirs(manifest)
        category_dirs = sorted(
            p for p in docs_root.iterdir() if p.is_dir() and rel(p) not in extra_dirs
        )

        structural_fix = False
        for category_dir in category_dirs:
            md_files = sorted(category_dir.glob("*.md"))
            stems = {p.stem for p in md_files}

            if not md_files:
                findings.append(
                    DoctorFinding(
                        "empty-category",
                        "info",
                        rel(category_dir),
                        "category directory contains no documents",
                        "remove the empty directory",
                    )
                )

            # stale-meta-entry: a .meta.json key with no matching file.
            meta_path = category_dir / ".meta.json"
            if meta_path.is_file():
                try:
                    data = json.loads(meta_path.read_text(encoding="utf-8"))
                except json.JSONDecodeError:
                    data = None
                    findings.append(
                        DoctorFinding(
                            "corrupt-meta",
                            "error",
                            rel(meta_path),
                            "`.meta.json` is not valid JSON",
                            "fix or delete the file, then rebuild_index",
                        )
                    )
                # meta-shape: valid JSON of the wrong shape (#65). The scan
                # coerces what it can (a bare string becomes the title), but
                # the file should be brought back to the documented shape.
                if data is not None and not isinstance(data, dict):
                    findings.append(
                        DoctorFinding(
                            "meta-shape",
                            "error",
                            rel(meta_path),
                            "top level must be an object mapping '<doc>.md' to "
                            '{"title": ..., "description": ...}',
                            "rewrite the file to the documented shape",
                        )
                    )
                if isinstance(data, dict):
                    bad_shape = sorted(
                        str(k)
                        for k, v in data.items()
                        if not isinstance(v, dict)
                        or any(
                            f in v and not isinstance(v[f], str) for f in ("title", "description")
                        )
                    )
                    if bad_shape:
                        findings.append(
                            DoctorFinding(
                                "meta-shape",
                                "error",
                                rel(meta_path),
                                "entries not shaped as objects with string "
                                "title/description: " + ", ".join(bad_shape),
                                'rewrite each entry as {"title": "...", "description": "..."}',
                            )
                        )
                    stale = sorted(k for k in data if not (category_dir / k).is_file())
                    for k in stale:
                        f = DoctorFinding(
                            "stale-meta-entry",
                            "warning",
                            rel(meta_path),
                            f"entry '{k}' has no matching document file",
                            "prune the entry",
                        )
                        findings.append(f)
                    if fix and stale:
                        for k in stale:
                            del data[k]
                        if data:
                            atomic_write_text(
                                meta_path, json.dumps(data, indent=2, ensure_ascii=False) + "\n"
                            )
                        else:
                            meta_path.unlink()
                        for f in findings:
                            if f.rule == "stale-meta-entry" and f.path == rel(meta_path):
                                f.fixed = True
                        structural_fix = True

            # orphaned-split-dir: a subdir with no parent <stem>.md. The rule
            # name stays for spec parity (and memshelf re-emits it), but only
            # a split-shaped directory is ours to delete under fix=True. A
            # directory some document's split path names is not an orphan even
            # when its name differs: on a case-insensitive filesystem Images/
            # is images.md's split path, reported once, below.
            split_entries = _split_path_entries(category_dir, md_files)
            claimed = set(split_entries.values())
            for sub in sorted(p for p in category_dir.iterdir() if p.is_dir()):
                if sub.stem in stems or sub in claimed or rel(sub) in extra_dirs:
                    continue
                if is_split_dir(sub):
                    f = DoctorFinding(
                        "orphaned-split-dir",
                        "warning",
                        rel(sub),
                        "split directory has no parent document",
                        "delete the directory",
                    )
                    if fix:
                        shutil.rmtree(sub)
                        f.fixed = True
                        structural_fix = True
                else:
                    f = DoctorFinding(
                        "orphaned-split-dir",
                        "warning",
                        rel(sub),
                        "directory has no parent document and is not a docshelf "
                        f"split directory: it {inspect_split_dir(sub)[1] or 'cannot be read'}"
                        " — fix=True leaves it in place",
                        "move it out of docs/, or declare it in shelf.yml "
                        "extra_dirs — doctor only deletes directories docshelf wrote",
                    )
                findings.append(f)

            # split-out-of-sync: the sections the index lists differ from a
            # fresh split. A same-stem directory with no NNN-*.md sections is
            # not this document's split, so there is nothing to compare.
            #
            # The sections are a copy of the parent, so fix=True writes a fresh
            # split from it — what re-adding the document does, without the
            # source. This is how a shelf built before #128 (section names
            # with и for й) takes the new names. Only a directory docshelf
            # wrote is rewritten: one holding anything else is
            # split-dir-conflict below, and stays as it is.
            for md in md_files:
                split_dir = category_dir / md.stem
                sections, problem = inspect_split_dir(split_dir)
                if not sections:
                    continue
                try:
                    text = md.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
                fresh = split_by_h2(text)
                threshold = self.config.split_threshold_bytes
                expected = _expected_split_names(fresh, threshold_bytes=threshold)
                actual = [p.name for p in sections]
                if expected != actual:
                    f = DoctorFinding(
                        "split-out-of-sync",
                        "warning",
                        rel(md),
                        "section files differ from a fresh split of the parent",
                        "run doctor with fix=True (or re-add the document) to "
                        "write the sections again from the parent",
                    )
                    if fix and problem is None:
                        write_split_files(fresh, split_dir, threshold_bytes=threshold)
                        f.fixed = True
                        structural_fix = True
                    findings.append(f)

            # split-dir-conflict (#118): the path a document's sections live at
            # holds something docshelf did not write — an images/ folder next
            # to images.md, a figure dropped into a split, a symlink, a plain
            # file. Re-adding the document refuses with SplitDirConflictError
            # whatever `overwrite` says: inspect_split_dir(...)[1] is the
            # pre-flight's test, so the refusal is announced here first, and
            # extra_dirs does not lift it. Named as spelt on disk. Never
            # deleted, not even by fix=True.
            for md in md_files:
                split_dir = category_dir / md.stem
                sections, problem = inspect_split_dir(split_dir)
                if problem is None:
                    continue
                read = (
                    f"only its NNN-*.md files are read as the sections of {md.name}"
                    if sections
                    else f"it is not read as the sections of {md.name}"
                )
                findings.append(
                    DoctorFinding(
                        "split-dir-conflict",
                        "warning",
                        rel(split_entries.get(md, split_dir)),
                        f"not a docshelf split directory: it {problem}; {read}, and "
                        "re-adding that document refuses whatever overwrite says",
                        "move it aside (for a split, just the files docshelf did not "
                        "write) — doctor never deletes it",
                    )
                )

        # duplicate-title within a category (from the resolved entries).
        by_cat_title: dict[tuple[str, str], list[str]] = {}
        for e in self.scan():
            by_cat_title.setdefault((e.category, e.title.strip().lower()), []).append(
                e.relative_path
            )
        for (cat, _title), paths in by_cat_title.items():
            if len(paths) > 1:
                for p in sorted(paths)[1:]:
                    findings.append(
                        DoctorFinding(
                            "duplicate-title",
                            "warning",
                            p,
                            f"title duplicates another document in '{cat}'",
                            "give one of the documents a distinct title",
                        )
                    )

        # colliding-category-dirs: two+ literal category directories that
        # slugify to the same slug (e.g. "Research Papers" and
        # "research-papers"). They render duplicate INDEX headers and merge
        # ambiguously under the slug-based category filter (#31), yet the
        # per-category checks above key on each literal dir name and never see
        # it (#49). Group by slug and flag any slug backed by more than one dir.
        # A declared sidecar is not a category (#118), so it collides with none.
        by_slug: dict[str, list[str]] = {}
        for category_dir in category_dirs:
            by_slug.setdefault(slugify(category_dir.name, max_len=80), []).append(category_dir.name)
        for slug, names in sorted(by_slug.items()):
            if len(names) > 1:
                quoted = ", ".join(repr(n) for n in sorted(names))
                findings.append(
                    DoctorFinding(
                        "colliding-category-dirs",
                        "warning",
                        "docs",
                        f"category directories {quoted} all map to slug '{slug}' — "
                        "they render duplicate INDEX headers and merge ambiguously "
                        "under the category filter",
                        "merge them into one directory (or rename so their slugs differ)",
                    )
                )

        # unknown-provider / custom-without-template: stored URL config that
        # makes shelf_url() return "" for every entry — the INDEX renders
        # with no links and nothing else complains (#67). Covers hand-edited
        # .docshelf.json; init_shelf validates the same thing up front.
        provider = self.config.provider or "github"
        if provider not in URL_PROVIDERS:
            findings.append(
                DoctorFinding(
                    "unknown-provider",
                    "error",
                    SHELF_METADATA_FILENAME,
                    f"provider '{provider}' is not one of: "
                    + ", ".join(URL_PROVIDERS)
                    + " — every INDEX link renders empty",
                    "set a supported provider (init_shelf or edit the file)",
                )
            )
        elif provider == "custom" and not self.config.url_template:
            findings.append(
                DoctorFinding(
                    "custom-without-template",
                    "error",
                    SHELF_METADATA_FILENAME,
                    "provider 'custom' has no url_template — every INDEX link renders empty",
                    "set url_template with {owner}/{repo}/{branch}/{path} placeholders",
                )
            )

        # docshelf-config-conflict: when a shelf.yml manifest (shelf-spec v0,
        # #63) is present it is the contract — flag any overlapping field it
        # disagrees with .docshelf.json on (name, categories/category_order).
        # An absent manifest leaves nothing to reconcile, so a shelf without
        # one is never flagged (the manifest requirement is openshelf's). This
        # mirrors openshelf's validator rule of the same name so both tools
        # describe the drift identically.
        if manifest is not None:
            conflicts = _manifest_config_conflicts(manifest, self.config)
            if conflicts:
                findings.append(
                    DoctorFinding(
                        "docshelf-config-conflict",
                        "warning",
                        SHELF_METADATA_FILENAME,
                        "; ".join(conflicts),
                        "align .docshelf.json with shelf.yml — the manifest is the contract",
                    )
                )

        # uncommitted-split-dir: sections that exist only in this working copy
        # (#97). They are shelf content to scan(), which walks the filesystem,
        # and content to nobody else — so an index rendered here cannot equal
        # one rendered from the committed tree, and `rebuild_index` publishes
        # links no other checkout can follow. This used to be reported as a
        # permanent `stale-index` with a fix that made things worse.
        uncommitted = uncommitted_split_dirs(self.root)
        for rel_dir in uncommitted:
            findings.append(
                DoctorFinding(
                    "uncommitted-split-dir",
                    "warning",
                    rel_dir,
                    "split sections are not committed — they exist only in this "
                    "working copy, so INDEX and search rendered here cannot match "
                    "any other checkout",
                    "commit the directory, or delete it and re-add the document "
                    "with split=False — the sections are a copy of the parent, "
                    "which keeps all of them",
                )
            )

        # stale-index: INDEX.md content differs from a fresh render. Only
        # meaningful when both sides describe the same tree: with uncommitted
        # sections around, the difference is the finding above, and calling it
        # "out of date" would be the same lie in a shorter form.
        index_path = self.root / "INDEX.md"
        current = index_path.read_text(encoding="utf-8") if index_path.is_file() else None
        if not uncommitted and current != self._index_text(self.scan()):
            f = DoctorFinding(
                "stale-index",
                "warning",
                "INDEX.md",
                "INDEX.md is out of date with the shelf contents",
                "run rebuild_index",
            )
            if fix:
                f.fixed = True
            findings.append(f)

        # The rebuild is suppressed for the same reason the hint is: it writes
        # the dead links itself, and doing that under `fix=True` — where the
        # caller asked for the *safe* subset — is worse than reporting.
        if (
            fix
            and not uncommitted
            and (structural_fix or any(x.rule == "stale-index" for x in findings))
        ):
            self.rebuild_index()

        findings.sort(key=lambda x: (x.path, x.rule))
        return findings

    # ------------------------------------------------------------- search

    def search(
        self,
        query: str,
        max_results: int = 10,
        *,
        mode: Literal["all", "any"] = "all",
    ) -> list[dict]:
        """Plain-text grep over all Markdown files in the shelf.

        Query tokens are space-split and matched case-insensitively. With
        ``mode="all"`` (default) a file must contain **every** token to count
        as a hit; ``mode="any"`` relaxes that to at-least-one token.

        Returns a list of hit dicts ordered by score (descending). Each hit
        has ``relative_path``, ``score`` (occurrence count, with heading matches
        weighted higher), ``snippet`` (a word-boundary-trimmed excerpt around
        the first match), and ``size``.

        For a split document the whole-file parent is skipped in favour of its
        section files — they are the targeted units an agent should fetch.

        File contents are cached in-process keyed by ``(mtime, size)``, so a
        repeat search within a session doesn't re-read unchanged files; the base
        and heading-boost counts are gathered in a single pass over each file.
        """
        if not query.strip():
            return []
        needles = [n.lower() for n in query.split() if n]
        if not needles:
            return []

        docs_root = self.root / "docs"
        hits: list[dict] = []
        if not docs_root.is_dir():
            return hits

        for md_file in docs_root.rglob("*.md"):
            if md_file.name == SUBINDEX_FILENAME:
                # Navigation pages would only echo the titles back as noise.
                continue
            # Skip a split document's whole-file parent — its content is fully
            # covered by the section files, which are the better fetch targets.
            # A same-stem folder of someone else's .md files covers none of it
            # (#118): only NNN-*.md sections count, the ones the index lists.
            split_dir = md_file.parent / md_file.stem
            if inspect_split_dir(split_dir)[0]:
                continue
            cached = self._cached_corpus(md_file)
            if cached is None:
                continue
            text, size = cached
            lower = text.lower()

            # One pass gathers the total (base) count, the heading-only count
            # (for the boost), and which needles were seen (for AND mode) —
            # instead of a full-text count plus a second splitlines() scan.
            # A needle never spans a newline, so per-line counts sum to the
            # whole-file count.
            base = 0
            heading_hits = 0
            seen: set[str] = set()
            for line in lower.splitlines():
                is_heading = line.lstrip().startswith("#")
                for n in needles:
                    c = line.count(n)
                    if c:
                        base += c
                        seen.add(n)
                        if is_heading:
                            heading_hits += c

            if mode == "all" and len(seen) < len(needles):
                continue
            if base == 0:
                continue
            score = base + _HEADING_BOOST * heading_hits
            first_pos = min((lower.find(n) for n in seen), default=0)
            hits.append(
                {
                    "relative_path": md_file.relative_to(self.root).as_posix(),
                    "score": score,
                    "snippet": _make_snippet(text, first_pos),
                    "size": size,
                }
            )
        hits.sort(key=lambda h: (-h["score"], h["relative_path"]))
        return hits[:max_results]

    def _cached_corpus(self, path: Path) -> tuple[str, int] | None:
        """Return ``(text, size_bytes)`` for ``path``, reading from disk only
        when the file is new or its ``(mtime, size)`` changed. Returns None if
        the file can't be stat'd or read."""
        try:
            st = path.stat()
        except OSError:
            return None
        entry = _corpus_cache.get(path)
        if entry is not None and entry[0] == st.st_mtime and entry[1] == st.st_size:
            _corpus_cache.move_to_end(path)
            return entry[2], entry[1]
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return None
        _corpus_cache[path] = (st.st_mtime, st.st_size, text)
        _corpus_cache.move_to_end(path)
        while len(_corpus_cache) > _CORPUS_CACHE_MAX:
            _corpus_cache.popitem(last=False)
        return text, st.st_size
