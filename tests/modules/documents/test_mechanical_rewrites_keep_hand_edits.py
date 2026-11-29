"""A mechanical rewrite starts from the file, so an unindexed hand edit survives it.

`archive`, `unarchive`, `tag rename`, `tag rm --force` and the edge strip of
`delete --force` each rewrite a document's file. They built that rewrite from
the *index* row, so a body edited by hand and not yet re-indexed — the state of
any store with no daemon watching `docs/` — was written over with the copy the
index remembered, exit 0. `update` already started from the file; these now do
too.

The `settings` fixture runs without a daemon, so nothing re-indexes the hand
edit behind the test's back: the index is stale exactly as it is in CI or
under `--no-daemon`.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from docir.config.settings import Settings
from docir.entry_points.dispatch import Dispatcher
from docir.platform.errors import StaleWriteError

HAND = "A paragraph somebody typed into the file."


def _file(settings: Settings, doc_id: str) -> Path:
    (path,) = settings.docs_root.rglob(f"{doc_id}-*.md")
    return path


def _hand_edit(settings: Settings, doc_id: str) -> None:
    path = _file(settings, doc_id)
    path.write_text(path.read_text(encoding="utf-8") + f"\n{HAND}\n", encoding="utf-8")


def _kept(settings: Settings, doc_id: str) -> bool:
    return HAND in _file(settings, doc_id).read_text(encoding="utf-8")


class TestAnUnindexedHandEditSurvives:
    def test_archive(self, seeded: Dispatcher, settings: Settings) -> None:
        _hand_edit(settings, "adr-0001")
        seeded.dispatch("archive", {"doc_id": "adr-0001"})
        assert _kept(settings, "adr-0001")

    def test_unarchive(self, seeded: Dispatcher, settings: Settings) -> None:
        seeded.dispatch("archive", {"doc_id": "adr-0001"})
        _hand_edit(settings, "adr-0001")
        seeded.dispatch("unarchive", {"doc_id": "adr-0001"})
        assert _kept(settings, "adr-0001")

    def test_tag_rename(self, seeded: Dispatcher, settings: Settings) -> None:
        _hand_edit(settings, "adr-0001")
        result = seeded.dispatch("tag_rename", {"old": "api", "new": "http"})
        assert result == {"renamed": ["api", "http"], "documents": ["adr-0001"]}
        assert _kept(settings, "adr-0001")

    def test_tag_remove_forced(self, seeded: Dispatcher, settings: Settings) -> None:
        _hand_edit(settings, "adr-0001")
        seeded.dispatch("tag_remove", {"key": "api", "force": True})
        assert _kept(settings, "adr-0001")

    def test_the_edge_strip_of_a_forced_delete(
        self, seeded: Dispatcher, settings: Settings
    ) -> None:
        # issue-0001 links adr-0001; deleting adr-0001 rewrites issue-0001.
        _hand_edit(settings, "issue-0001")
        result = seeded.dispatch("delete", {"doc_id": "adr-0001", "force": True})
        assert result == {"deleted": "adr-0001", "unlinked": ["issue-0001"]}
        assert _kept(settings, "issue-0001")
        assert "adr-0001" not in _file(settings, "issue-0001").read_text(encoding="utf-8")


class TestTheRewriteGrantsNoAcknowledgementOfTheEdit:
    def test_a_replace_after_the_strip_is_still_refused(
        self, seeded: Dispatcher, settings: Settings
    ) -> None:
        # The caller read issue-0001 before the hand edit. The strip rewrote a
        # version the caller never saw, so it must not carry the caller's
        # acknowledgement onto it.
        seeded.dispatch("get", {"doc_id": "issue-0001"})
        _hand_edit(settings, "issue-0001")
        seeded.dispatch("delete", {"doc_id": "adr-0001", "force": True})

        with pytest.raises(StaleWriteError):
            seeded.dispatch(
                "update",
                {"doc_id": "issue-0001", "replace_body": "Rewritten.", "force": True},
            )
        assert _kept(settings, "issue-0001")
