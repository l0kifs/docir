"""A forced `--replace-body` is refused when the file changed since docir showed it.

The guard used to compare the file with the *index* (issue-5e61f46f19f8). The
daemon's watcher runs `reindex --changed` on every change under `docs/`, so
within a second of a hand edit the two agreed again, and `update --replace-body --force` erased the
person's paragraph with exit 0. Without the daemon the opposite went wrong: the
refusal told the caller to refetch with `docir get`, and `get` answered from the
index — the version without the edit — and changed nothing, so the refusal held
until somebody ran `reindex`.

The guard now asks about `acknowledged_hash`: the version docir last wrote, or
last returned in full through `get` (adr-895bdabdcd6f). A rebuild never advances it.

`_watcher_reindex` is the daemon's watcher, reduced to the one request it sends
(`DocsWatcher._reindex`), so these run without a daemon and still exercise the
state the daemon puts the index in.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from docir.config.settings import Settings
from docir.entry_points.dispatch import ACKNOWLEDGE_KEY, Dispatcher
from docir.platform.errors import StaleWriteError

DOC = "adr-0001"
HAND = "A paragraph somebody typed into the file."


def _path(settings: Settings) -> Path:
    return settings.docs_root / "decisions" / "adr-0001-auth-strategy.md"


def _hand_edit(settings: Settings) -> None:
    path = _path(settings)
    path.write_text(path.read_text(encoding="utf-8") + f"\n{HAND}\n", encoding="utf-8")


def _watcher_reindex(dispatcher: Dispatcher) -> None:
    """Exactly what the daemon's watcher sends after a change under `docs/`."""
    dispatcher.dispatch("reindex", {"changed_only": True})


def _replace(dispatcher: Dispatcher) -> object:
    return dispatcher.dispatch(
        "update", {"doc_id": DOC, "replace_body": "Rewritten by an agent.", "force": True}
    )


class TestTheWatcherNoLongerBlindsTheGuard:
    def test_a_hand_edit_the_watcher_reindexed_is_refused(
        self, seeded: Dispatcher, settings: Settings
    ) -> None:
        # The defect, step for step: the agent reads, a person edits, the
        # watcher catches up, the agent replaces the body it read.
        seeded.dispatch("get", {"doc_id": DOC})
        _hand_edit(settings)
        _watcher_reindex(seeded)

        with pytest.raises(StaleWriteError):
            _replace(seeded)
        assert HAND in _path(settings).read_text(encoding="utf-8")

    def test_a_full_rebuild_does_not_clear_the_refusal_either(
        self, seeded: Dispatcher, settings: Settings
    ) -> None:
        seeded.dispatch("get", {"doc_id": DOC})
        _hand_edit(settings)
        seeded.dispatch("reindex", {})

        with pytest.raises(StaleWriteError):
            _replace(seeded)

    def test_refetching_shows_the_edit_and_clears_the_refusal(
        self, seeded: Dispatcher, settings: Settings
    ) -> None:
        seeded.dispatch("get", {"doc_id": DOC})
        _hand_edit(settings)
        _watcher_reindex(seeded)
        with pytest.raises(StaleWriteError):
            _replace(seeded)

        refetched = seeded.dispatch("get", {"doc_id": DOC})
        assert HAND in refetched["body"]
        assert _replace(seeded)["body"] == "Rewritten by an agent."

    def test_a_document_never_read_since_a_write_is_refused_too(
        self, seeded: Dispatcher, settings: Settings
    ) -> None:
        # `add` is docir's own write, so it records what it wrote; the caller
        # who never ran `get` still has an acknowledgement to be checked against.
        _hand_edit(settings)
        _watcher_reindex(seeded)

        with pytest.raises(StaleWriteError):
            _replace(seeded)


class TestWithoutTheDaemon:
    def test_an_unindexed_hand_edit_is_refused(
        self, seeded: Dispatcher, settings: Settings
    ) -> None:
        seeded.dispatch("get", {"doc_id": DOC})
        _hand_edit(settings)

        with pytest.raises(StaleWriteError):
            _replace(seeded)

    def test_get_reads_the_file_so_the_refetch_the_error_asks_for_works(
        self, seeded: Dispatcher, settings: Settings
    ) -> None:
        # `get` answered from the index, so the refetch returned the version
        # without the edit and the refusal held until a `reindex`.
        _hand_edit(settings)
        with pytest.raises(StaleWriteError):
            _replace(seeded)

        refetched = seeded.dispatch("get", {"doc_id": DOC})
        assert HAND in refetched["body"]
        assert _replace(seeded)["body"] == "Rewritten by an agent."

    def test_a_batched_get_acknowledges_like_a_single_one(
        self, seeded: Dispatcher, settings: Settings
    ) -> None:
        _hand_edit(settings)
        batch = seeded.dispatch("get", {"doc_ids": [DOC, "issue-0001"]})
        assert HAND in batch["documents"][0]["body"]

        assert _replace(seeded)["body"] == "Rewritten by an agent."


class TestOnlyAWholeReadByACallerAcknowledges:
    def test_a_section_read_does_not(self, seeded: Dispatcher, settings: Settings) -> None:
        seeded.dispatch("update", {"doc_id": DOC, "append_section": ["Notes", "First note."]})
        _hand_edit(settings)
        _watcher_reindex(seeded)

        seeded.dispatch("get", {"doc_id": DOC, "section": "Notes"})
        with pytest.raises(StaleWriteError):
            _replace(seeded)

    def test_a_read_for_the_site_build_does_not(
        self, seeded: Dispatcher, settings: Settings
    ) -> None:
        _hand_edit(settings)
        _watcher_reindex(seeded)

        seeded.dispatch("get", {"doc_ids": [DOC], ACKNOWLEDGE_KEY: False})
        with pytest.raises(StaleWriteError):
            _replace(seeded)

    def test_docir_s_own_write_does(self, seeded: Dispatcher, settings: Settings) -> None:
        # The response to an update carries the whole document, hand edit and
        # all, so the caller has been shown what is now on disk.
        _hand_edit(settings)
        view = seeded.dispatch("update", {"doc_id": DOC, "set_title": "Renamed"})
        assert HAND in view["body"]

        assert _replace(seeded)["body"] == "Rewritten by an agent."


class TestAMechanicalRewriteCarriesAnAcknowledgementAndGrantsNone:
    def test_a_tag_rename_keeps_a_caller_s_read_valid(self, seeded: Dispatcher) -> None:
        seeded.dispatch("get", {"doc_id": DOC})
        seeded.dispatch("tag_rename", {"old": "api", "new": "http"})

        assert _replace(seeded)["body"] == "Rewritten by an agent."

    def test_a_tag_rename_does_not_launder_an_unseen_edit(
        self, seeded: Dispatcher, settings: Settings
    ) -> None:
        seeded.dispatch("get", {"doc_id": DOC})
        _hand_edit(settings)
        _watcher_reindex(seeded)
        seeded.dispatch("tag_rename", {"old": "api", "new": "http"})

        with pytest.raises(StaleWriteError):
            _replace(seeded)

    def test_a_forced_delete_s_edge_strip_keeps_a_caller_s_read_valid(
        self, seeded: Dispatcher
    ) -> None:
        seeded.dispatch("get", {"doc_id": "issue-0001"})
        seeded.dispatch("delete", {"doc_id": DOC, "force": True})

        view = seeded.dispatch(
            "update", {"doc_id": "issue-0001", "replace_body": "Rewritten.", "force": True}
        )
        assert view["body"] == "Rewritten."


class TestADocumentWithNoAcknowledgement:
    @staticmethod
    def _write_unindexed(settings: Settings) -> Path:
        path = settings.docs_root / "decisions" / "adr-0042-from-a-merge.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            "---\nid: adr-0042\ntitle: From a merge\ndescription: d\ntype: decision\n"
            "status: proposed\ncreated: 2026-07-07\nupdated: 2026-07-07\n---\n\nMerged body.\n",
            encoding="utf-8",
        )
        return path

    def test_an_edit_made_before_anybody_read_it_is_refused(
        self, dispatcher: Dispatcher, settings: Settings
    ) -> None:
        # New to the index through a rebuild, so nothing has been shown to
        # anybody. The watcher's re-index is what used to make this pass: the
        # old fallback compared the file with the index, which it keeps equal.
        path = self._write_unindexed(settings)
        dispatcher.dispatch("reindex", {})
        path.write_text(path.read_text(encoding="utf-8") + f"\n{HAND}\n", encoding="utf-8")
        _watcher_reindex(dispatcher)

        with pytest.raises(StaleWriteError, match="has not shown 'adr-0042'"):
            dispatcher.dispatch(
                "update", {"doc_id": "adr-0042", "replace_body": "x", "force": True}
            )
        assert HAND in path.read_text(encoding="utf-8")

    def test_reading_it_first_lets_the_replace_through(
        self, dispatcher: Dispatcher, settings: Settings
    ) -> None:
        self._write_unindexed(settings)
        dispatcher.dispatch("reindex", {})
        dispatcher.dispatch("get", {"doc_id": "adr-0042"})

        dispatcher.dispatch("update", {"doc_id": "adr-0042", "replace_body": "x", "force": True})
        assert dispatcher.dispatch("get", {"doc_id": "adr-0042"})["body"].strip() == "x"


class TestGetStillAnswersWhenTheFileCannot:
    """`get` reads the file now; where the file cannot answer, it answers as before."""

    def test_an_unparseable_file_falls_back_to_the_index_and_acknowledges_nothing(
        self, seeded: Dispatcher, settings: Settings
    ) -> None:
        path = _path(settings)
        original = path.read_text(encoding="utf-8")
        path.write_text("---\nid: [unclosed\n---\nbroken\n", encoding="utf-8")

        view = seeded.dispatch("get", {"doc_id": DOC})
        assert view["title"] == "Auth strategy"

        # Restored with a hand edit: the read of the broken file showed the
        # index's copy, so it must not have acknowledged the file.
        path.write_text(original + f"\n{HAND}\n", encoding="utf-8")
        with pytest.raises(StaleWriteError):
            _replace(seeded)

    def test_a_missing_file_falls_back_to_the_index(
        self, seeded: Dispatcher, settings: Settings
    ) -> None:
        _path(settings).unlink()
        assert seeded.dispatch("get", {"doc_id": DOC})["title"] == "Auth strategy"
