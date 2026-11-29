---
code:
- src/docir/modules/tags/application/services/tag_service.py
code_baseline:
  src/docir/modules/tags/application/services/tag_service.py: 2b7baa6f57b3
created: '2026-11-29'
description: Mechanical rewrites built the file from the index row, so a hand edit
  nothing had re-indexed was silently overwritten.
id: issue-43be097cae13
owner: maintainer
related:
- issue-5e61f46f19f8
status: resolved
tags:
- integrity
title: Archive, tag rename and forced delete wrote the index's copy over an unindexed
  hand edit
type: issue
updated: '2026-11-29'
---

## What is wrong

`archive`, `unarchive`, `tag rename`, `tag rm --force` and the edge strip of
`delete --force` each rewrite a document's file, and they built that rewrite from the
index row instead of the file. A body edited by hand and not yet re-indexed (any store
with no daemon watching `docs/`: CI, `--no-daemon`, a daemon not yet started) was written
over with the copy the index remembered, and the command exited 0.

## How it showed

Found while fixing issue-5e61f46f19f8: those commands wrote `document.with_updates(...)`
where `document` came from `uow.documents.get`. `update` already started from the file.

## The fix

Each of them now reads the file and applies its change to that. The mechanical rewrites
carry an acknowledgement only from the version they actually rewrote, so a caller who read
the document before the hand edit is still refused a later `--replace-body`. Pinned by
`tests/modules/documents/test_mechanical_rewrites_keep_hand_edits.py`.
