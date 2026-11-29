"""Unit tests for CLI rendering: compact-JSON trimming and the human paths.

Since piped output now defaults to JSON, the Rich render_* functions are no
longer hit by the e2e substring tests — they are exercised directly here, along
with the trimming rules and the TTY-aware output decision.
"""

from __future__ import annotations

import io
import json
import sys

import pytest
from rich.console import Console

from docir.config.settings import Settings
from docir.entry_points.cli import rendering
from docir.entry_points.cli.runner import CliState, use_json


class TestEmitJsonTrimming:
    def test_output_is_compact_single_line(self, capsys: pytest.CaptureFixture[str]) -> None:
        rendering.emit_json([{"id": "adr-0001", "score": 0.5}])
        out = capsys.readouterr().out
        assert out.endswith("\n")
        assert "\n" not in out.strip()  # single line
        assert ", " not in out and ": " not in out  # compact separators
        assert json.loads(out) == [{"id": "adr-0001", "score": 0.5}]

    def test_trim_drops_empty_but_keeps_false_and_zero(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        rendering.emit_json(
            {
                "id": "x",
                "owner": "",  # dropped
                "related": [],  # dropped
                "verified": None,  # dropped
                "archived": False,  # kept: a real boolean
                "score": 0.0,  # kept: a real zero, not "empty"
                "count": 0,  # kept
            }
        )
        assert json.loads(capsys.readouterr().out) == {
            "id": "x",
            "archived": False,
            "score": 0.0,
            "count": 0,
        }

    def test_trim_rounds_score(self, capsys: pytest.CaptureFixture[str]) -> None:
        rendering.emit_json({"score": 0.03278688524590164})
        assert json.loads(capsys.readouterr().out)["score"] == 0.0328

    def test_trim_rounds_similarity_too(self, capsys: pytest.CaptureFixture[str]) -> None:
        rendering.emit_json({"similarity": 0.40512345678})
        assert json.loads(capsys.readouterr().out)["similarity"] == 0.4051

    def test_a_zero_similarity_survives_trimming(self, capsys: pytest.CaptureFixture[str]) -> None:
        # An absent `similarity` means "not scored" (lexical-only hit, or a
        # graph neighbour). If trimming dropped a real 0.0, an agent reading the
        # payload could not tell "no vector" from "scored nothing" — the exact
        # distinction --min-score depends on.
        rendering.emit_json({"similarity": 0.0})
        assert json.loads(capsys.readouterr().out) == {"similarity": 0.0}

    def test_trim_recurses_into_nested_maps_and_lists(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        rendering.emit_json({"a": {"b": "", "c": "keep"}, "d": [{"e": None, "f": 1}]})
        assert json.loads(capsys.readouterr().out) == {"a": {"c": "keep"}, "d": [{"f": 1}]}

    def test_no_trim_keeps_everything_and_full_precision(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        data = {"id": "x", "owner": "", "related": [], "score": 0.03278688524590164}
        rendering.emit_json(data, trim=False)
        assert json.loads(capsys.readouterr().out) == data

    def test_unicode_is_not_escaped(self, capsys: pytest.CaptureFixture[str]) -> None:
        rendering.emit_json({"t": "café ⚠"})
        assert "café ⚠" in capsys.readouterr().out


class TestUseJson:
    def _state(self, settings: Settings, **kwargs: object) -> CliState:
        return CliState(settings=settings, **kwargs)  # type: ignore[arg-type]

    def test_pretty_forces_tables(self, settings: Settings) -> None:
        assert use_json(self._state(settings, pretty=True, json_output=True)) is False

    def test_json_flag_forces_json(self, settings: Settings) -> None:
        assert use_json(self._state(settings, json_output=True)) is True

    def test_defaults_to_json_when_piped(
        self, settings: Settings, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(sys, "stdout", type("F", (), {"isatty": lambda self: False})())
        assert use_json(self._state(settings)) is True

    def test_defaults_to_tables_at_a_tty(
        self, settings: Settings, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(sys, "stdout", type("F", (), {"isatty": lambda self: True})())
        assert use_json(self._state(settings)) is False


class TestHumanRenderers:
    def test_render_document_full(self, capsys: pytest.CaptureFixture[str]) -> None:
        rendering.render_document(
            {
                "id": "adr-0001",
                "type": "decision",
                "status": "accepted",
                "title": "Auth",
                "description": "d",
                "tags": ["auth"],
                "related": [
                    {"target": "adr-0002", "kind": "supersedes"},
                    {"target": "adr-0003", "kind": "relates_to"},
                ],
                "owner": "team",
                "verified": "2026-01-01",
                "stale": True,
                "archived": True,
                "body": "BODY TEXT",
            }
        )
        out = capsys.readouterr().out
        for token in ("adr-0001", "BODY TEXT", "stale", "archived", "team", "adr-0002"):
            assert token in out

    def test_render_document_shows_a_withdrawn_verification(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # A revoked document carries no `verified:` line, so a panel that only
        # knew that field would show nothing at all about its review state —
        # and the cadence is running from the date it does not print.
        rendering.render_document(
            {
                "id": "adr-0001",
                "type": "decision",
                "status": "accepted",
                "title": "Auth",
                "verified": None,
                "revoked": "2026-02-01",
            }
        )
        out = capsys.readouterr().out
        assert "verification revoked" in out
        assert "2026-02-01" in out

    def test_a_standing_verification_hides_an_older_revocation(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # The pair reads as a contradiction, and only one of them is the clock.
        rendering.render_document(
            {
                "id": "adr-0001",
                "type": "decision",
                "status": "accepted",
                "title": "Auth",
                "verified": "2026-03-01",
                "revoked": "2026-02-01",
            }
        )
        out = capsys.readouterr().out
        assert "2026-03-01" in out
        assert "revoked" not in out

    def test_render_document_minimal(self, capsys: pytest.CaptureFixture[str]) -> None:
        rendering.render_document(
            {"id": "issue-0001", "type": "issue", "status": "open", "title": "T"}
        )
        assert "issue-0001" in capsys.readouterr().out

    def test_render_document_list_with_markers(self, capsys: pytest.CaptureFixture[str]) -> None:
        rendering.render_document_list(
            [
                {
                    "id": "adr-0001",
                    "type": "decision",
                    "status": "accepted",
                    "title": "T",
                    "description": "d",
                    "score": 0.5,
                    "via_graph": True,
                    "stale": True,
                }
            ]
        )
        assert "adr-0001" in capsys.readouterr().out

    def test_render_document_list_empty(self, capsys: pytest.CaptureFixture[str]) -> None:
        rendering.render_document_list([])
        assert "no matching" in capsys.readouterr().out

    def test_render_tags(self, capsys: pytest.CaptureFixture[str]) -> None:
        rendering.render_tags([{"key": "auth", "description": "d", "usage": 3}])
        out = capsys.readouterr().out
        assert "auth" in out
        assert "3" in out

    def test_render_tags_shows_a_dead_tag_as_zero(self, capsys: pytest.CaptureFixture[str]) -> None:
        # Zero is the finding, so it has to be on screen, not blank.
        rendering.render_tags([{"key": "dead", "description": "d", "usage": 0}])
        assert "0" in capsys.readouterr().out

    def test_render_tags_empty(self, capsys: pytest.CaptureFixture[str]) -> None:
        rendering.render_tags([])
        assert "no tags" in capsys.readouterr().out

    def test_render_findings(self, capsys: pytest.CaptureFixture[str]) -> None:
        rendering.render_findings(
            [{"kind": "orphan", "message": "m", "doc_ids": ["a", "b"]}], empty="none"
        )
        assert "orphan" in capsys.readouterr().out

    def test_render_findings_empty(self, capsys: pytest.CaptureFixture[str]) -> None:
        rendering.render_findings([], empty="all good")
        assert "all good" in capsys.readouterr().out

    def test_render_error_to_stderr(self, capsys: pytest.CaptureFixture[str]) -> None:
        rendering.render_error({"message": "boom"})
        assert "boom" in capsys.readouterr().err

    def test_render_message(self, capsys: pytest.CaptureFixture[str]) -> None:
        rendering.render_message("hello")
        assert "hello" in capsys.readouterr().out

    def test_render_init_written(self, capsys: pytest.CaptureFixture[str]) -> None:
        rendering.render_init(
            {
                "home": "/x/.docir",
                "profiles": ["software"],
                "schema_written": True,
                "gitignore_written": True,
            }
        )
        assert "/x/.docir" in capsys.readouterr().out

    def test_render_init_kept_existing(self, capsys: pytest.CaptureFixture[str]) -> None:
        rendering.render_init(
            {
                "home": "/x/.docir",
                "profiles": ["software"],
                "schema_written": False,
                "gitignore_written": False,
            }
        )
        assert "kept existing" in capsys.readouterr().out

    def test_render_init_suggests_the_optional_feedback_skill(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """adr-7144cf291b1a: opt-in works only if adoption is told it exists.

        `docir init` is the first of the two moments a human is setting docir
        up, and the skill is never selected for them — so a suggestion that
        stops being printed is the whole feature silently gone.
        """
        rendering.render_init(
            {
                "home": "/x/.docir",
                "profiles": ["software"],
                "schema_written": True,
                "gitignore_written": True,
            }
        )
        out = capsys.readouterr().out
        assert "claude-feedback" in out
        assert "you review and file" in out.replace("\n", " ")

    def test_render_setup_suggests_the_feedback_skill_when_it_is_absent(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        rendering.render_setup(
            [
                {
                    "target": "claude",
                    "path": "/p",
                    "action": "created",
                    "previous_version": None,
                    "new_version": "0.1.0",
                    "note": None,
                }
            ]
        )
        assert "claude-feedback" in capsys.readouterr().out

    def test_render_setup_stops_suggesting_what_is_already_installed(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # A suggestion that survives the install reads as "it did not work".
        rendering.render_setup(
            [
                {
                    "target": "claude-feedback",
                    "path": "/p",
                    "action": "created",
                    "previous_version": None,
                    "new_version": "0.1.0",
                    "note": None,
                }
            ]
        )
        out = capsys.readouterr().out
        assert "--agent claude-feedback" not in out.replace("\n", " ")

    def test_render_setup_created_and_updated(self, capsys: pytest.CaptureFixture[str]) -> None:
        rendering.render_setup(
            [
                {
                    "target": "claude",
                    "path": "/p",
                    "action": "updated",
                    "previous_version": "0.0.9",
                    "new_version": "0.1.0",
                    "note": "bumped",
                },
                {
                    "target": "agents",
                    "path": "/q",
                    "action": "created",
                    "previous_version": None,
                    "new_version": "0.1.0",
                    "note": None,
                },
            ]
        )
        out = capsys.readouterr().out
        assert "/p" in out and "0.0.9" in out and "bumped" in out

    def test_render_setup_unchanged_prints_no_version_arrow(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # `v0.14.0 → v0.16.0` beside a file whose content did not move is what
        # read as "your skill changed" after an upgrade that shipped nothing.
        rendering.render_setup(
            [
                {
                    "target": "claude",
                    "path": "/p",
                    "action": "unchanged",
                    "previous_version": "0.14.0",
                    "new_version": "0.16.0",
                    "note": None,
                }
            ]
        )
        out = capsys.readouterr().out
        assert "unchanged" in out and "0.16.0" in out
        assert "→" not in out and "0.14.0" not in out

    def test_render_setup_empty(self, capsys: pytest.CaptureFixture[str]) -> None:
        rendering.render_setup([])
        assert "nothing" in capsys.readouterr().out


class TestRenderDoctor:
    """The human report. Facts before findings, and facts even when clean —
    half of what doctor reports is only legible beside the state that produced
    it, so the sections are not conditional on something being wrong."""

    @staticmethod
    def _report(**overrides) -> dict:
        report = {
            "ok": True,
            "installation": {
                "version": "1.2.3",
                "method": "uv-tool",
                "latest": None,
                "update_available": False,
                "fastembed_installed": True,
            },
            "store": {
                "home": "/store",
                "home_origin": "project",
                "schema_loads": True,
                "index_present": True,
                "documents": 12,
                "documents_on_disk": 12,
                "stale_index_build": None,
                "schema_drift": [],
            },
            "embedding": {"model": "fastembed:m", "env": ""},
            "daemon": {
                "running": True,
                "pid": 7,
                "serving": "1.2.3",
                "stale_code": False,
                "disabled_by_env": False,
                "watching": True,
            },
            "peers": [],
            "findings": [],
        }
        report.update(overrides)
        return report

    def test_a_clean_report_still_prints_every_section(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        rendering.render_doctor(self._report())
        out = capsys.readouterr().out
        assert "docir 1.2.3" in out and "12 documents" in out
        assert "fastembed:m" in out and "pid 7" in out
        assert "nothing to report" in out

    def test_an_index_behind_its_files_prints_both_numbers(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # "0 documents" alone reads as an empty corpus in exactly the case where
        # the index is behind the files it projects.
        store = {**self._report()["store"], "documents": 0, "documents_on_disk": 12}
        rendering.render_doctor(self._report(store=store))
        assert "0 indexed of 12 on disk" in capsys.readouterr().out

    def test_a_finding_prints_its_fix(self, capsys: pytest.CaptureFixture[str]) -> None:
        # These are conditions people hit while something else is already going
        # badly; naming the problem without the move costs a second search.
        rendering.render_doctor(
            self._report(
                findings=[
                    {
                        "kind": "no-index",
                        "severity": "error",
                        "message": "there was no index",
                        "fix": "docir reindex",
                    }
                ]
            )
        )
        out = capsys.readouterr().out
        assert "no-index" in out and "docir reindex" in out
        assert "nothing to report" not in out

    def test_an_unreadable_peer_is_listed_with_its_reason(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        rendering.render_doctor(self._report(peers=[{"home": "/peer", "unavailable": "no index"}]))
        out = capsys.readouterr().out
        assert "/peer" in out and "no index" in out

    def test_a_peer_is_listed_with_what_it_says_it_is(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The path names the repository; the description is what the reader of
        a federated hit actually needs in order to judge it."""
        rendering.render_doctor(
            self._report(
                peers=[{"home": "/peer", "unavailable": "", "description": "Platform decisions."}]
            )
        )
        out = capsys.readouterr().out
        assert "readable" in out and "Platform decisions." in out

    def test_this_stores_own_description_gets_its_own_line(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Written into stores.yaml and shown nowhere else until a peer reads a
        row from here, which is a long way to go to check a sentence."""
        store = {**self._report()["store"], "description": "This service's own notes."}
        rendering.render_doctor(self._report(store=store))
        assert "This service's own notes." in capsys.readouterr().out

    def test_a_store_describing_nothing_prints_no_line_for_it(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        rendering.render_doctor(self._report())
        assert "about" not in capsys.readouterr().out

    def test_a_broken_store_says_so_instead_of_printing_a_count(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        store = {**self._report()["store"], "schema_loads": False}
        rendering.render_doctor(self._report(store=store))
        assert "schema will not load" in capsys.readouterr().out


class TestADocumentTablePrintsEveryIdWhole:
    """issue-ae38739a68d4: below ~120 columns Rich shrank the id column to `adr-449f…`,
    and the id is the one value the next command (`docir get`) needs whole.

    Rendered on a console of a fixed width rather than the suite's pinned 500,
    since the defect only exists where the terminal is narrower than the table.
    """

    # Both id shapes, a schema-defined prefix longer than `adr`, and the graph
    # and stale markers riding on the id cell.
    VIEWS = (
        {
            "id": "adr-449f9e5ad9d5",
            "type": "decision",
            "status": "superseded",
            "title": "Ids come from one atomic upsert on the counter",
            "description": "Allocate ids from id_sequences in one upsert, never by scanning",
            "score": 0.0328,
            "similarity": 0.4512,
            "matched_section": "Consequences",
            "via_graph": True,
            "stale": True,
        },
        {
            "id": "adr-0007",
            "type": "decision",
            "status": "accepted",
            "title": "Sequential ids",
            "description": "d",
            "score": 0.02,
        },
        {
            "id": "release_note-7f2f73d6941c",
            "type": "release_note",
            "status": "published",
            "title": "0.30.4",
            "description": "",
            "score": 0.01,
        },
    )

    def _render(self, width: int, monkeypatch: pytest.MonkeyPatch) -> str:
        sink = io.StringIO()
        monkeypatch.setattr(
            rendering, "console", Console(width=width, file=sink, color_system=None)
        )
        rendering.render_document_list(self.VIEWS)
        return sink.getvalue()

    @pytest.mark.parametrize("width", [60, 80, 100])
    def test_every_id_is_printed_whole(self, width: int, monkeypatch: pytest.MonkeyPatch) -> None:
        out = self._render(width, monkeypatch)
        assert "adr-449f9e5ad9d5 ↗ ⚠" in out
        assert "adr-0007" in out
        assert "release_note-7f2f73d6941c" in out
        assert "…" not in out

    @pytest.mark.parametrize("width", [60, 80, 100])
    def test_the_table_fits_the_console(self, width: int, monkeypatch: pytest.MonkeyPatch) -> None:
        # Fitting the id by overflowing the terminal would only move the break:
        # the terminal would then wrap every row of the table instead.
        out = self._render(width, monkeypatch)
        assert max(len(line) for line in out.splitlines()) <= width

    @pytest.mark.parametrize("width", [60, 80, 100])
    def test_the_title_is_never_dropped(self, width: int, monkeypatch: pytest.MonkeyPatch) -> None:
        out = self._render(width, monkeypatch)
        assert "title" in out.splitlines()[1]
        assert "Sequential ids" in out

    @pytest.mark.parametrize(
        ("width", "hidden"),
        [
            (60, "type, status, description, score, sim, matched section"),
            (80, "type, status, score, sim, matched section"),
            (100, "type, score, sim, matched section"),
        ],
    )
    def test_the_columns_given_up_go_in_order_and_are_named(
        self, width: int, hidden: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        out = " ".join(self._render(width, monkeypatch).split())
        assert f"hidden at this width: {hidden} (widen the terminal, or pass --json)" in out

    def test_a_wide_console_shows_every_column_and_no_note(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        out = self._render(200, monkeypatch)
        header = out.splitlines()[1]
        for column in ("id", "type", "status", "title", "description", "score", "sim"):
            assert column in header
        assert "matched section" in out
        assert "hidden" not in out
