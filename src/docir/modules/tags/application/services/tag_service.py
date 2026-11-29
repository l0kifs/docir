"""The tag-registry use cases (``docir tag ...``).

The registry is the source of truth for what tags exist. ``rename`` and a
forced ``rm`` are not just registry edits: because a tag is a classifier rather
than a link, the CLI rewrites the ``tags`` list of every referencing document
(and reindexes it) as part of the same atomic operation, so no broken keys are
left behind.
"""

from __future__ import annotations

from collections.abc import Callable

from docir.modules.tags.application.dto import TagView
from docir.modules.tags.domain.entities.tag import Tag
from docir.platform.errors import (
    TagAlreadyExistsError,
    TagInUseError,
    TagNotFoundError,
    ValidationError,
)
from docir.platform.filesystem.ports import DocumentFileStore, TagFileStore
from docir.platform.naming import TAG_KEY_PATTERN, TAG_KEY_RULE, is_valid_tag_key
from docir.platform.persistence.unit_of_work import UnitOfWork

UnitOfWorkFactory = Callable[[], UnitOfWork]

#: Tags returned by one `tag list` call when the caller does not choose.
DEFAULT_TAG_PAGE = 100


def _require_positive_limit(limit: int) -> None:
    if limit <= 0:
        raise ValidationError(f"limit must be a positive integer, got {limit}")


def _require_non_negative_offset(offset: int) -> None:
    if offset < 0:
        raise ValidationError(f"offset must be zero or greater, got {offset}")


def _require_valid_key(key: str) -> None:
    """Reject a key the vocabulary grammar does not allow (Tier 0).

    Only the write paths that *mint* a key call this. Keys already on disk are
    left alone and reported by `docir check` as a `tag-key-format` warning: a
    store written before the rule existed would otherwise stop loading, and
    quietly lowercasing someone's key is a silent rewrite of their data. The
    migration path is `tag rename Auth auth`, which is why `rename` validates
    the new key and not the old one.
    """
    if not is_valid_tag_key(key):
        raise ValidationError(
            f"invalid tag key {key!r}: use {TAG_KEY_RULE} (matching {TAG_KEY_PATTERN}). "
            "Without a format rule two agents produce `auth`, `Auth` and "
            "`authentication`, and the registry cannot tell they are one tag."
        )


