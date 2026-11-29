---
paths:
  - "src/docir/modules/documents/application/services/document_service.py"
  - "src/docir/modules/documents/application/services/id_generator.py"
  - "src/docir/modules/documents/domain/entities/document.py"
  - "src/docir/modules/documents/domain/value_objects/identifiers.py"
  - "src/docir/platform/filesystem/markdown_store.py"
  - "src/docir/modules/tags/**"
---

# The document write path

The CLI is the only write path, so every rule these paths break is one nothing else can catch.

- **Ids are allocated from the DB counter (`id_sequences`), never by scanning files** — that is what
  keeps parallel agents from minting the same id. The claim only holds because the counter is
  bumped by **one atomic upsert** (`INSERT … ON CONFLICT DO UPDATE … RETURNING`, raw SQL in
  `repositories.next_number`): a read-modify-write in Python let concurrent `--no-daemon` processes
  all read the same value and return it, so N parallel adds minted one id N times. The daemon hid
  this by serializing requests, so it only ever reproduced in the mode tests and CI use. Keep the
  allocation a single statement. The counter is
  **derived state and `reindex` must restore it**: `_restore_id_sequences` raises each prefix to
  `max(numeric suffix on disk) + 1`, monotonically. Without that, a fresh clone (the index is
  gitignored) re-minted a live id on the next `add`, and the older document — still on disk — fell
  out of every read path. Two backstops guard the same invariant: `IdGenerator` skips a candidate
  already indexed, and a create refuses to write when a file already claims the id
  (`DuplicateDocumentIdError`, keyed on the id rather than the path, since the filename carries the
  title slug). `tests/modules/documents/test_merge_safety.py` pins all three. Conversely, `docir
  check`'s duplicate-id detection
  scans the *files* directly (`MaintenanceService._find_duplicate_ids`), because two files sharing an
  id are invisible in the index (it dedupes by primary key). That scan is the merge-into-`main`
  guard; `docir check --strict` exits 1 for CI.

- **A create whose commit fails takes its file back (issue-d75df898a99a).** `add` writes the
  file before the index commit, so a commit that fails — a readonly or deleted index, a
  locked one — left a document the caller was told does not exist, and the next rebuild
  indexed it: retrying the same `add` then made two. `DocumentService.add` deletes the file it
  just wrote on any exception between the write and the commit, so a refused create leaves
  nothing a `reindex` can find. Only the create: an edit rewrites a file that already existed,
  and putting the old bytes back is a different, riskier operation.

- **The stale-write guard covers `--replace-body` only, and that is the rule, not an
  oversight.** `update` computes `disk_diverged` and consults it in one branch. Every edit is
  applied to the document *as it is on disk*, so a metadata patch or a section edit
  **composes** with an out-of-band change and cannot destroy it; `--replace-body` is the only
  mode that discards the on-disk body, so it is the only one where divergence means data
  loss. Extending the guard would fail writes that lose nothing — `--set-title` refusing
  because someone fixed a typo by hand. Pinned by `TestDiskDivergenceScoping`.
  The variable is `disk_diverged`, not `stale` — in this codebase `stale` means a document
  past its review cadence, a different concept on a different clock.
  **What it compares the file against is `acknowledged_hash`, never the index
  (adr-895bdabdcd6f).** The index is what the daemon's watcher keeps catching up: it runs
  `reindex --changed` within a second of a hand edit, so a guard comparing file and index
  never fired with the daemon up, and a forced replace erased the edit with exit 0
  (issue-5e61f46f19f8). `acknowledged_hash` is the version docir last **wrote** (`add`,
  `update`, `archive`, `unarchive` — their reply carries the whole document) or last
  **returned in full** (`get`, single or batched — which therefore reads the *file*: from the
  index, the refetch the refusal asks for showed the version without the edit and the refusal
  never cleared without a `reindex`). Five things are load-bearing. `save` never writes it,
  so a rebuild or the watcher cannot advance it and a rebuild keeps it for every surviving id.
  The mechanical rewrites (`tag rename`/`rm --force`, `delete --force`'s edge strip,
  `check --fix`, and `archive`/`unarchive`) start from the **file**, never the index row —
  built from the row, they wrote an unindexed hand edit over with the remembered copy — and
  the first group **carry** it — `carry_acknowledgement` moves it only if it stood at the
  version they rewrote — because their reply names ids, not bodies: they keep a caller's read
  valid and grant none. `get --section` and `docir build` (`acknowledge: false`) do not
  acknowledge: nobody saw the whole body. A peer's reader is built with
  `acknowledge_reads=False` (adr-fb938175f72a). And a document with **none** — new to the
  index, or after the index was deleted — is refused a whole-body replace until it is read.
  Falling back to the file-versus-index comparison there was blind for the same reason the
  old guard was: a hand edit made before anybody read it, which the watcher re-indexed, was
  erased with exit 0.
  It is still not optimistic concurrency control: the record is per document, not per
  caller, so another agent's read licenses yours; the daemon serializes requests, and
  `--no-daemon` parallel writers keep a small unguarded window.
  **The guard is only honest while the file and the index can agree**, which is why
  `Document.__post_init__` drops a repeated tag, glob or identical edge (issue-413546da5db7).
  The index stores each as a set; a file repeating one hashed differently from its own index
  copy, so `--replace-body` refused it as diverged for good — refetching re-read the same
  disagreement — and a repeated tag failed the tag index's primary key on every `reindex`.
  Two kinds to one target are not a repeat and stay; which one was meant is a judgement.

