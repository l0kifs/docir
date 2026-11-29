"""Integration tests for the document use cases through the full stack.

Each test drives the real dispatcher (application services + SQLAlchemy index +
filesystem store + inline embedder), so every layer is exercised together.
"""

from __future__ import annotations

from datetime import date

import pytest

from conftest import FixedClock
from docir.config.settings import Settings
from docir.entry_points.dispatch import Dispatcher
from docir.platform.errors import (
    DanglingReferenceError,
    DocumentNotFoundError,
    InvalidStatusError,
    InvalidStatusTransitionError,
    StaleWriteError,
    UnknownRelatedError,
    UnknownRelationKindError,
    UnknownTagError,
    ValidationError,
)

FIXED_DATE = date(2026, 7, 7)


class TestAdd:
    def test_add_creates_document_and_file(
        self, dispatcher: Dispatcher, settings: Settings
    ) -> None:
        dispatcher.dispatch("tag_add", {"key": "auth", "description": "Auth."})
        view = dispatcher.dispatch(
            "add",
            {
                "type": "decision",
                "title": "Auth strategy",
                "description": "Auth approach.",
                "tags": ["auth"],
                "body": "Body.",
            },
        )
        assert view["id"] == "adr-0001"
        assert view["status"] == "proposed"
        assert view["created"] == FIXED_DATE.isoformat()
        assert view["created"] == view["updated"]
        assert (settings.docs_root / view["path"]).exists()

    def test_ids_increment(self, dispatcher: Dispatcher) -> None:
        first = dispatcher.dispatch("add", {"type": "decision", "title": "A", "description": "d"})
        second = dispatcher.dispatch("add", {"type": "decision", "title": "B", "description": "d"})
        assert first["id"] == "adr-0001"
        assert second["id"] == "adr-0002"

    def test_unknown_tag_rejected(self, dispatcher: Dispatcher) -> None:
        with pytest.raises(UnknownTagError):
            dispatcher.dispatch(
                "add",
                {"type": "decision", "title": "T", "description": "d", "tags": ["ghost"]},
            )

    def test_unknown_related_rejected(self, dispatcher: Dispatcher) -> None:
        with pytest.raises(UnknownRelatedError):
            dispatcher.dispatch(
                "add",
                {
                    "type": "decision",
                    "title": "T",
                    "description": "d",
                    "related": ["adr-9999"],
                },
            )


class TestGet:
    def test_get_returns_document(self, seeded: Dispatcher) -> None:
        assert seeded.dispatch("get", {"doc_id": "adr-0001"})["title"] == "Auth strategy"

    def test_get_missing_raises(self, dispatcher: Dispatcher) -> None:
        with pytest.raises(DocumentNotFoundError):
            dispatcher.dispatch("get", {"doc_id": "adr-0404"})


class TestUpdate:
    def test_status_transition(self, seeded: Dispatcher) -> None:
        view = seeded.dispatch("update", {"doc_id": "issue-0001", "status": "resolved"})
        assert view["status"] == "resolved"

    def test_invalid_transition_rejected(self, seeded: Dispatcher) -> None:
        seeded.dispatch("update", {"doc_id": "issue-0001", "status": "resolved"})
        with pytest.raises(InvalidStatusTransitionError):
            seeded.dispatch("update", {"doc_id": "issue-0001", "status": "open"})

    def test_override_reports_the_rule_it_broke(self, seeded: Dispatcher) -> None:
        """Guards issue-0783d236d565: a forced transition is no longer silent.

        The escape hatch stays — a document stranded by a schema change needs
        one — but it used to leave a document indistinguishable from one that
        transitioned legally. The operator is now told, at the moment they
        bypass it, which rule they bypassed and what the legal moves were.

        Deliberately not written to the file: docir has no actors (adr-90e994d931cc), so
        "who overrode this" has no answer worth storing, and git already records
        the status change itself.
        """
        view = seeded.dispatch(
            "update",
            {"doc_id": "adr-0001", "status": "superseded", "allow_transition_override": True},
        )
        assert view["status"] == "superseded"
        assert "'proposed' -> 'superseded'" in view["forced_transition"]
        assert "accepted" in view["forced_transition"]  # names the legal moves

    def test_override_on_a_legal_transition_is_not_an_override(self, seeded: Dispatcher) -> None:
        # Passing the flag when nothing needed forcing must not cry wolf.
        view = seeded.dispatch(
            "update",
            {"doc_id": "adr-0001", "status": "accepted", "allow_transition_override": True},
        )
        assert view["forced_transition"] is None

    def test_a_normal_update_reports_no_forced_transition(self, seeded: Dispatcher) -> None:
        view = seeded.dispatch("update", {"doc_id": "adr-0001", "set_title": "Renamed"})
        assert view["forced_transition"] is None

    def test_override_still_refuses_an_undeclared_status(self, seeded: Dispatcher) -> None:
        # --override is narrower than it sounds: it permits an illegal *jump*
        # between declared statuses, never a status the type does not have.
        with pytest.raises(InvalidStatusError):
            seeded.dispatch(
                "update",
                {"doc_id": "adr-0001", "status": "invented", "allow_transition_override": True},
            )

    def test_transition_override_allowed(self, seeded: Dispatcher) -> None:
        seeded.dispatch("update", {"doc_id": "issue-0001", "status": "resolved"})
        view = seeded.dispatch(
            "update",
            {"doc_id": "issue-0001", "status": "open", "allow_transition_override": True},
        )
        assert view["status"] == "open"

    def test_append_section(self, seeded: Dispatcher) -> None:
        view = seeded.dispatch(
            "update",
            {"doc_id": "issue-0001", "append_section": ["Resolution", "Fixed"]},
        )
        assert "## Resolution" in view["body"]
        assert view["updated"] == FIXED_DATE.isoformat()

    def test_replace_section(self, seeded: Dispatcher) -> None:
        seeded.dispatch("update", {"doc_id": "adr-0001", "append_section": ["Context", "old text"]})
        view = seeded.dispatch(
            "update", {"doc_id": "adr-0001", "replace_section": ["Context", "new text"]}
        )
        assert "new text" in view["body"] and "old text" not in view["body"]

    def test_replace_body_requires_force(self, seeded: Dispatcher) -> None:
        with pytest.raises(ValidationError):
            seeded.dispatch("update", {"doc_id": "adr-0001", "replace_body": "x"})

    def test_replace_body_with_force(self, seeded: Dispatcher) -> None:
        view = seeded.dispatch(
            "update", {"doc_id": "adr-0001", "replace_body": "brand new", "force": True}
        )
        assert view["body"] == "brand new"

    def test_two_body_modes_rejected(self, seeded: Dispatcher) -> None:
        with pytest.raises(ValidationError):
            seeded.dispatch(
                "update",
                {
                    "doc_id": "adr-0001",
                    "append_section": ["A", "x"],
                    "replace_section": ["B", "y"],
                },
            )

    def test_stale_full_body_replace_rejected(self, seeded: Dispatcher, settings: Settings) -> None:
        # Simulate an out-of-band edit to the file after it was indexed.
        path = settings.docs_root / "decisions" / "adr-0001-auth-strategy.md"
        path.write_text(path.read_text() + "\n\nhand edit\n", encoding="utf-8")
        with pytest.raises(StaleWriteError):
            seeded.dispatch("update", {"doc_id": "adr-0001", "replace_body": "x", "force": True})

    def test_no_changes_returns_current(self, seeded: Dispatcher) -> None:
        view = seeded.dispatch("update", {"doc_id": "adr-0001"})
        assert view["id"] == "adr-0001"

    def test_set_tags_and_related(self, seeded: Dispatcher) -> None:
        view = seeded.dispatch(
            "update", {"doc_id": "adr-0001", "set_tags": ["api"], "set_related": []}
        )
        assert list(view["tags"]) == ["api"]
        assert list(view["related"]) == []

    def test_set_owner_and_mark_verified(self, seeded: Dispatcher) -> None:
        view = seeded.dispatch(
            "update", {"doc_id": "adr-0001", "set_owner": "platform-team", "mark_verified": True}
        )
        assert view["owner"] == "platform-team"
        assert view["verified"] == FIXED_DATE.isoformat()


