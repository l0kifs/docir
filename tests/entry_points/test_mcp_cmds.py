"""The ``docir mcp serve`` command — what it resolves before it blocks.

Everything interesting about ``serve`` happens before ``server.run()``: which
executor it picks, which store the schema comes from, and whether it refuses a
transport it cannot serve. ``run`` itself is FastMCP's and blocks forever, so it
is stubbed here and driven for real in ``test_e2e_mcp.py``.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

from docir.config.settings import Settings
from docir.entry_points.cli.app import app
from docir.entry_points.composition import InProcessExecutor
from docir.entry_points.daemon.socket_executor import SocketExecutor
from docir.entry_points.mcp import cmds
from docir.modules.release.domain.installation import Evidence

runner = CliRunner()


@pytest.fixture
def served(monkeypatch):
    """Capture the `run` call instead of blocking on a transport."""
    calls: list[dict[str, object]] = []

    def fake_run(self, **kwargs: object) -> None:
        calls.append({"server": self, **kwargs})

    monkeypatch.setattr("fastmcp.FastMCP.run", fake_run)
    return calls


def test_serve_defaults_to_stdio(settings: Settings, served) -> None:
    result = runner.invoke(app, ["mcp", "serve"])
    assert result.exit_code == 0, result.output
    assert len(served) == 1
    # No transport kwarg at all: FastMCP's own default is stdio, and naming it
    # here would be a second place to keep in sync.
    assert "transport" not in served[0]
    assert served[0]["server"].name == "docir"


def test_serve_http_passes_the_bind_address_through(settings: Settings, served) -> None:
    result = runner.invoke(
        app, ["mcp", "serve", "--transport", "http", "--host", "0.0.0.0", "--port", "9123"]
    )
    assert result.exit_code == 0, result.output
    assert served[0]["transport"] == "http"
    assert served[0]["host"] == "0.0.0.0"
    assert served[0]["port"] == 9123


def test_an_unknown_transport_is_refused_before_anything_starts(settings: Settings, served) -> None:
    """Refused at the flag, not after the store is opened and the model loaded."""
    result = runner.invoke(app, ["mcp", "serve", "--transport", "carrier-pigeon"])
    assert result.exit_code != 0
    assert not served, "the server was built before the transport was validated"


def test_no_daemon_serves_in_process(settings: Settings) -> None:
    """`--no-daemon` holds one container open rather than talking to a daemon."""
    assert isinstance(cmds._executor_for(settings), InProcessExecutor)


@pytest.mark.slow
def test_the_default_executor_is_the_daemon(settings: Settings) -> None:
    """The daemon is the point: one warm embedding model across every tool call.

    Choosing the executor starts a real daemon — `start_daemon_executor` spawns
    one so the server can fall back in-process when it cannot — so the test
    stops it. Without that, every suite run left a daemon behind for good.
    """
    from docir.entry_points.daemon import lifecycle

    daemonized = settings.model_copy(update={"use_daemon": True})
    try:
        assert isinstance(cmds._executor_for(daemonized), SocketExecutor)
    finally:
        stopped = lifecycle.stop(daemonized)
    assert stopped, "the executor was expected to have started a daemon to stop"
    assert lifecycle.read_pid(daemonized) is None


def test_the_server_reads_the_schema_from_the_resolved_store(settings: Settings) -> None:
    """The schema tool must follow the same store every other command follows."""
    server = cmds.build_server(settings)
    assert server.instructions and "docir_context" in server.instructions


@pytest.mark.slow
def test_importing_the_cli_does_not_import_fastmcp() -> None:
    """`fastmcp` must stay off the read path's import graph.

    It is a default dependency now, so nothing but the deferred import inside
    `build_server` keeps its ~0.3s out of every `docir get`. Hoisting that
    import to the top of `cmds.py` would break nothing any other test checks,
    and would slow every command in the project.

    Checked in a subprocess because this test session has already imported
    fastmcp — in-process, `sys.modules` cannot answer the question.
    """
    probe = (
        "import sys; import docir.entry_points.cli.app; "
        "sys.exit(1 if 'fastmcp' in sys.modules else 0)"
    )
    assert subprocess.run([sys.executable, "-c", probe], check=False).returncode == 0, (
        "importing the CLI pulled in fastmcp — the import in mcp/cmds.py must stay lazy"
    )


class TestTheReleaseNoticeReachesAnMcpClient:
    """The one transport with no stderr a client reads.

    An MCP client sees tool results and the handshake, and nothing else. The
    notice therefore rides on the server's instructions — read once, at the
    handshake, which is the cadence it wants anyway — rather than on a tool
    result, where three of these tools answer with a bare JSON array that has
    nowhere to put a key, and where a line appended to every result would spend
    the context budget the body-less skeletons exist to protect.
    """

    OWNED = Evidence(
        prefix=Path("/nonexistent/env"),
        executable=Path("/nonexistent/env/bin/python"),
        has_uv_receipt=True,
        has_pipx_metadata=False,
        direct_url=None,
        editable=False,
        ephemeral=False,
    )

    def _cache_says(self, settings: Settings, version: str) -> None:
        settings.ensure_directories()
        settings.release_cache_path.write_text(
            json.dumps({"latest": version, "checked_on": "2026-07-07"}), encoding="utf-8"
        )

    def test_the_handshake_carries_it_when_the_store_opted_in(
        self, monkeypatch, settings: Settings
    ) -> None:
        monkeypatch.setattr("docir.modules.release.api.gather_evidence", lambda: self.OWNED)
        monkeypatch.setenv("DOCIR_UPDATE_CHECK", "1")
        self._cache_says(settings, "99.0.0")

        instructions = cmds.build_server(Settings.resolve()).instructions or ""

        assert "docir 99.0.0 is available" in instructions
        # In front of the usual instructions, not instead of them.
        assert "docir stores this project" in instructions

    def test_it_is_absent_when_nobody_opted_in(self, monkeypatch, settings: Settings) -> None:
        monkeypatch.setattr("docir.modules.release.api.gather_evidence", lambda: self.OWNED)
        monkeypatch.setenv("DOCIR_UPDATE_CHECK", "0")
        self._cache_says(settings, "99.0.0")

        instructions = cmds.build_server(Settings.resolve()).instructions or ""

        assert "available" not in instructions
        assert "docir stores this project" in instructions