- **Only a content edit may move `updated`.** The reason is no longer staleness: since
  adr-fad49eaa4648 the review clock does not read `updated` at all, and the rule stands on its
  own ground — `updated` is the edit clock every read view shows, so a mechanical rewrite
  claiming the corpus was edited today is a lie about that one. Three write paths rewrite
  documents without touching it: `check --fix`, `delete --force`, and `tag rename` /
  `tag rm --force`. `TagService` therefore has **no `Clock`** — it was injected only to stamp
  the date it must not stamp. Adding a fourth mechanical rewrite? It does not set `updated`.
  What the review clock does read is in `.claude/rules/staleness.md`.

- **A content edit withdraws a standing verification (adr-f4e6ade4afd0).** Same predicate as
  the re-embed (`content_changed`), same transaction: `verified` is erased and `revoked`
  stamped. `--verified` passed with the edit outranks it, and also records
  `verified_content` — the digest of what it covered, taken from the document the write
  produces, never from `base`. `--clear-verified` is the sibling write and not the same one:
  it erases the stamp and leaves *no* `revoked`. A document carrying no verification is left
  alone, and asking to withdraw one it does not have is refused. The argument, and the clock
  both feed, is in `.claude/rules/staleness.md`.

- **A forced delete compensates for the edges it breaks.** `delete --force` strips the edge
  from every referencing document in the same transaction and returns their ids (the CLI
  prints "unlinked from ..."), so it cannot leave a dangling reference — the pattern
  `tag rm --force` already used for tags. It deliberately does **not** advance those
  documents' `updated` — the same rule `check --fix` and the tag paths follow, because a link
  removed from underneath you is not a re-verification.
  Consequence for tests: `delete --force` can no longer manufacture a dangling
  edge, so the `drop_file_of` fixture builds one the way it really arises — remove the
  target's file as a merge would, then `reindex`.
  **What `--force` does not override is which document is meant (adr-3cfa867c8537).**
  An id more than one *file* claims is refused before the unit of work opens, flags
  included, naming the files. Everything in `delete` reads the index, which holds one row
  per id — the last file in sorted path order, since `reindex` upserts as it walks — so the
  command acted on a file nobody chose, stripped the edge from documents citing the file it
  was **not** deleting, and left the survivor with no index row: invisible to every read
  while `check --strict` exited 0, because the duplicate scan then found one file
  (GitHub #27). Prevention is the whole fix: `related: []` is a valid state afterwards and
  the index half heals on the next `reindex`, so nothing can find the damage after the
  fact. The claimants are counted from `scan()`, not the index, which cannot answer the
  question — the second claimant is exactly what it discarded.

- **`update --type` retypes a document, and every rule about it is load-bearing
  (adr-f8cce745d0d5).** **The id is never re-minted**, prefix included: it is the corpus's
  only address, spelled out in every `related` edge pointing at the document, so a prefix
  records which type *minted* an id and never which type owns it now. Status is validated
  for **membership in the target type**, not as a transition (the type being left has no
  transition graph reaching a different type's), and a status the new type does not declare
  is **refused, not reset** — falling back to `default_status` rewrites every `accepted` in a
  corpus to `draft` and reports success. The existing edges are re-validated against the new
  type even when the call does not supply them, since `allowed_relations` belongs to the
  *source* type and this write persists them. The file moves (`DocumentFileStore.relocate`)
  keeping its **filename** — a retype is not a retitle — and the vacated directory is pruned,
  because `ls docs/` is how a person reads which types a store uses. It is **not** a content
  change: `type` is in `content_hash` but not `embedding_text`, so a corpus-wide rename must
  not queue every document for re-embedding (pinned in `test_embedding_triggers.py`, where
  the recording scheduler makes the decision observable — the inline scheduler drains before
  anything can see it, so an assertion through `embed_flush` passes either way).
  **The source type is never looked up, and that is what keeps the two halves from
  deadlocking**: declaring the replacement type is impossible while the old one holds the
  prefix, and disabling the old one first strands the corpus on an unknown type, so a retype
  that required a known source type would leave hand-editing as the only way through.
