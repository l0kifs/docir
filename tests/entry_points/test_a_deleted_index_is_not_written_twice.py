"""One `docir add` against a daemon whose index was deleted wrote two documents.

OBSERVED in acceptance testing of 0.30.4, three times out of three: with the
daemon running, `rm .docir/index.db*` — the index is derived and gitignored, so
`git clean -fdX` does exactly this — and then one `docir add` left two files
with identical content under two ids, half a second apart. The command exited
0 naming the second id, `docir check` reported nothing, and the daemon log held
`attempt to write a readonly database` and a dead `docir-docs-watcher` thread.

Three things lined up, and each is pinned here on its own:

* the daemon's pooled connections still held the deleted inode, so it answered
  reads from a ghost index and refused every write to it;
* the `add` wrote its file, failed at the commit, and left the file behind;
* the crash closed the socket without a reply, which the client read as "the
  request never landed" — the one failure it is allowed to resend — so a fresh
  daemon rebuilt the index *from the orphaned file* and wrote the second one.
"""

from __future__ import annotations

import contextlib
import socket
import threading
import time
from collections.abc import Iterator

import pytest
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session
from watchfiles import Change

from docir.config.settings import Settings
from docir.entry_points.composition import initialize_store
from docir.entry_points.daemon import lifecycle, socket_executor
from docir.entry_points.daemon.index_guard import IndexIdentityGuard
from docir.entry_points.daemon.socket_executor import SocketExecutor
from docir.entry_points.daemon.watcher import DocsWatcher
from docir.entry_points.dispatch import Dispatcher
from docir.platform.errors import DaemonCrashError, DaemonError, DaemonIndexReplacedError
from docir.platform.transport.client import DaemonClient
from docir.platform.transport.messages import Request, RequestExecutor, Response
from docir.platform.transport.protocol import recv_json, send_json
from docir.platform.transport.server import DaemonServer


def _decision_files(settings: Settings) -> list[str]:
    return sorted(path.name for path in (settings.docs_root / "decisions").glob("*.md"))


def _add(title: str) -> Request:
    return Request(
        command="add",
        payload={
            "type": "decision",
            "title": title,
            "description": "d",
            "isolated": "test",
            "body": "## A\n\nb",
        },
    )


@pytest.mark.slow
class TestTheDefectAsObserved:
    """The acceptance repro, through a real spawned daemon and its watcher."""

    def test_one_add_after_the_index_is_deleted_writes_one_document(
        self, settings: Settings
    ) -> None:
        daemon_settings = Settings.resolve(settings.home, use_daemon=True)
        # `docir init`, as the repro ran it: its schema mints random ids, so an
        # `add` writes nothing to the index before the file. A numbered store
        # bumps `id_sequences` first, fails there, and never showed the defect.
        initialize_store(daemon_settings)
        try:
            lifecycle.ensure_running(daemon_settings)
            executor = SocketExecutor(daemon_settings)
            first = executor.execute(_add("Auth strategy"))
            assert first.ok, first.error

            for path in daemon_settings.home.glob("index.db*"):
                path.unlink()

            second = executor.execute(_add("Request log rotation"))
            assert second.ok, second.error
            assert isinstance(second.data, dict)

            files = _decision_files(daemon_settings)
            rotation = [name for name in files if name.endswith("-request-log-rotation.md")]
            assert rotation == [f"{second.data['id']}-request-log-rotation.md"], files
            # And the replacement daemon serves an index that holds both, which
            # is what "recovered" means: not just one file, a working store.
            listed = executor.execute(Request(command="query", payload={"limit": 10}))
            assert listed.ok, listed.error
            assert isinstance(listed.data, list)
            assert sorted(row["title"] for row in listed.data) == [
                "Auth strategy",
                "Request log rotation",
            ]
        finally:
            lifecycle.stop(daemon_settings)


