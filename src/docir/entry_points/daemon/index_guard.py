"""Refuse to serve from an index file that is no longer the one at the path.

The index is derived and gitignored, so deleting it is ordinary — `git clean
-fdX`, or by hand, as the README invites. The daemon outlives that: its pooled
SQLite connections keep the deleted file open, so it answered reads from an
index nobody could see and refused every write with `attempt to write a
readonly database`. An `add` wrote its file first and died at the commit, and
the resend that followed wrote it again under a second id (issue-d75df898a99a).

So the daemon remembers which file it opened — device and inode, the identity a
delete-and-recreate changes and an in-place write does not — and compares it
before every request, its own watcher's included. A mismatch is refused
*unexecuted*, which is what lets the client answer it the way it answers a
stale socket: replace the daemon, whose fresh container rebuilds the index from
the files, and send the request again. Nothing here repairs the index in place;
the daemon is disposable, and a new one is the rebuild.
"""

from __future__ import annotations

import os

from docir.config.settings import Settings
from docir.platform.errors import DaemonIndexReplacedError
from docir.platform.transport.messages import Request, RequestExecutor, Response


def index_identity(settings: Settings) -> tuple[int, int] | None:
    """The device and inode of the index file, or ``None`` when there is none."""
    try:
        stat = os.stat(settings.db_path)
    except OSError:
        return None
    return (stat.st_dev, stat.st_ino)


class IndexIdentityGuard(RequestExecutor):
    """Runs a request only while the index file is the one the daemon opened.

    Constructed after the container has opened the index, so the identity it
    records is the file the engine's connections hold.
    """

    def __init__(self, settings: Settings, inner: RequestExecutor) -> None:
        self._settings = settings
        self._inner = inner
        self._opened = index_identity(settings)

    def execute(self, request: Request) -> Response:
        if index_identity(self._settings) != self._opened:
            return Response(
                ok=False,
                error={
                    "type": DaemonIndexReplacedError.__name__,
                    "message": (
                        f"the index at {self._settings.db_path} was deleted or replaced "
                        "after this daemon opened it, so it was not used; the next "
                        "command replaces the daemon, which rebuilds it from the files"
                    ),
                    "exit_code": DaemonIndexReplacedError.exit_code,
                },
            )
        return self._inner.execute(request)
