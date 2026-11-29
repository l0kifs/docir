---
paths:
  - "src/docir/entry_points/daemon/**"
  - "src/docir/platform/transport/**"
---

# The daemon and the socket transport

The daemon is a cache for a warm model and a lock for SQLite, nothing else. Every rule here exists because a stale or half-dead daemon imitates a healthy one.

- **The daemon socket path is derived, short, and outside `DOCIR_HOME`** — `Path(tempfile.gettempdir())
  / f"docir-{sha1(home)[:12]}.sock"`. A deep home path would blow past the ~104-char `AF_UNIX` limit,
  so the socket cannot live under it; the hash keeps it stable per installation. The pid and log files
  *do* live under `DOCIR_HOME`.

- **Reaching the socket and waiting for the reply are timed separately, and only one of them
  is retryable.** `_CONNECT_TIMEOUT` (5s, `platform/transport/client.py`) covers the connect;
  a local `AF_UNIX` connect succeeds at once or not at all. The reply is covered by
  `settings.request_timeout` (300s, `DOCIR_REQUEST_TIMEOUT`), because it only arrives after
  the daemon has done the work and one request can be a whole `reindex`. One shared timeout
  meant every command slower than 5s failed while the daemon completed it — `reindex` over
  65 documents takes ~10s. The two failures are then **different exceptions on purpose**: a
  refused connect is a `DaemonError`, the request never landed, and `SocketExecutor` respawns
  and resends it; an unanswered reply is a `DaemonTimeoutError` and is **never** resent,
  because the daemon still has it and the old blanket retry killed it mid-transaction and ran
  the command twice (for `add`, a second document). Do not collapse either pair back together.

- **The reply timeout bounds silence, not work — the daemon keepalives while it runs
  (adr-56d29d521620).** A reply is one or more frames: zero or more `{"keepalive": true}`,
  then exactly one response; the client discards keepalives and each frame re-arms the
  socket, so the budget is never a deadline on the work. It has to be, because
  `docir self upgrade` always runs the *full* resync — the package step is what makes the
  build stamp unequal — which re-embedded every vector at 58.4s per 315 documents until
  issue-77dd42e3a03a keyed each on its own inputs, and still does whenever the model or the
  chunking moves. A flat 300s
  meant that past ~1,500 documents the upgrade could not finish, failing after the package
  was already replaced and before `agent update` and `check`. **Do not "simplify" this back
  to a single reply read, and do not answer a slow corpus with a bigger number** — that was
  the advice the old error message gave, and it asks the user to predict an embedding time.
  Two details are load-bearing: the request runs on a worker thread (safe because the watcher
  already executes off the main thread through the same `SerializingExecutor`), and the
  worker's exception is **re-raised**, not turned into an `ok=False` — the connection closing
  without a reply is what tells `SocketExecutor` the daemon is broken. A client that gave up
  only stops the keepalives; the work is one transaction and is never abandoned halfway.

- **A request the daemon took is never resent; one it refused unexecuted is
  (issue-d75df898a99a).** The server sends a keepalive the moment it has read a request,
  before running any of it. A close with no frame means it never ran — a plain `DaemonError`,
  respawned and resent. A close *after* that frame is a `DaemonCrashError` and is not: it
  used to read as "never landed", and when the index had been deleted under the daemon, an
  `add` wrote its file, died at the commit, and the resend wrote it again under a second id.
  The daemon is the one that can tell, so it checks: `IndexIdentityGuard` records the device
  and inode of the index the container opened and refuses any request once the file at the
  path differs (`rm index.db*`, `git clean -fdX`), *before* running it, as a
  `DaemonIndexReplacedError` response — the one `ok=False` `SocketExecutor` answers by
  replacing the daemon and resending, since the replacement rebuilds the index from the
  files. The guard sits inside the `SerializingExecutor`, so the watcher's reindex is refused
  the same way, and the watcher survives *any* exception, not only a `DocirError` — a
  database error is what ended it. Backstop: a create whose commit fails deletes the file it
  just wrote, so nothing a rebuild can index outlives a refused `add`. Consequence: an
  unhandled daemon crash is now an error the user sees rather than a silent respawn — which
  is honest, and also exposes whatever the resend used to hide.

- **The daemon watches `docs/` and reindexes what changes, and both halves of that
  are load-bearing.** Hand-editing is *permitted* (the README's by-hand table), so the
  window between an edit and a `reindex` was one where every read answered from a stale
  index and nothing said so. It is safe to automate only because the files are canonical:
  `reindex` writes no markdown, so it can only make the index agree with them — which is
  why it defaults on (`DOCIR_WATCH=0` opts out) rather than being a flag. Two details are
  easy to undo by accident: the watcher and the socket server share **one**
  `SerializingExecutor`, wrapped once in `_run_server`, because the server serializes
  clients but the watcher is a second writer and SQLite has one — two wrappers would each
  be internally consistent and collectively useless. And `DocsWatcher._reindex` swallows
  failures on purpose: a half-written file is normal (editors save in two steps) and the
  next batch fixes it, while an exception would end the thread silently, leaving a daemon
  that looks healthy and has stopped watching. `is_document` includes `tags.yaml`, which
  is canonical and hand-editable but not markdown; filtering on `.md` alone leaves a
  renamed tag unindexed while every document that used it reindexes fine.

- **The daemon is disposable and respawned** by the client (`entry_points/daemon/lifecycle.py`); it
  self-shuts-down after an idle timeout. It is spawned as a detached `python -m docir daemon serve`,
  so `src/docir/__main__.py → entry_points.cli.app:main` and the hidden `daemon serve` command must
  keep working. `daemon serve` builds a container with `background_embeddings=True`.

- **The pid file records a code stamp, and a daemon that does not match is replaced.** A
  daemon loads docir once and lives on, so after an upgrade or an edit to `src/` it kept
  answering from the old code — and a stale answer imitates a correct one (`docir check`
  reported 117 cycles while `--no-daemon` reported 0). `CodeStamp` is `__version__` **plus the
  newest mtime across the package's `.py` files**; the version alone cannot see a source edit,
  since nothing bumps it between commits. `ensure_running` stops and respawns on a mismatch.
  Two details are load-bearing: `current_stamp()` is `@cache`d, because the daemon must report
  the build it *started with*, not what is on disk now; and `stop()` waits for the process to
  exit, because its teardown clears the pid file and unlinks the socket, which a
  freshly-spawned replacement would otherwise lose. A bare-integer pid file (written before
  the stamp existed) reads as an unknown build, which never matches — correctly, that daemon
  predates the check.

- **The store's schema rides in the pid file too, for the same reason** (issue-c2e8ce341a00).
  `build_container` resolves `docs-schema.yaml` once and the daemon holds one container, so an
  edit was honoured in process and ignored over the socket until the daemon idled out — a
  declared check went unreported, and Tier 0 refused a write the file had come to permit,
  silently and in both directions. `write_pid` records a digest the caller takes **before** the
  container loads the file: recording it afterwards would stamp a schema the daemon may not be
  serving, which is this bug in miniature, while reading early can only cost one extra respawn.
  A pid file with no digest never matches, like an unknown build. `daemon status` and `doctor`
  report it apart from stale code, because "stale code" sends the reader to `src/` for a change
  that is in their store.