class TestMissingIdNamesAnEmptyIndex:
    """A miss on an unbuilt index says so, instead of denying the document.

    The index is derived and gitignored, so a fresh clone and every new `git
    worktree` start without one and nothing on the read or write path builds it.
    `no document with id 'adr-0001'` is then a false statement about the corpus,
    and it sends the reader at the deletion that never happened: the reporter of
    issue-e5a0cb196607 lost a document amendment because an automated workflow
    read it as "the document is gone" (github issue #7).

    `check` and `doctor` have named this condition since 0.20.0 and neither runs
    on the path that hits it, which is why the message has to carry it.
    """

    @staticmethod
    def _write_an_unindexed_document(settings: Settings) -> None:
        """A committed document that no index knows about.

        Written to disk rather than through the CLI, because the CLI indexes
        what it writes. This is what a checkout is: the files present, the
        projection of them never built.
        """
        directory = settings.docs_root / "decisions"
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "adr-0001-live.md").write_text(
            "---\nid: adr-0001\ntitle: Live\ndescription: d\ntype: decision\n"
            "status: proposed\ncreated: '2026-07-07'\nupdated: '2026-07-07'\n"
            "tags: []\nrelated: []\n---\n\nbody\n",
            encoding="utf-8",
        )

    def test_update_names_the_index_and_the_command_that_fixes_it(
        self, dispatcher: Dispatcher, settings: Settings
    ) -> None:
        self._write_an_unindexed_document(settings)
        with pytest.raises(DocumentNotFoundError) as raised:
            dispatcher.dispatch("update", {"doc_id": "adr-0001", "append_section": ["Notes", "x"]})
        message = str(raised.value)
        assert "no document with id 'adr-0001'" in message, "the miss is still stated"
        assert "the index holds nothing" in message, "and now so is the reason"
        assert "docir reindex" in message, "an error names the move"

    def test_get_names_it_too(self, dispatcher: Dispatcher, settings: Settings) -> None:
        """The read path reaches the same helper through `_require`, so the
        first command an agent runs after the failed write agrees with it."""
        self._write_an_unindexed_document(settings)
        with pytest.raises(DocumentNotFoundError, match="docir reindex"):
            dispatcher.dispatch("get", {"doc_id": "adr-0001"})

    def test_a_document_that_really_is_gone_still_reads_as_gone(
        self, dispatcher: Dispatcher
    ) -> None:
        """The discrimination, which is the whole point: an index holding
        documents answers a miss with the miss, and sends nobody to `reindex`
        over a typo."""
        dispatcher.dispatch("add", {"type": "decision", "title": "A", "description": "d"})
        with pytest.raises(DocumentNotFoundError) as raised:
            dispatcher.dispatch("get", {"doc_id": "adr-0404"})
        message = str(raised.value)
        assert message == "no document with id 'adr-0404'"

    def test_an_empty_store_says_nothing_about_reindexing(self, dispatcher: Dispatcher) -> None:
        """A freshly initialised store has no files either, so the counts agree
        at zero — the same case `check` stays silent for."""
        with pytest.raises(DocumentNotFoundError) as raised:
            dispatcher.dispatch("get", {"doc_id": "adr-0001"})
        assert "docir reindex" not in str(raised.value)

    def test_the_write_lands_once_the_index_is_built(
        self, dispatcher: Dispatcher, settings: Settings
    ) -> None:
        """The recovery the message names, run end to end — one `reindex` is the
        whole difference between the amendment being refused and applied."""
        self._write_an_unindexed_document(settings)
        dispatcher.dispatch("reindex", {})
        view = dispatcher.dispatch(
            "update", {"doc_id": "adr-0001", "append_section": ["Notes", "x"]}
        )
        assert "## Notes" in view["body"]