class TagService:
    """Use cases for the tag registry."""

    def __init__(
        self,
        uow_factory: UnitOfWorkFactory,
        tag_file_store: TagFileStore,
        file_store: DocumentFileStore,
    ) -> None:
        # No `Clock`: nothing here stamps a date. The tag operations rewrite a
        # document's classification and deliberately leave `updated` alone, so
        # the only reason this service ever held a clock is gone with it.
        self._uow_factory = uow_factory
        self._tag_file_store = tag_file_store
        self._file_store = file_store

    def add(self, key: str, description: str) -> TagView:
        """Register a new tag (``docir tag add``)."""
        _require_valid_key(key)
        with self._uow_factory() as uow:
            if uow.tags.exists(key):
                raise TagAlreadyExistsError(f"tag {key!r} already exists")
            tag = Tag(key=key, description=description)
            uow.tags.save(tag)
            self._sync_file(uow)
            uow.commit()
        return TagView(key=tag.key, description=tag.description)

    def list_all(self, *, limit: int = DEFAULT_TAG_PAGE, offset: int = 0) -> list[TagView]:
        """One page of the registry, key-ordered (``docir tag list``).

        Paged because the registry grows with the vocabulary and this is the
        only path that reads it for display; the write paths still take it whole,
        because a rename has to rewrite every referencing document.

        A short page means the end: there is no total in the response, since it
        is a bare JSON array with nowhere to put one, and adding a wrapper would
        break every existing caller.

        Each entry carries a ``usage`` count. Without it the registry could only
        grow: nothing distinguished a tag holding the vocabulary together from
        one no document has carried since it was coined. The count is fetched
        for the page's keys only, so it costs one extra query per page rather
        than one per tag.
        """
        _require_positive_limit(limit)
        _require_non_negative_offset(offset)
        with self._uow_factory() as uow:
            tags = uow.tags.page(limit=limit, offset=offset)
            counts = uow.tags.usage_counts([tag.key for tag in tags])
            return [
                TagView(
                    key=tag.key,
                    description=tag.description,
                    usage=counts.get(tag.key, 0),
                )
                for tag in tags
            ]

    def rename(self, old: str, new: str, *, merge: bool = False) -> tuple[str, ...]:
        """Rename a tag across the registry and all documents (``docir tag rename``).

        With ``merge``, ``new`` may already exist: every document carrying
        ``old`` gets ``new`` instead, and ``old`` leaves the registry. Without
        it, renaming onto an existing key is still refused — a merge discards
        one of the two descriptions and is not what someone fixing a typo means.
        Consolidating two tags previously had no path at all: `tag rm --force`
        threw the classification away and you re-tagged by hand.

        Returns the ids of the documents rewritten, so a bulk edit says what it
        touched rather than reporting a bare success.

        Those documents keep their `updated` date. `updated` is the edit clock
        every read view shows and every reviewer sorts on, and a bulk
        administrative rewrite claiming the whole corpus was edited today is a
        lie about it. Same reasoning as `check --fix` and `delete --force`: a
        mechanical rewrite is not an edit anybody made.

        Staleness used to ride on this too — the clock fell back to `updated`,
        so bumping it here forged the review signal (issue-9ed4905e0db8). It no
        longer does: the clock reads `verified`, else `created`
        (adr-fad49eaa4648), because *any* edit forged it, not only a mechanical
        one. This rule stands on `updated`'s own meaning now.
        """
        if old == new:
            # A self-merge used to delete the tag and leave every document still
            # carrying it — manufacturing the `unknown-tag` state `check`
            # reports, and reporting success while doing it. `delete(old)` runs
            # unconditionally, and rewriting `old -> new` is a no-op when they
            # are the same string, so nothing put the registry entry back.
            raise ValidationError(f"cannot rename tag {old!r} to itself")
        # `new` only: renaming *away* from a legacy key is the migration path,
        # so validating `old` would trap the very keys this rule wants gone.
        _require_valid_key(new)
        with self._uow_factory() as uow:
            tag = uow.tags.get(old)
            if tag is None:
                raise TagNotFoundError(f"no tag {old!r}")
            target = uow.tags.get(new)
            if target is not None and not merge:
                raise TagAlreadyExistsError(
                    f"tag {new!r} already exists; pass --merge to fold {old!r} into it "
                    f"(the description of {new!r} is kept)"
                )

            # A merge keeps the surviving tag's own description: `new` is the
            # one being kept, so its wording is the one people chose for it.
            if target is None:
                uow.tags.save(Tag(key=new, description=tag.description))
            uow.tags.delete(old)

            rewritten: list[str] = []
            for document in uow.documents.all():
                if old not in document.tags:
                    continue
                # dict.fromkeys dedupes while preserving order: a document
                # carrying BOTH tags must end up with one `new`, not two.
                # Rewritten from the file, not the index row: a body edited by
                # hand and not yet re-indexed must survive a tag rename.
                on_disk = self._file_store.read(document.path) if document.path else document
                new_tags = tuple(dict.fromkeys(new if t == old else t for t in on_disk.tags))
                updated = on_disk.with_updates(tags=new_tags)
                self._file_store.write(updated)
                uow.documents.save(updated)
                # docir's own write, reporting ids rather than bodies: a caller
                # who had seen the file keeps that acknowledgement across the
                # tag change, and nobody is granted one they never had.
                uow.documents.carry_acknowledgement(
                    document.id, read=on_disk.content_hash(), written=updated.content_hash()
                )
                uow.search.index(updated)
                rewritten.append(document.id)
            self._sync_file(uow)
            uow.commit()
        return tuple(rewritten)

    def remove(self, key: str, *, force: bool = False) -> tuple[str, ...]:
        """Remove a tag (``docir tag rm``); blocked while in use unless forced.

        Returns the ids of the documents it stripped the tag from. A forced
        removal rewrites other people's files, and reporting only ``removed
        <key>`` said nothing about that — the same reason `delete --force` and
        `tag rename --merge` name what they touched.

        As with `rename`, stripping the tag does not advance the referencing
        documents' `updated` — see that docstring for why.
        """
        with self._uow_factory() as uow:
            if uow.tags.get(key) is None:
                raise TagNotFoundError(f"no tag {key!r}")
            referencing = [d for d in uow.documents.all() if key in d.tags]
            if referencing and not force:
                joined = ", ".join(sorted(d.id for d in referencing))
                raise TagInUseError(
                    f"tag {key!r} is still used by {joined} "
                    f"(use --force to strip it from those documents)"
                )
            for document in referencing:
                # From the file, as `rename` does.
                on_disk = self._file_store.read(document.path) if document.path else document
                new_tags = tuple(t for t in on_disk.tags if t != key)
                updated = on_disk.with_updates(tags=new_tags)
                self._file_store.write(updated)
                uow.documents.save(updated)
                uow.documents.carry_acknowledgement(
                    document.id, read=on_disk.content_hash(), written=updated.content_hash()
                )
                uow.search.index(updated)
            uow.tags.delete(key)
            self._sync_file(uow)
            uow.commit()
        return tuple(sorted(d.id for d in referencing))

    def _sync_file(self, uow: UnitOfWork) -> None:
        """Rewrite ``tags.yaml`` from the current registry state."""
        self._tag_file_store.write(sorted(uow.tags.all(), key=lambda t: t.key))
