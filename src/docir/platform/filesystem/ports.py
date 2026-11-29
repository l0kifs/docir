"""Ports for the filesystem source of truth.

Git-versioned markdown files (and ``tags.yaml``) are canonical; the index is
derived from them. These ports abstract reading and writing those files so the
use cases stay ignorant of paths, YAML, and frontmatter encoding.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path

from docir.modules.documents.domain.entities.document import Document
from docir.modules.tags.domain.entities.tag import Tag


@dataclass(frozen=True, slots=True)
class RepeatedEntries:
    """A file whose frontmatter names one tag, glob or edge more than once.

    Only the file can say so: a :class:`Document` holds each entry once
    (issue-413546da5db7), so the repeat is invisible to every read and survives
    in the file until something rewrites it.
    """

    path: str
    doc_id: str
    #: ``tags`` / ``code`` / ``related`` -> the entries named more than once,
    #: edges in their compact ``<id>`` / ``<id>:<kind>`` form.
    repeats: Mapping[str, tuple[str, ...]]

    def describe(self) -> str:
        """``tags: x; code: a/**`` — what is repeated, for a message."""
        return "; ".join(f"{field}: {', '.join(values)}" for field, values in self.repeats.items())


@dataclass(frozen=True, slots=True)
class StoreSurvey:
    """Every source file read once: what parsed, what did not, and what repeats.

    The three file findings `check` reports — duplicate ids, `malformed`,
    `repeated-entry` — each used to read and parse the whole corpus on its own,
    which was four frontmatter parses per file on every `check`.
    """

    documents: tuple[Document, ...]
    malformed: tuple[tuple[str, str], ...]
    repeated: tuple[RepeatedEntries, ...]


class DocumentFileStore(ABC):
    """Reads and writes the canonical ``docs/<type>s/<id>-<slug>.md`` files."""

    @abstractmethod
    def write(self, document: Document, *, create: bool = False) -> str:
        """Write the document to disk, returning its path relative to the root.

        The path is ``<type>s/<id>-<slug>.md``. Overwrites in place when the
        document already exists. Pass ``create=True`` for a first write, which
        refuses to overwrite a file that is already there — a freshly allocated
        id whose file exists means the id is not actually free, and silently
        clobbering it would drop the existing document from every read path.
        """

    @abstractmethod
    def relocate(self, document: Document, *, from_path: str) -> str:
        """Write the document under its (new) type's directory, dropping ``from_path``.

        The paired write for a retype. A document's path is fixed at creation
        and reused forever, so changing the type alone would leave the file in
        the old type's directory — the layout would say one thing and the
        frontmatter another, on every document a rename touched.

        The *filename* is carried over rather than rebuilt: it encodes the id
        and the title slug at creation, and a retype is not a retitle, so
        reslugging here would bury the directory move in a rename git cannot
        follow.
        """

    @abstractmethod
    def read(self, path: str) -> Document:
        """Parse a single markdown file (relative path) into a Document."""

    @abstractmethod
    def delete(self, path: str) -> None:
        """Remove a document's markdown file from disk."""

    @abstractmethod
    def scan(self) -> Iterator[Document]:
        """Yield every document found under the docs root (for reindex).

        Implementations skip files that do not parse; use :meth:`find_malformed`
        to surface those.
        """

    def count(self) -> int:
        """How many source files the docs root holds, without parsing any.

        The counterpart to ``DocumentRepository.count``, and the pair is the
        point: the index is a derived projection of these files, so the two
        numbers disagreeing is the whole "your reads are answering from stale
        state" condition in one comparison. Deliberately counts *files* rather
        than parseable documents — a file that will not parse is one the index
        does not hold, which is exactly what the comparison should show.

        Defaults to ``0``; a real store overrides it.
        """
        return 0

    def find_malformed(self) -> list[tuple[str, str]]:
        """Return ``(path, reason)`` for source files that fail to parse.

        Defaults to none; a real store overrides this to report hand-edited or
        foreign files that ``scan`` skipped.
        """
        return []

    def find_malformed_claim(self, doc_id: str) -> tuple[str, str] | None:
        """``(path, problem)`` for a file named for ``doc_id`` that fails to parse.

        The by-id miss's question, answered without a scan of the corpus: the
        filename opens with the id (``<id>-<slug>.md``), so the claim is found by
        name and only a claimant is parsed. ``problem`` is one line, without the
        path the caller already has. ``None`` when nothing claims the id or every
        claimant parses. Defaults to ``None``; a real store overrides it.
        """
        del doc_id
        return None

    def find_repeated_entries(self) -> list[RepeatedEntries]:
        """Every file whose ``tags``, ``code`` or ``related`` names an entry twice.

        Defaults to none; a real store overrides this. Files that do not parse
        are :meth:`find_malformed`'s to report, and are skipped here.
        """
        return []

    def survey(self) -> StoreSurvey:
        """:meth:`scan`, :meth:`find_malformed` and :meth:`find_repeated_entries` at once.

        Defined by those three, which is the whole contract: a store overrides
        it only to answer in one pass, never to answer differently.
        """
        return StoreSurvey(
            documents=tuple(self.scan()),
            malformed=tuple(self.find_malformed()),
            repeated=tuple(self.find_repeated_entries()),
        )


class FileHistory(ABC):
    """Answers when a file first entered the repository's history.

    A port of its own for the reason :class:`CodeMatcher` is one: the answer
    comes from the *repository*, which is the store's parent, and a store with
    no repository above it has none. The composition root then supplies no
    history at all, and the caller falls through to its next tiebreak rather
    than treating every file as equally new.
    """

    @abstractmethod
    def added_at(self, path: Path) -> int | None:
        """Unix time of the earliest commit that added ``path``.

        ``path`` is relative to the history's own root, so a caller hands over
        the same repo-relative string a :class:`Document` carries rather than
        re-deriving an absolute one.

        ``None`` is *unknown* — untracked, a shallow clone, no git — never
        *new*.
        """

    @abstractmethod
    def ids_at(self, ref: str) -> dict[str, str] | None:
        """Every document id committed at ``ref``, mapped to its file path.

        ``None`` is *unknown* — an unknown ref, a shallow clone, no repository,
        no git — and never "no ids there". An empty dict is the other answer:
        the ref resolves and holds no documents.
        """


class CodeMatcher(ABC):
    """Resolves a document's ``code`` globs against a working tree.

    A port of its own rather than a method on the document store: the globs are
    written against the *repository*, which is the store's parent, and a store
    with no repository above it (the global ``~/.docir``) has nothing to resolve
    them against — the composition root then supplies no matcher at all, and the
    check that reads one is skipped rather than reporting every pattern missing.
    """

    @abstractmethod
    def matches(self, pattern: str) -> bool:
        """Whether ``pattern`` matches at least one path in the tree."""

    def matches_all(self, patterns: Iterable[str]) -> dict[str, bool]:
        """:meth:`matches` for each pattern, as one look at the tree.

        A batch is the unit an implementation may share what it learns about
        the tree across — and the longest it may keep it. The daemon holds one
        matcher for its whole life, so an answer kept past the batch is an
        answer about a tree that may no longer exist.
        """
        return {pattern: self.matches(pattern) for pattern in patterns}

    def fingerprint_all(self, patterns: Iterable[str]) -> dict[str, str | None]:
        """:meth:`fingerprint` for each pattern, as one look at the tree.

        Same batch rule as :meth:`matches_all`.
        """
        return {pattern: self.fingerprint(pattern) for pattern in patterns}

    @abstractmethod
    def fingerprint(self, pattern: str) -> str | None:
        """A digest of the files ``pattern`` matches, or ``None`` if unresolvable.

        Stamped into a document's frontmatter when a human verifies it, and
        recomputed by `check` to answer the question the review cadence cannot:
        *has the code this document governs moved since somebody last read it?*

        ``None`` is the unknown answer — the pattern matches nothing, or the
        tree refused to be read — and it is deliberately distinct from a digest
        over an empty set. Absent means unknown everywhere in this codebase, and
        a document verified against nothing must not later read as unchanged.
        """


class TagFileStore(ABC):
    """Reads and writes the canonical ``tags.yaml`` registry file."""

    @abstractmethod
    def load(self) -> list[Tag]:
        """Return every tag defined in ``tags.yaml`` (empty if absent)."""

    @abstractmethod
    def write(self, tags: list[Tag]) -> None:
        """Persist the full tag registry back to ``tags.yaml``."""