class TestMissingIdNamesAnUnparseableClaimant:
    """A miss on an id whose file does not parse says so (issue-1ccfda8b9c1e).

    `reindex` skips a file it cannot parse, so the index has no row for it and
    every read treats it as absent — by design. The miss used to be worded like
    an id that never existed, and the natural next step for a reader holding
    the id from a commit is `docir add`: a second document beside the broken
    one. The message names the file, the parse problem and the fix instead,
    with the same exception, exit code and `no document with id` prefix.
    """

    PATH = "decisions/adr-0001-auth-strategy.md"

    @classmethod
    def _break(cls, settings: Settings, dispatcher: Dispatcher) -> None:
        """The hand edit from the report — an unclosed quote — then the reindex
        that drops the document from the index."""
        path = settings.docs_root / cls.PATH
        text = path.read_text(encoding="utf-8")
        path.write_text(text.replace("title: Auth strategy", 'title: "Auth strategy'), "utf-8")
        assert dispatcher.dispatch("reindex", {})["documents_skipped"] == 1

    def _assert_names_the_claimant(self, message: str) -> None:
        assert message.startswith("no document with id 'adr-0001'"), "the miss is still stated"
        assert f"docs/{self.PATH} claims that id but does not parse" in message
        assert "while scanning a quoted scalar at line" in message, "the problem, located"
        assert "<unicode string>" not in message, "PyYAML's stream name is noise"
        assert "docir reindex" in message and "docir check" in message, "and the fix"
        assert "\n" not in message, "one line, so the batch `missing` entry stays one"

    @pytest.mark.parametrize(
        ("command", "payload"),
        [
            ("get", {"doc_id": "adr-0001"}),
            ("get", {"doc_id": "adr-0001", "section": "Context"}),
            ("update", {"doc_id": "adr-0001", "set_description": "x"}),
            ("archive", {"doc_id": "adr-0001"}),
            ("unarchive", {"doc_id": "adr-0001"}),
            ("delete", {"doc_id": "adr-0001", "force": True}),
        ],
    )
    def test_every_by_id_command_names_the_file(
        self, seeded: Dispatcher, settings: Settings, command: str, payload: dict[str, object]
    ) -> None:
        self._break(settings, seeded)
        with pytest.raises(DocumentNotFoundError) as raised:
            seeded.dispatch(command, payload)
        self._assert_names_the_claimant(str(raised.value))

    def test_the_batch_read_carries_it_in_missing(
        self, seeded: Dispatcher, settings: Settings
    ) -> None:
        """Which entry carries it, not just that one does: the id nothing claims
        beside it keeps the bare miss, and the document that parses still reads."""
        self._break(settings, seeded)
        batch = seeded.dispatch("get", {"doc_ids": ["adr-0001", "adr-0404", "issue-0001"]})
        assert [view["id"] for view in batch["documents"]] == ["issue-0001"]
        by_ref = {entry["ref"]: entry["error"] for entry in batch["missing"]}
        assert sorted(by_ref) == ["adr-0001", "adr-0404"]
        self._assert_names_the_claimant(by_ref["adr-0001"])
        assert by_ref["adr-0404"] == "no document with id 'adr-0404'"

    def test_the_only_file_in_the_store_is_named_not_the_empty_index(
        self, dispatcher: Dispatcher, settings: Settings
    ) -> None:
        """With one file, skipping it empties the index, and the empty-index
        branch sent the reader to `docir reindex` — which skips it again."""
        dispatcher.dispatch(
            "add", {"type": "decision", "title": "Auth strategy", "description": "d"}
        )
        self._break(settings, dispatcher)
        with pytest.raises(DocumentNotFoundError) as raised:
            dispatcher.dispatch("get", {"doc_id": "adr-0001"})
        self._assert_names_the_claimant(str(raised.value))
        assert "the index holds nothing" not in str(raised.value)

    def test_the_repair_the_message_names_brings_it_back(
        self, seeded: Dispatcher, settings: Settings
    ) -> None:
        self._break(settings, seeded)
        path = settings.docs_root / self.PATH
        path.write_text(
            path.read_text("utf-8").replace('title: "Auth strategy', "title: Auth strategy"),
            "utf-8",
        )
        seeded.dispatch("reindex", {})
        assert seeded.dispatch("get", {"doc_id": "adr-0001"})["title"] == "Auth strategy"