class TestAnIndexReplacedUnderTheDaemonIsRefusedBeforeItRuns:
    """The daemon checks the file it opened is still the one at the path."""

    def test_a_deleted_index_refuses_the_request_unexecuted(self, settings: Settings) -> None:
        settings.ensure_directories()
        settings.db_path.write_bytes(b"")
        inner = _CountingExecutor()
        guard = IndexIdentityGuard(settings, inner)
        assert guard.execute(Request(command="ping")).ok

        settings.db_path.unlink()
        refused = guard.execute(_add("Anything"))

        assert not refused.ok
        assert (refused.error or {}).get("type") == DaemonIndexReplacedError.__name__
        assert inner.calls == 1, "the request ran against an index nobody can see"

    def test_a_replaced_index_is_refused_too(self, settings: Settings) -> None:
        # `rm` followed by any command that recreates it: same path, another file.
        settings.ensure_directories()
        settings.db_path.write_bytes(b"")
        guard = IndexIdentityGuard(settings, _CountingExecutor())
        replacement = settings.db_path.with_suffix(".new")
        replacement.write_bytes(b"")
        replacement.replace(settings.db_path)
        assert not guard.execute(Request(command="ping")).ok

    def test_the_client_respawns_and_resends_a_refused_request(
        self, settings: Settings, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Refused means it never ran, so this is the one daemon answer that is
        # safe to resend — unlike a crash, below.
        lifecycle_calls: list[str] = []
        monkeypatch.setattr(socket_executor, "ensure_running", lambda _: None)
        monkeypatch.setattr(socket_executor, "stop", lambda _: lifecycle_calls.append("stop"))
        executor = SocketExecutor(settings)
        refusal = Response(
            ok=False, error={"type": DaemonIndexReplacedError.__name__, "message": "gone"}
        )
        client = _ScriptedClient(refusal, Response(ok=True, data={"id": "adr-1"}))
        monkeypatch.setattr(executor, "_client", client)

        assert executor.execute(_add("Anything")).data == {"id": "adr-1"}
        assert client.calls == 2
        assert lifecycle_calls == ["stop"]


class TestARequestTheDaemonTookIsNeverResent:
    """A crash after the daemon took the request is not a stale socket."""

    @contextlib.contextmanager
    def _serving(self, settings: Settings, executor: RequestExecutor) -> Iterator[None]:
        settings.ensure_directories()
        # A keepalive interval no test waits out, so the only frame that can
        # arrive early is the acknowledgement itself.
        server = DaemonServer(
            settings.socket_path, executor, idle_timeout=30.0, keepalive_interval=60.0
        )
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        probe = DaemonClient(settings.socket_path, request_timeout=30.0)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not probe.is_available():
            time.sleep(0.02)
        try:
            yield
        finally:
            thread.join(timeout=5)
            settings.socket_path.unlink(missing_ok=True)

    @pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
    def test_a_crash_after_the_request_landed_is_a_crash_error(self, settings: Settings) -> None:
        with (
            self._serving(settings, _ExplodingExecutor()),
            pytest.raises(DaemonCrashError) as raised,
        ):
            DaemonClient(settings.socket_path, request_timeout=5.0).send(_add("Anything"))
        assert "'add'" in str(raised.value)
        assert "not resent" in str(raised.value)

    def test_the_daemon_acknowledges_before_it_executes(self, settings: Settings) -> None:
        # The acknowledgement is what lets the client tell "landed" from "never
        # landed"; it has to arrive before any of the work can have happened.
        executor = _BlockingExecutor()
        with self._serving(settings, executor):
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.settimeout(2.0)
            try:
                sock.connect(str(settings.socket_path))
                send_json(sock, Request(command="ping").to_dict())
                # The executor is still blocked, so this frame cannot be the
                # keepalive the worker loop sends while work runs.
                assert recv_json(sock) == {"keepalive": True}
                assert not executor.started_and_released
                executor.release.set()
                frames = [recv_json(sock)]
                while frames[-1] == {"keepalive": True}:
                    frames.append(recv_json(sock))
                assert frames[-1] == {"ok": True, "data": None, "error": None}
            finally:
                executor.release.set()
                sock.close()
            with contextlib.suppress(DaemonError):
                DaemonClient(settings.socket_path, request_timeout=5.0).send(
                    Request(command="shutdown")
                )

    def test_a_peer_that_closes_before_acknowledging_is_still_retryable(
        self, settings: Settings
    ) -> None:
        # A daemon idling out as the client connects closes without a frame: the
        # request never ran, so this must stay the plain, resendable DaemonError.
        settings.ensure_directories()
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        listener.bind(str(settings.socket_path))
        listener.listen(1)

        def accept_and_drop() -> None:
            conn, _ = listener.accept()
            recv_json(conn)
            conn.close()

        thread = threading.Thread(target=accept_and_drop, daemon=True)
        thread.start()
        try:
            with pytest.raises(DaemonError) as raised:
                DaemonClient(settings.socket_path, request_timeout=5.0).send(_add("Anything"))
            assert not isinstance(raised.value, DaemonCrashError)
        finally:
            thread.join(timeout=5)
            listener.close()
            settings.socket_path.unlink(missing_ok=True)

    def test_the_executor_does_not_resend_a_crash(
        self, settings: Settings, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        lifecycle_calls: list[str] = []
        monkeypatch.setattr(socket_executor, "ensure_running", lambda _: None)
        monkeypatch.setattr(socket_executor, "stop", lambda _: lifecycle_calls.append("stop"))
        executor = SocketExecutor(settings)
        client = _ScriptedClient(DaemonCrashError("died mid-request"), Response(ok=True))
        monkeypatch.setattr(executor, "_client", client)

        with pytest.raises(DaemonCrashError) as raised:
            executor.execute(_add("Anything"))
        assert client.calls == 1, "a request the daemon had taken was sent again"
        assert lifecycle_calls == []
        assert str(settings.log_path) in str(raised.value)


class TestAFailedCommitLeavesNoFile:
    """The file is written before the commit, so a failed commit must take it back."""

    def test_the_file_is_removed_when_the_commit_fails(
        self, dispatcher: Dispatcher, settings: Settings, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def refuse(self: Session) -> None:
            raise OperationalError("COMMIT", {}, Exception("attempt to write a readonly database"))

        monkeypatch.setattr(Session, "commit", refuse)
        with pytest.raises(OperationalError):
            dispatcher.dispatch("add", _add("Request log rotation").payload)
        assert _decision_files(settings) == []


class TestTheWatcherSurvivesAnyFailure:
    def test_a_database_error_does_not_end_the_thread(self, settings: Settings) -> None:
        # The observed traceback: `sqlite3.OperationalError` is not a DocirError,
        # so the watcher's guard let it through and the thread died.
        executor = _CountingExecutor(fail=OperationalError("INSERT", {}, Exception("readonly")))
        watcher = DocsWatcher(settings, executor)
        batches = [{(Change.modified, "/docs/a.md")}, {(Change.modified, "/docs/b.md")}]
        watcher._changes = lambda: iter(batches)  # type: ignore[method-assign]
        watcher._run()
        assert executor.calls == 2, "the watcher stopped after the first failure"


class _CountingExecutor(RequestExecutor):
    def __init__(self, *, fail: Exception | None = None) -> None:
        self.calls = 0
        self._fail = fail

    def execute(self, request: Request) -> Response:
        self.calls += 1
        if self._fail is not None:
            raise self._fail
        return Response(ok=True, data={})


class _ExplodingExecutor(RequestExecutor):
    def execute(self, request: Request) -> Response:
        raise RuntimeError("attempt to write a readonly database")


class _BlockingExecutor(RequestExecutor):
    def __init__(self) -> None:
        self.release = threading.Event()
        self.started_and_released = False

    def execute(self, request: Request) -> Response:
        self.release.wait(timeout=5)
        self.started_and_released = True
        return Response(ok=True)


class _ScriptedClient:
    def __init__(self, *outcomes: BaseException | Response) -> None:
        self._outcomes = list(outcomes)
        self.calls = 0

    def send(self, request: Request) -> Response:
        self.calls += 1
        outcome = self._outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome
