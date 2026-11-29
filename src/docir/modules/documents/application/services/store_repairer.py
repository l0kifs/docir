"""Repairing the Tier 1 damage that needs no guess.

``docir check --fix`` and nothing else. Split out of :class:`MaintenanceService`
so that deciding *what* is broken and mechanically *fixing* it stop sharing a
class — they are read against different risks, and only one of them writes.

What it will not touch is the point: a ``malformed`` file needs somebody to read
it and say what it was meant to be, and an ``unknown-type`` needs a schema
decision. A repair has nothing to read those with, so both are left for
:meth:`MaintenanceService.check` to report.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from docir.modules.documents.application.services.code_evidence import mint_baseline
from docir.modules.documents.application.services.document_saving import save_with_mentions
from docir.modules.documents.application.services.id_generator import IdGenerator
from docir.modules.documents.application.services.index_rebuilder import IndexRebuilder
from docir.modules.documents.domain.entities.document import Document
from docir.modules.documents.domain.schema import Schema
from docir.modules.documents.domain.services.store_format import (
    declared_store_format,
    required_store_format,
)
from docir.platform.filesystem.ports import CodeMatcher, DocumentFileStore, FileHistory
from docir.platform.filesystem.schema_store import YamlSchemaFileStore
from docir.platform.persistence.unit_of_work import UnitOfWork

UnitOfWorkFactory = Callable[[], UnitOfWork]


@dataclass(frozen=True, slots=True)
class RepairAction:
    """One repair that was applied, in the caller's terms."""

    # The finding kind repaired — `duplicate-id`, `repeated-entry`, `dangling`,
    # `store-format-undeclared`, `code-unwatched`. The last one is named
    # `code-baseline` rather than after its finding, and deliberately: the
    # action files evidence, where the other three undo damage, and it is what
    # *enables* `code-drifted` rather than clearing it. Renaming it to the
    # finding it now answers would say the drift had been repaired.
    kind: str
    message: str
    doc_ids: tuple[str, ...]