class TestDiskDivergenceScoping:
    """Only `--replace-body` is blocked when the file diverged (states issue-be95d3e242a3).

    The guard was applied to one of five edit modes and nothing recorded why,
    so it read as an oversight. It is not. Every edit is applied to the document
    *as it is on disk*, so a metadata patch or a section edit composes with an
    out-of-band change and cannot destroy it. `--replace-body` is the one mode
    that discards the on-disk body, so it is the one mode where divergence means
    data loss. Extending the guard would fail writes that lose nothing.

    These tests state that rule so it cannot be "tidied up" into consistency.
    """

    @staticmethod
    def _hand_edit(settings: Settings) -> None:
        path = settings.docs_root / "decisions" / "adr-0001-auth-strategy.md"
        path.write_text(path.read_text() + "\nHAND WRITTEN.\n", encoding="utf-8")

    def test_metadata_patch_succeeds_and_keeps_the_hand_edit(
        self, seeded: Dispatcher, settings: Settings
    ) -> None:
        self._hand_edit(settings)
        view = seeded.dispatch("update", {"doc_id": "adr-0001", "set_title": "Renamed"})
        assert view["title"] == "Renamed"
        assert "HAND WRITTEN." in view["body"]

    def test_append_section_succeeds_and_keeps_the_hand_edit(
        self, seeded: Dispatcher, settings: Settings
    ) -> None:
        self._hand_edit(settings)
        view = seeded.dispatch(
            "update", {"doc_id": "adr-0001", "append_section": ["Resolution", "Fixed"]}
        )
        assert "HAND WRITTEN." in view["body"]
        assert "## Resolution" in view["body"]

    def test_replace_body_is_the_only_mode_that_refuses(
        self, seeded: Dispatcher, settings: Settings
    ) -> None:
        self._hand_edit(settings)
        with pytest.raises(StaleWriteError):
            seeded.dispatch(
                "update", {"doc_id": "adr-0001", "replace_body": "wiped", "force": True}
            )


class TestTypedEdges:
    def test_typed_edge_round_trips(self, seeded: Dispatcher) -> None:
        view = seeded.dispatch(
            "add",
            {
                "type": "decision",
                "title": "Successor",
                "description": "d",
                "related": ["adr-0001:supersedes"],
            },
        )
        assert list(view["related"]) == [{"target": "adr-0001", "kind": "supersedes"}]

    def test_bare_id_defaults_to_relates_to(self, seeded: Dispatcher) -> None:
        view = seeded.dispatch(
            "add",
            {"type": "decision", "title": "Linked", "description": "d", "related": ["adr-0001"]},
        )
        assert view["related"][0]["kind"] == "relates_to"

    def test_frontmatter_accepts_target_as_well_as_to(
        self, seeded: Dispatcher, settings: Settings
    ) -> None:
        """Guards issue-8d5b5b45e2fc: the file says `to`, the JSON says `target`.

        An agent that reads a result and then hand-writes frontmatter reaches
        for the key it just saw. `to` stays canonical on write so files do not
        churn; both are accepted on read.
        """
        path = settings.docs_root / "issues" / "issue-0001-token-refresh-bug.md"
        path.write_text(
            path.read_text(encoding="utf-8").replace(
                "related:\n- adr-0001", "related:\n- target: adr-0001\n  kind: supersedes"
            ),
            encoding="utf-8",
        )
        seeded.dispatch("reindex", {})
        related = seeded.dispatch("get", {"doc_id": "issue-0001"})["related"]
        assert list(related) == [{"target": "adr-0001", "kind": "supersedes"}]

    def test_a_document_cannot_relate_to_itself(self, seeded: Dispatcher) -> None:
        """Guards issue-2ebfc018f29a: the write path manufactured a `cycle` finding.

        `--set-related <self>` was accepted, and `docir check` then reported a
        one-node relation cycle that no edit cleared except removing the edge.
        Same degenerate case as `tag rename X X` (issue-9bbca6c0f434) — a feature whose
        tests only ever used two different values.
        """
        with pytest.raises(ValidationError, match="itself"):
            seeded.dispatch("update", {"doc_id": "adr-0001", "set_related": ["adr-0001"]})
        with pytest.raises(ValidationError, match="itself"):
            seeded.dispatch(
                "update", {"doc_id": "adr-0001", "set_related": ["adr-0001:supersedes"]}
            )
        # and the rejection did not cost the legitimate edge
        view = seeded.dispatch("update", {"doc_id": "adr-0001", "set_related": ["issue-0001"]})
        assert view["related"][0]["target"] == "issue-0001"

    def test_adopting_an_id_cannot_relate_it_to_itself(self, seeded: Dispatcher) -> None:
        # The only way `add` can name its own id: `--id` adoption. The self
        # message must win over "does not exist in the index", which is true
        # here but useless.
        with pytest.raises(ValidationError, match="itself"):
            seeded.dispatch(
                "add",
                {
                    "type": "decision",
                    "title": "Self",
                    "description": "d",
                    "id": "adr-0099",
                    "related": ["adr-0099"],
                },
            )

    def test_a_self_edge_already_on_disk_is_still_reported(
        self, seeded: Dispatcher, settings: Settings
    ) -> None:
        # The rule guards the write path; a file that predates it, or was
        # hand-edited, still has to be visible — `check` is what sees it.
        path = settings.docs_root / "issues" / "issue-0001-token-refresh-bug.md"
        path.write_text(
            path.read_text(encoding="utf-8").replace(
                "related:\n- adr-0001", "related:\n- issue-0001"
            ),
            encoding="utf-8",
        )
        seeded.dispatch("reindex", {})
        kinds = [f["kind"] for f in seeded.dispatch("check", {})]
        assert "cycle" in kinds

    def test_unknown_relation_kind_rejected(self, seeded: Dispatcher) -> None:
        with pytest.raises(UnknownRelationKindError):
            seeded.dispatch(
                "add",
                {
                    "type": "decision",
                    "title": "Bad",
                    "description": "d",
                    "related": ["adr-0001:teleports_to"],
                },
            )


class TestSkeletonReadPaths:
    """The two-tier contract: list paths omit the body; `get` carries it."""

    def test_query_and_search_and_context_omit_body(self, seeded: Dispatcher) -> None:
        for command, payload in (
            ("query", {}),
            ("search", {"text": "auth"}),
            ("context", {"task": "auth refresh"}),
        ):
            results = seeded.dispatch(command, payload)
            assert results, f"{command} returned nothing"
            for row in results:
                assert "body" not in row, f"{command} leaked a body into the skeleton"
                assert "title" in row and "description" in row

    def test_get_includes_body(self, seeded: Dispatcher) -> None:
        full = seeded.dispatch("get", {"doc_id": "adr-0001"})
        assert full.get("body")


