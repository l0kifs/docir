"""An MCP client can tell which store it is using (issue-29f4b96efdaa).

Nothing a client saw used to name the store. The handshake instructions were
byte-identical for a project store and the global fallback, `docir_store_status`
carried counts and versions but no path, and `docir_add` answered a
store-relative `path` with no error — so an agent in a repository nobody ran
`docir init` in wrote the project's decisions into `~/.docir`, where the team
and the git history never see them. The CLI warns on every such command; it
warns on stderr, which an MCP client does not read.

Each case resolves its store for real — `HOME` and the working directory moved,
`DOCIR_HOME` unset — because the defect lives in the resolution: a test that
hands the server a pre-built `Settings` would assert the origin it chose itself.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from fastmcp import Client
from typer.testing import CliRunner

from docir.config.settings import Settings
from docir.entry_points.cli import rendering
from docir.entry_points.cli.app import app
from docir.entry_points.mcp.cmds import build_server

#: The smallest valid `docir_add`.
_ADD = {"type": "decision", "title": "Use SQLite", "description": "Why the index is SQLite."}


def _resolve(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, repo: bool, project: bool = False
) -> Settings:
    """Settings resolved from a working directory, the way `docir mcp serve` does."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("DOCIR_HOME", raising=False)
    # What the conftest `settings` fixture pins, minus the DOCIR_HOME it sets.
    monkeypatch.setenv("DOCIR_NO_DAEMON", "1")
    monkeypatch.setenv("DOCIR_EMBEDDER", "deterministic")
    monkeypatch.setenv("DOCIR_UPDATE_CHECK", "0")
    monkeypatch.setattr(rendering.error_console, "width", 500)
    work = tmp_path / "work"
    work.mkdir()
    if repo:
        (work / ".git").mkdir()
    if project:
        (work / ".docir").mkdir()
    monkeypatch.chdir(work)
    return Settings.resolve()


def _session(settings: Settings, calls: list[tuple[str, dict[str, Any]]]) -> dict[str, Any]:
    """The handshake instructions and each call's raw result, in one client session."""
    server = build_server(settings)

    async def scenario() -> dict[str, Any]:
        async with Client(server) as client:
            seen: dict[str, Any] = {"instructions": client.initialize_result.instructions or ""}
            for name, arguments in calls:
                seen[name] = await client.call_tool(name, arguments, raise_on_error=False)
            return seen

    return asyncio.run(scenario())


class TestAGlobalFallbackInsideARepository:
    """The case the CLI warns about on every command, now said over MCP too."""

    @pytest.fixture
    def fallback(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Settings:
        settings = _resolve(tmp_path, monkeypatch, repo=True)
        assert settings.home == tmp_path / "home" / ".docir"
        assert settings.is_unintended_global_fallback()
        return settings

    def test_the_handshake_names_the_store_and_warns(self, fallback: Settings) -> None:
        instructions = _session(fallback, [])["instructions"]
        first = instructions.split("\n\n")[0]
        assert str(fallback.home) in first
        assert "(global:" in first
        # The CLI's own sentence, not a paraphrase of it.
        assert fallback.global_fallback_warning() in instructions
        # Ahead of the rules, so a reader that stops early has still read it.
        assert instructions.index("WARNING:") < instructions.index("docir stores this project")

    def test_store_status_carries_the_path_origin_and_warning(self, fallback: Settings) -> None:
        status = _session(fallback, [("docir_store_status", {})])["docir_store_status"]
        assert not status.is_error
        assert status.data["home"] == str(fallback.home)
        assert status.data["home_origin"] == "global"
        assert status.data["warning"] == fallback.global_fallback_warning()
        # Still the dispatcher's answer underneath — one Request, enriched.
        assert "documents" in status.data and "embedding_model" in status.data

    def test_every_write_succeeds_and_says_where_it_went(self, fallback: Settings) -> None:
        seen = _session(
            fallback,
            [
                ("docir_tag_add", {"key": "storage", "description": "Where bytes live."}),
                ("docir_add", {**_ADD, "tags": ["storage"]}),
            ],
        )
        added = seen["docir_add"]
        doc_id = added.data["id"]
        # It really did land in the global store, outside the repository.
        assert (fallback.docs_root / added.data["path"]).is_file()
        assert not list(Path.cwd().rglob("*.md"))
        later = _session(
            fallback,
            [
                ("docir_update", {"doc_id": doc_id, "set_owner": "storage-team"}),
                ("docir_archive", {"doc_id": doc_id}),
                ("docir_unarchive", {"doc_id": doc_id}),
                ("docir_tag_rename", {"old": "storage", "new": "persistence"}),
                ("docir_check_fix", {}),
                ("docir_delete", {"doc_id": doc_id}),
                ("docir_tag_remove", {"key": "persistence"}),
            ],
        )
        results = {"docir_tag_add": seen["docir_tag_add"], "docir_add": added}
        results.update({name: later[name] for name in later if name != "instructions"})
        warning = fallback.global_fallback_warning()
        for name, result in results.items():
            # Not an error: the global store is a legitimate default.
            assert not result.is_error, (name, result.content)
            assert result.data["store"] == str(fallback.home), name
            assert result.data["warning"] == warning, name
            # In the text a client renders, not only the structured content.
            assert warning in result.content[0].text, name

    def test_the_cli_prints_the_same_sentence(self, fallback: Settings) -> None:
        # One sentence for both transports: a drift between them is a client
        # and a terminal describing the same store differently.
        args = ["add", "--type", "decision", "--title", "T", "--description", "d"]
        result = CliRunner().invoke(app, args)
        assert result.exit_code == 0, result.output
        assert fallback.global_fallback_warning() in str(result.stderr)


class TestADeliberateStoreIsNamedWithoutAWarning:
    """Warning on correct usage is how a warning gets ignored."""

    def test_a_project_store(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        settings = _resolve(tmp_path, monkeypatch, repo=True, project=True)
        seen = _session(settings, [("docir_store_status", {}), ("docir_add", _ADD)])
        first = seen["instructions"].split("\n\n")[0]
        assert str(tmp_path / "work" / ".docir") in first and "(project:" in first
        assert "WARNING" not in seen["instructions"]
        status = seen["docir_store_status"].data
        assert (status["home"], status["home_origin"]) == (str(settings.home), "project")
        assert "warning" not in status
        added = seen["docir_add"].data
        assert added["store"] == str(settings.home)
        assert "warning" not in added

    def test_the_global_store_outside_any_repository(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        settings = _resolve(tmp_path, monkeypatch, repo=False)
        seen = _session(settings, [("docir_store_status", {})])
        assert "(global:" in seen["instructions"].split("\n\n")[0]
        assert "WARNING" not in seen["instructions"]
        status = seen["docir_store_status"].data
        assert status["home_origin"] == "global" and "warning" not in status

    def test_docir_home_is_named_as_the_env_origin(self, settings: Settings) -> None:
        # The conftest store: chosen by DOCIR_HOME, the explicit opt-out.
        seen = _session(settings, [("docir_store_status", {})])
        assert "(env: chosen by DOCIR_HOME)" in seen["instructions"]
        assert seen["docir_store_status"].data["home_origin"] == "env"