class StoreRepairer:
    """Applies the repairs that need no judgement, and reports what it did."""

    def __init__(
        self,
        uow_factory: UnitOfWorkFactory,
        file_store: DocumentFileStore,
        schema: Schema,
        rebuilder: IndexRebuilder,
        code_matcher: CodeMatcher | None = None,
        schema_file_store: YamlSchemaFileStore | None = None,
        history: FileHistory | None = None,
    ) -> None:
        self._uow_factory = uow_factory
        self._file_store = file_store
        self._schema = schema
        self._rebuilder = rebuilder
        # Optional at the seam for the reason it is optional everywhere else: a
        # global store has no repository above it, so there is no tree to
        # fingerprint and nothing to start watching.
        self._code_matcher = code_matcher
        # Optional on the same argument, and absent more often: a store outside
        # a repository, a shallow clone, a machine with no git.
        self._history = history
        self._schema_file_store = schema_file_store
        self._prefixes = schema.prefixes()

    def repair(self) -> list[RepairAction]:
        """Re-issue duplicate ids and drop dead edges, rebuilding around both.

        Returns only what it changed. Whether anything is *left* wrong is a
        question for the checker, and :meth:`MaintenanceService.repair` asks it.
        """
        # Repair reads the files as the source of truth, so bring the index in
        # line first: id allocation consults it to find a free number. Both
        # passes are `--changed`, because agreeing with the files is all either
        # one is for: the deletion sweep and `_restore_id_sequences` run in that
        # mode too (the id allocator sees every id on disk either way), and what
        # it skips is re-saving — and so re-embedding — documents that did not
        # move. A re-issued file's hash changes with its id, so the second pass
        # still picks up everything `_repair_duplicate_ids` rewrote.
        self._rebuilder.reindex(changed_only=True)
        actions = self._repair_duplicate_ids()
        if actions:
            self._rebuilder.reindex(changed_only=True)
        actions.extend(self._repair_repeated_entries())
        actions.extend(self._repair_dangling())
        actions.extend(self._mint_code_baselines())
        actions.extend(self._record_store_format())
        return actions

    def _record_store_format(self) -> list[RepairAction]:
        """Write the format floor the schema file's contents already need.

        The fifth repair, and the second that mends nothing here: this store
        reads perfectly on this build, and the line exists for a docir that
        predates its schema — a teammate's, or one reading this repository as a
        peer (issue-c30895cc62a3).

        It qualifies on the two tests `--fix` applies. The value needs no guess:
        it is derived from the constructs the file uses, by the same function the
        finding compares against, so there is exactly one answer. And it claims
        nothing anybody has to judge — a floor is a fact about what the file
        contains, not a preference about what it should.

        Only ever raised. A declaration *above* what the contents need is left
        alone: somebody may have written it deliberately, ahead of a change they
        are about to make, and a repair that lowers a floor takes away a
        protection to tidy a number.
        """
        if self._schema_file_store is None:
            return []
        raw = self._schema_file_store.read_raw()
        declared = declared_store_format(raw)
        required = required_store_format(raw)
        if declared >= required:
            return []
        if not self._schema_file_store.record_store_format(required):
            return []
        return [
            RepairAction(
                kind="store-format-undeclared",
                message=(
                    f"recorded `store_format: {required}` in "
                    f"{self._schema_file_store.path.name} — a docir that predates it now "
                    f"refuses this store by name instead of failing on a key"
                ),
                doc_ids=(),
            )
        ]

    def _mint_code_baselines(self) -> list[RepairAction]:
        """Start watching the globs a document declared but nothing is watching.

        The repair behind `code-unwatched`, and the one that is not repairing
        damage: a document with a ``code:`` glob and no baseline is intact,
        resolves, and reports nothing — which is exactly the problem. It was
        written by a build that minted no baseline, or declared its glob while
        the path was still absent, so the glob watches nothing until somebody
        verifies the document; in this project's own store not one of the 99
        ever had.

        It belongs here on the two tests `--fix` applies. It needs no guess —
        the tree in front of it is the only answer a baseline can have — and it
        claims nothing anybody has to judge: a baseline says *this is what the
        tree held when we started watching*, never *somebody read this*. That is
        the line `check --fix` may not cross, and the reason it still cannot
        touch ``verified_code``.

        What it cannot do is recover the drift that already happened. A document
        whose code moved last month is based on the tree as it stands now and
        reports nothing about the month it missed; the finding starts at the
        next change. Saying so is the point of returning an action per document
        rather than doing this silently — the frontmatter of every governed
        document moves, and the reader has to see that in the diff.

        Only documents that gain an entry are rewritten, so a second run is a
        no-op, and ``updated`` is left alone for the reason `_repair_dangling`
        leaves it alone: filing evidence is not a review.
        """
        if self._code_matcher is None:
            return []
        actions: list[RepairAction] = []
        with self._uow_factory() as uow:
            for document in uow.documents.all():
                if not document.code:
                    continue
                baseline = mint_baseline(self._code_matcher, document.code, document.code_baseline)
                if baseline == dict(document.code_baseline):
                    continue
                minted = sorted(set(baseline) - set(document.code_baseline))
                based = document.with_updates(code_baseline=baseline)
                self._file_store.write(based)
                save_with_mentions(uow, based, self._prefixes)
                # A repair is docir's own write and reports ids, not bodies: it
                # carries an acknowledgement across itself and grants none.
                uow.documents.carry_acknowledgement(
                    document.id, read=document.content_hash(), written=based.content_hash()
                )
                uow.search.index(based)
                actions.append(
                    RepairAction(
                        kind="code-baseline",
                        message=(
                            f"started watching {len(minted)} glob(s) on {document.id!r}: "
                            f"{', '.join(minted)} — drift is reported from now, not "
                            f"from when they were declared"
                        ),
                        doc_ids=(document.id,),
                    )
                )
            uow.commit()
        return actions

    def _repair_duplicate_ids(self) -> list[RepairAction]:
        """Re-issue every file but the established one claiming a given id.

        The established one keeps it because an existing `related` edge naming
        the id was written against *some* document and cannot say which, so the
        document more readers have already cited is the one to leave alone.

        Three keys, tried in order, and the message names which decided
        (adr-39210c34551a):

        * **When git first added the file.** The only key that actually answers
          the question — after a merge, the file that has been on the branch for
          weeks has an older add commit than the one that arrived minutes ago.
        * **``created``.** The documented intent, and it degrades exactly when it
          is needed: `created` is a `date`, so two branches cut from one base and
          merged inside a day are indistinguishable by it — which is the shape of
          nearly every real collision (GitHub #22).
        * **The filename.** Deterministic and meaningless, kept only so the
          repair always terminates. It used to decide silently whenever the dates
          tied, so the established document kept its number or lost it according
          to its title's first letter.

        `None` from the history is *unknown* and never *new*: an untracked file, a
        shallow clone, a store with no repository, a machine without git. All of
        them fall through to the next key rather than being sorted as if they had
        been added at the epoch.
        """
        by_id: dict[str, list[Document]] = {}
        for document in self._file_store.scan():
            by_id.setdefault(document.id, []).append(document)

        actions: list[RepairAction] = []
        with self._uow_factory() as uow:
            generator = IdGenerator(self._schema, uow.documents)
            for doc_id, documents in sorted(by_id.items()):
                if len(documents) < 2:
                    continue
                keeper, decided_by = self._established(documents)
                for duplicate in documents:
                    if duplicate is keeper:
                        continue
                    new_id = str(generator.next_id(duplicate.type))
                    old_path = duplicate.path
                    reissued = duplicate.with_updates(id=new_id, path=None)
                    new_path = self._file_store.write(reissued, create=True)
                    if old_path:
                        self._file_store.delete(old_path)
                    actions.append(
                        RepairAction(
                            kind="duplicate-id",
                            message=(
                                f"re-issued {doc_id!r} as {new_id!r} "
                                f"({old_path} -> {new_path}); {keeper.path} keeps the id "
                                f"({decided_by})"
                            ),
                            doc_ids=(doc_id, new_id),
                        )
                    )
            uow.commit()  # persist the counter advances the re-issue consumed
        return actions

    def _established(self, documents: list[Document]) -> tuple[Document, str]:
        """Which of the colliding files keeps the id, and what decided it.

        The reason is returned rather than logged because it is the difference
        between a repair somebody can check and a coin flip they cannot see: a
        filename tiebreak is a *statement that docir could not tell*, and the
        operator is the only one who knows whether the survivor is the document
        their readers cited.
        """
        added = {id(doc): self._added_at(doc) for doc in documents}
        known = [doc for doc in documents if added[id(doc)] is not None]
        if len({added[id(doc)] for doc in known}) > 1:
            keeper = min(known, key=lambda doc: (added[id(doc)], doc.path or ""))
            return keeper, "first added to git"
        by_created = sorted(documents, key=lambda doc: doc.created)
        if by_created[0].created != by_created[1].created:
            return by_created[0], "oldest `created`"
        keeper = min(documents, key=lambda doc: doc.path or "")
        return (
            keeper,
            "filename order — nothing else separated them; "
            "check this is the one your readers cited",
        )

    def _added_at(self, document: Document) -> int | None:
        """When git first added this document's file, if anything can say."""
        if self._history is None or not document.path:
            return None
        return self._history.added_at(Path(document.path))

    def _repair_repeated_entries(self) -> list[RepairAction]:
        """Rewrite each file that names a tag, glob or edge twice, without the repeat.

        Needs no guess: the entries are identical, and the document read from
        the file already holds each once, so writing it back makes the file say
        what every read answers. The index already agrees and is left alone, and
        so is ``updated`` — dropping a repeat is not a review. Runs after the
        duplicate-id pass, which rewrites the files it re-issues, and reads the
        file by path, so a repeat inside one of two files sharing an id is
        written back to that file and not the other.
        """
        actions: list[RepairAction] = []
        for found in self._file_store.find_repeated_entries():
            self._file_store.write(self._file_store.read(found.path))
            actions.append(
                RepairAction(
                    kind="repeated-entry",
                    message=f"dropped the repeated {found.describe()} from {found.path}",
                    doc_ids=(found.doc_id,),
                )
            )
        return actions

    def _repair_dangling(self) -> list[RepairAction]:
        """Drop `related` edges whose target does not exist."""
        actions: list[RepairAction] = []
        with self._uow_factory() as uow:
            documents = uow.documents.all()
            existing = {document.id for document in documents}
            for document in documents:
                kept = tuple(ref for ref in document.related if ref.target in existing)
                if len(kept) == len(document.related):
                    continue
                dropped = tuple(
                    ref.target for ref in document.related if ref.target not in existing
                )
                # `updated` is deliberately left alone: staleness measures when
                # somebody last vouched for the content, and dropping a broken
                # link is not that. Bumping it would launder the review clock.
                repaired = document.with_updates(related=kept)
                self._file_store.write(repaired)
                save_with_mentions(uow, repaired, self._prefixes)
                uow.documents.carry_acknowledgement(
                    document.id, read=document.content_hash(), written=repaired.content_hash()
                )
                uow.search.index(repaired)
                actions.append(
                    RepairAction(
                        kind="dangling",
                        message=(
                            f"dropped {len(dropped)} dead edge(s) from {document.id!r}: "
                            f"{', '.join(dropped)}"
                        ),
                        doc_ids=(document.id, *dropped),
                    )
                )
            uow.commit()
        return actions