class TestQuerySearchContext:
    def test_query_excludes_inactive_by_default(self, seeded: Dispatcher) -> None:
        seeded.dispatch("update", {"doc_id": "issue-0001", "status": "resolved"})
        ids = {d["id"] for d in seeded.dispatch("query", {})}
        assert "issue-0001" not in ids
        with_inactive = {d["id"] for d in seeded.dispatch("query", {"include_inactive": True})}
        assert "issue-0001" in with_inactive

    def test_query_by_tag(self, seeded: Dispatcher) -> None:
        ids = {d["id"] for d in seeded.dispatch("query", {"tags": ["api"]})}
        assert ids == {"adr-0001"}

    def test_search_finds_and_excludes_resolved(self, seeded: Dispatcher) -> None:
        hits = seeded.dispatch("search", {"text": "refresh token"})
        assert any(h["id"] == "issue-0001" for h in hits)
        seeded.dispatch("update", {"doc_id": "issue-0001", "status": "resolved"})
        hits2 = seeded.dispatch("search", {"text": "refresh token"})
        assert all(h["id"] != "issue-0001" for h in hits2)

    def test_context_ranks_and_augments_with_graph(self, seeded: Dispatcher) -> None:
        results = seeded.dispatch(
            "context", {"task": "implement auth refresh endpoint", "limit": 2}
        )
        ids = {d["id"] for d in results}
        assert "adr-0001" in ids or "issue-0001" in ids
        assert any(d.get("via_graph") for d in results) or len(ids) >= 1


class TestContextBudget:
    """``--limit`` is a hard ceiling on the response (guards issue-996b567e5131).

    Graph expansion used to run *after* the limit and was itself uncapped, so a
    densely linked corpus blew straight through it: three seeds with out-degree
    two returned nine documents from ``--limit 3``. That contradicts the entire
    point of the limit for a token-budgeted agent.
    """

    @staticmethod
    def _linked_corpus(dispatcher: Dispatcher, decisions: int, per_decision: int) -> None:
        """N decisions, each pointing at ``per_decision`` issues of its own."""
        for d in range(decisions):
            related = []
            for i in range(per_decision):
                issue = dispatcher.dispatch(
                    "add",
                    {
                        "type": "issue",
                        "title": f"cache issue {d}-{i}",
                        "description": "cache invalidation problem",
                    },
                )
                related.append(issue["id"])
            dispatcher.dispatch(
                "add",
                {
                    "type": "decision",
                    "title": f"cache policy {d}",
                    "description": "cache invalidation policy",
                    "related": related,
                },
            )

    def test_limit_is_never_exceeded(self, dispatcher: Dispatcher) -> None:
        # The exact shape that returned 9 for --limit 3 before the fix.
        self._linked_corpus(dispatcher, decisions=3, per_decision=2)
        results = dispatcher.dispatch("context", {"task": "cache invalidation policy", "limit": 3})
        assert len(results) == 3

    def test_expand_zero_disables_graph_neighbours(self, dispatcher: Dispatcher) -> None:
        self._linked_corpus(dispatcher, decisions=3, per_decision=2)
        results = dispatcher.dispatch(
            "context", {"task": "cache invalidation policy", "limit": 4, "expand": 0}
        )
        assert len(results) == 4
        assert not any(d.get("via_graph") for d in results)

    def test_expand_reserves_slots_for_neighbours(self, dispatcher: Dispatcher) -> None:
        self._linked_corpus(dispatcher, decisions=3, per_decision=2)
        results = dispatcher.dispatch(
            "context", {"task": "cache invalidation policy", "limit": 4, "expand": 2}
        )
        assert len(results) == 4
        assert sum(1 for d in results if d.get("via_graph")) <= 2

    def test_unused_neighbour_slots_are_backfilled(self, dispatcher: Dispatcher) -> None:
        # No relations at all, so expansion contributes nothing; the response
        # must still be full rather than short by the reserved slots.
        for i in range(6):
            dispatcher.dispatch(
                "add",
                {"type": "decision", "title": f"policy {i}", "description": "cache policy"},
            )
        results = dispatcher.dispatch("context", {"task": "cache policy", "limit": 5, "expand": 2})
        assert len(results) == 5
        assert not any(d.get("via_graph") for d in results)

    def test_limit_one_still_returns_a_ranked_hit(self, dispatcher: Dispatcher) -> None:
        # expand must never crowd out the seed it is expanding from.
        self._linked_corpus(dispatcher, decisions=2, per_decision=2)
        results = dispatcher.dispatch(
            "context", {"task": "cache invalidation policy", "limit": 1, "expand": 5}
        )
        assert len(results) == 1
        assert not results[0].get("via_graph")


class TestContextGraphVisibility:
    """Graph-reached neighbours obey the same rules as ranked hits (issue-8c37bf22ba3c),
    and expansion reaches successors backwards (issue-5bfbc6f2699d).

    These are the two halves of one defect in ``_augment_with_related``: it
    checked ``archived`` but not inactive status, so the closed-work filter held
    on ``query``/``search``/ranked ``context`` and leaked on the fourth path; and
    it followed outgoing edges only, so the document that *supersedes* a hit —
    the single most important thing an agent can learn about it — sat one hop
    away backwards and was unreachable.
    """

    def test_resolved_neighbour_does_not_leak_through_the_graph(
        self, dispatcher: Dispatcher
    ) -> None:
        # Wording shares nothing with the task, so the issue can only arrive
        # via the decision's edge — never as a ranked hit of its own.
        issue = dispatcher.dispatch(
            "add",
            {
                "type": "issue",
                "title": "Thundering herd on fleet restart",
                "description": "Stampede when every node reboots at once.",
            },
        )
        dispatcher.dispatch(
            "add",
            {
                "type": "decision",
                "title": "Cache invalidation policy",
                "description": "How cache entries expire and refresh.",
                "related": [issue["id"]],
            },
        )
        dispatcher.dispatch("update", {"doc_id": issue["id"], "status": "resolved"})

        results = dispatcher.dispatch(
            "context", {"task": "cache invalidation policy", "limit": 5, "expand": 2}
        )
        assert all(d["id"] != issue["id"] for d in results)

    def test_resolved_neighbour_returns_when_explicitly_asked_for(
        self, dispatcher: Dispatcher
    ) -> None:
        issue = dispatcher.dispatch(
            "add",
            {
                "type": "issue",
                "title": "Thundering herd on fleet restart",
                "description": "Stampede when every node reboots at once.",
            },
        )
        dispatcher.dispatch(
            "add",
            {
                "type": "decision",
                "title": "Cache invalidation policy",
                "description": "How cache entries expire and refresh.",
                "related": [issue["id"]],
            },
        )
        dispatcher.dispatch("update", {"doc_id": issue["id"], "status": "resolved"})

        results = dispatcher.dispatch(
            "context",
            {
                "task": "cache invalidation policy",
                "limit": 5,
                "expand": 2,
                "include_inactive": True,
            },
        )
        assert any(d["id"] == issue["id"] for d in results)

    def test_superseding_decision_is_reached_backwards(self, dispatcher: Dispatcher) -> None:
        superseded = dispatcher.dispatch(
            "add",
            {
                "type": "decision",
                "title": "Redis session store",
                "description": "Sessions live in Redis with a 30 minute TTL.",
            },
        )
        successor = dispatcher.dispatch(
            "add",
            {
                "type": "decision",
                "title": "Move user state to Postgres",
                "description": "Durable rows replace the volatile keyspace.",
                "related": [f"{superseded['id']}:supersedes"],
            },
        )
        # limit 2 / expand 1 leaves exactly one ranked slot and one graph slot,
        # so the successor can only be here because expansion walked the
        # supersedes edge in reverse. Before the fix it had no outgoing edges to
        # follow and this slot was backfilled with a ranked hit instead.
        results = dispatcher.dispatch(
            "context", {"task": "redis session store TTL", "limit": 2, "expand": 1}
        )
        by_id = {d["id"]: d for d in results}
        assert superseded["id"] in by_id
        assert by_id[successor["id"]].get("via_graph") is True


class TestRelevanceFloor:
    """`context` can answer "nothing relevant exists" (guards issue-93152f7b9213).

    The emitted `score` is RRF, so it is rank-derived: against a store holding
    only "Postgres connection pooling", `context "how do I bake sourdough
    bread"` returned that decision at the same magnitude a perfect match scores.
    An agent had no way to tell context from noise. `--min-score` filters on the
    raw cosine, which does carry absolute meaning.

    These run under the deterministic embedder (the test fixtures set it), where
    cosine is lexical overlap — so documents sharing no vocabulary score exactly
    0.0, which makes the floor testable without a model.
    """

    @staticmethod
    def _corpus(dispatcher: Dispatcher) -> None:
        dispatcher.dispatch(
            "add",
            {
                "type": "decision",
                "title": "Postgres connection pooling",
                "description": "Use pgbouncer in transaction mode for the API tier.",
            },
        )

    def test_ranked_hits_carry_a_raw_similarity(self, dispatcher: Dispatcher) -> None:
        self._corpus(dispatcher)
        results = dispatcher.dispatch(
            "context", {"task": "postgres connection pooling", "limit": 3}
        )
        assert results[0]["similarity"] is not None

    def test_an_unrelated_task_can_return_nothing(self, dispatcher: Dispatcher) -> None:
        self._corpus(dispatcher)
        # Shares no vocabulary with the corpus, so cosine is 0.0 here.
        results = dispatcher.dispatch(
            "context",
            {"task": "sourdough bread starter hydration", "limit": 3, "min_score": 0.1},
        )
        assert results == []

    def test_a_relevant_task_survives_the_floor(self, dispatcher: Dispatcher) -> None:
        self._corpus(dispatcher)
        results = dispatcher.dispatch(
            "context",
            {"task": "postgres connection pooling", "limit": 3, "min_score": 0.1},
        )
        assert [d["id"] for d in results] == ["adr-0001"]

    def test_no_floor_still_returns_the_noise(self, dispatcher: Dispatcher) -> None:
        # The default is unchanged: always-return-something stays the behaviour
        # unless the caller asks for a floor.
        self._corpus(dispatcher)
        results = dispatcher.dispatch(
            "context", {"task": "sourdough bread starter hydration", "limit": 3}
        )
        assert len(results) == 1

    def test_graph_neighbours_are_not_filtered_by_the_floor(self, dispatcher: Dispatcher) -> None:
        # The neighbour shares no vocabulary with the task, so as a *ranked*
        # candidate it scores 0.0 and the floor excludes it. It must still
        # arrive through the edge: a neighbour is present because a selected
        # document points at it, not because it scored, and filtering it on
        # relevance to the query would gut the graph feature.
        neighbour = dispatcher.dispatch(
            "add",
            {
                "type": "issue",
                "title": "Thundering herd on fleet restart",
                "description": "Stampede when every node reboots at once.",
            },
        )
        dispatcher.dispatch(
            "add",
            {
                "type": "decision",
                "title": "Postgres connection pooling",
                "description": "Use pgbouncer in transaction mode for the API tier.",
                "related": [neighbour["id"]],
            },
        )
        results = dispatcher.dispatch(
            "context",
            {
                "task": "postgres connection pooling",
                "limit": 5,
                "expand": 2,
                "min_score": 0.1,
            },
        )
        assert any(d["id"] == neighbour["id"] and d["via_graph"] for d in results)


class TestSearchFillsItsLimit:
    """`search` widens the candidate pool rather than under-returning (issue-e19a2fde1805).

    Closed documents are filtered after the index returns, because FTS5 does not
    know a status. With a fixed `limit * 2` over-fetch, a corpus where most top
    hits are closed returned fewer than `limit` — and an agent cannot tell a
    short result caused by filtering from a genuinely small corpus.
    """

    @staticmethod
    def _mostly_closed(dispatcher: Dispatcher, closed: int, open_: int) -> None:
        """`closed` strong matches ahead of `open_` weak ones, then close them.

        The closed documents repeat the query term so BM25 ranks them first.
        Without that the test does not discriminate: resolving a document
        re-indexes it, which moves its FTS row to the back, so equally-weighted
        closed documents drift *behind* the open ones and a fixed candidate pool
        finds the open ones anyway.
        """
        for i in range(closed):
            dispatcher.dispatch(
                "add",
                {
                    "type": "issue",
                    "title": f"Cache cache cache {i}",
                    "description": "cache cache cache invalidation cache",
                },
            )
        for i in range(open_):
            dispatcher.dispatch(
                "add",
                {
                    "type": "issue",
                    "title": f"Weak {i}",
                    "description": "a note mentioning cache once",
                },
            )
        for i in range(1, closed + 1):
            dispatcher.dispatch("update", {"doc_id": f"issue-{i:04d}", "status": "resolved"})

    def test_limit_is_filled_despite_closed_hits(self, dispatcher: Dispatcher) -> None:
        # The top 6 hits are closed, so the old limit*2 = 4 candidates were too.
        self._mostly_closed(dispatcher, closed=6, open_=2)
        results = dispatcher.dispatch("search", {"text": "cache", "limit": 2})
        assert len(results) == 2
        assert all(r["status"] == "open" for r in results)

    def test_a_genuinely_short_corpus_still_returns_short(self, dispatcher: Dispatcher) -> None:
        # The loop must terminate on an exhausted index, not spin widening.
        self._mostly_closed(dispatcher, closed=2, open_=1)
        assert len(dispatcher.dispatch("search", {"text": "cache", "limit": 5})) == 1

    def test_include_inactive_still_returns_the_closed_ones(self, dispatcher: Dispatcher) -> None:
        self._mostly_closed(dispatcher, closed=6, open_=2)
        results = dispatcher.dispatch(
            "search", {"text": "cache", "limit": 5, "include_inactive": True}
        )
        assert len(results) == 5


class TestNoOpPathsStillComputeStaleness:
    """A no-op archive/unarchive reports staleness correctly (guards issue-7d4fdccf8343).

    The early return built the view without a `stale=` argument, so the
    dataclass default of False won: `get` said `stale: true` for a document that
    `unarchive` reported as fresh. One field, wrong, in the machine contract —
    and `stale` exists precisely to be trusted.
    """

    @staticmethod
    def _overdue(settings: Settings) -> None:
        decisions = settings.docs_root / "decisions"
        decisions.mkdir(parents=True, exist_ok=True)
        (decisions / "adr-0001-old.md").write_text(
            "---\ncreated: '2024-01-01'\ndescription: d\nid: adr-0001\nrelated: []\n"
            "status: accepted\ntags: []\ntitle: Old\ntype: decision\n"
            "updated: '2024-01-01'\n---\n\nbody\n",
            encoding="utf-8",
        )

    def test_unarchive_noop_agrees_with_get(
        self, dispatcher: Dispatcher, settings: Settings
    ) -> None:
        self._overdue(settings)
        dispatcher.dispatch("reindex", {})
        assert dispatcher.dispatch("get", {"doc_id": "adr-0001"})["stale"] is True
        # Not archived, so this takes the early return.
        assert dispatcher.dispatch("unarchive", {"doc_id": "adr-0001"})["stale"] is True

    def test_archive_noop_agrees_with_get(self, dispatcher: Dispatcher, settings: Settings) -> None:
        self._overdue(settings)
        dispatcher.dispatch("reindex", {})
        dispatcher.dispatch("archive", {"doc_id": "adr-0001"})
        # Archiving stamps `updated`, so age the file again behind the index and
        # reindex — otherwise the document is genuinely fresh and proves nothing.
        self._overdue(settings)
        (settings.docs_root / "decisions" / "adr-0001-old.md").write_text(
            (settings.docs_root / "decisions" / "adr-0001-old.md")
            .read_text(encoding="utf-8")
            .replace("status: accepted", "status: accepted\narchived: true"),
            encoding="utf-8",
        )
        dispatcher.dispatch("reindex", {})
        assert dispatcher.dispatch("archive", {"doc_id": "adr-0001"})["stale"] is True


class TestArchiveDelete:
    def test_archive_hides_from_search(self, seeded: Dispatcher) -> None:
        seeded.dispatch("archive", {"doc_id": "adr-0001"})
        assert seeded.dispatch("get", {"doc_id": "adr-0001"})["archived"] is True
        hits = seeded.dispatch("search", {"text": "JWT access tokens"})
        assert all(h["id"] != "adr-0001" for h in hits)

    def test_archive_idempotent(self, seeded: Dispatcher) -> None:
        seeded.dispatch("archive", {"doc_id": "adr-0001"})
        again = seeded.dispatch("archive", {"doc_id": "adr-0001"})
        assert again["archived"] is True

    def test_unarchive_restores(self, seeded: Dispatcher) -> None:
        seeded.dispatch("archive", {"doc_id": "adr-0001"})
        view = seeded.dispatch("unarchive", {"doc_id": "adr-0001"})
        assert view["archived"] is False
        again = seeded.dispatch("unarchive", {"doc_id": "adr-0001"})
        assert again["archived"] is False

    def test_delete_blocked_by_incoming(self, seeded: Dispatcher) -> None:
        with pytest.raises(DanglingReferenceError):
            seeded.dispatch("delete", {"doc_id": "adr-0001"})

    def test_delete_force(self, seeded: Dispatcher, settings: Settings) -> None:
        path = settings.docs_root / "decisions" / "adr-0001-auth-strategy.md"
        seeded.dispatch("delete", {"doc_id": "adr-0001", "force": True})
        assert not path.exists()
        with pytest.raises(DocumentNotFoundError):
            seeded.dispatch("get", {"doc_id": "adr-0001"})


class TestForcedDeleteCompensates:
    """A forced delete strips the edges it breaks (guards issue-fd547a293d01).

    It used to leave the referencing document pointing at nothing, in the
    canonical file, forever: `check` reported it, no command fixed it, and
    because Tier 0 validates only the edges supplied in the *current* call, the
    next `update` re-persisted the dead edge. `tag rm --force` had done the
    equivalent compensating write for tags since the beginning.
    """

    def test_referencing_document_loses_the_edge(
        self, seeded: Dispatcher, settings: Settings
    ) -> None:
        # seeded: issue-0001 has related: [adr-0001].
        seeded.dispatch("delete", {"doc_id": "adr-0001", "force": True})

        assert list(seeded.dispatch("get", {"doc_id": "issue-0001"})["related"]) == []
        # In the canonical file, not just the index — the file is the truth.
        issue_file = settings.docs_root / "issues" / "issue-0001-token-refresh-bug.md"
        assert "adr-0001" not in issue_file.read_text(encoding="utf-8")

    def test_no_dangling_finding_is_left_behind(self, seeded: Dispatcher) -> None:
        seeded.dispatch("delete", {"doc_id": "adr-0001", "force": True})
        assert not [i for i in seeded.dispatch("check", {}) if i["kind"] == "dangling"]

    def test_the_stripped_documents_are_reported(self, seeded: Dispatcher) -> None:
        # A delete that silently rewrites other files would be worse than one
        # that refuses; the caller is told which documents it touched.
        result = seeded.dispatch("delete", {"doc_id": "adr-0001", "force": True})
        assert result == {"deleted": "adr-0001", "unlinked": ["issue-0001"]}

    def test_staleness_clock_is_not_laundered(self, seeded: Dispatcher, clock: FixedClock) -> None:
        # Matches `check --fix`, not `tag rm --force`: staleness records when a
        # human last vouched for the content, and having a link removed from
        # underneath you is not that. (The tag path does bump it — issue-9ed4905e0db8.)
        before = seeded.dispatch("get", {"doc_id": "issue-0001"})["updated"]
        # Advanced first, or the assertion holds whether or not the unlink
        # stamps anything: a frozen clock returns the same date either way.
        clock.advance(400)
        seeded.dispatch("delete", {"doc_id": "adr-0001", "force": True})
        assert seeded.dispatch("get", {"doc_id": "issue-0001"})["updated"] == before

    def test_a_later_update_cannot_resurrect_the_edge(self, seeded: Dispatcher) -> None:
        # PROBE-7: `update` re-persisted the broken edge because Tier 0 only
        # validates edges supplied in the current call. With nothing broken left
        # in the file, there is nothing to re-persist.
        seeded.dispatch("delete", {"doc_id": "adr-0001", "force": True})
        seeded.dispatch("update", {"doc_id": "issue-0001", "set_title": "Renamed"})
        assert list(seeded.dispatch("get", {"doc_id": "issue-0001"})["related"]) == []


class TestLimitValidation:
    """F1: a non-positive --limit must be rejected, not silently mis-sliced.

    limit=-1 otherwise returns all-but-the-last (query), one hit (search), or
    nothing (context) — three different results from the same argument.
    """

    @pytest.mark.parametrize("limit", [0, -1, -50])
    def test_query_rejects_non_positive_limit(self, seeded: Dispatcher, limit: int) -> None:
        with pytest.raises(ValidationError):
            seeded.dispatch("query", {"limit": limit})

    @pytest.mark.parametrize("limit", [0, -1])
    def test_search_rejects_non_positive_limit(self, seeded: Dispatcher, limit: int) -> None:
        with pytest.raises(ValidationError):
            seeded.dispatch("search", {"text": "auth", "limit": limit})

    @pytest.mark.parametrize("limit", [0, -1])
    def test_context_rejects_non_positive_limit(self, seeded: Dispatcher, limit: int) -> None:
        with pytest.raises(ValidationError):
            seeded.dispatch("context", {"task": "auth", "limit": limit})

    def test_positive_limit_still_works(self, seeded: Dispatcher) -> None:
        assert isinstance(seeded.dispatch("query", {"limit": 1}), list)


class TestSearchRobustness:
    """F5: FTS5 MATCH is syntax-sensitive; raw user input must never crash it."""

    @pytest.mark.parametrize(
        "text",
        ["O'Brian", 'auth OR "', "*", "NEAR(a b)", "\U0001f600 tokens", "", "   "],
    )
    def test_special_characters_do_not_crash(self, seeded: Dispatcher, text: str) -> None:
        assert isinstance(seeded.dispatch("search", {"text": text}), list)
