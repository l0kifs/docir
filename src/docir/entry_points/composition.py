"""The composition root — wires infrastructure adapters into the use cases.

This is the one module that imports across every layer. It builds the object
graph (engine, migrations, embedder, scheduler, repositories, services,
dispatcher) and hands back a :class:`Container`. Nothing else in the codebase
constructs infrastructure adapters directly.
"""

from __future__ import annotations

import importlib.util
import os
import warnings
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from docir import __version__
from docir.config.settings import (
    STORE_CONFIG_FILENAME,
    Settings,
    embed_threads,
    enclosing_project_home,
    model_cache_home,
)
from docir.entry_points.dispatch import Dispatcher
from docir.entry_points.federation import FederatedDispatcher, Reader
from docir.modules.agents.api import InstalledFile, UpdateRequest, build_agent_service
from docir.modules.documents.api import (
    ID_STYLES,
    PROFILE_NAMES,
    ConformanceReport,
    DocumentService,
    MaintenanceService,
    ReindexResult,
    check_schema_conformance,
    load_schema,
    render_schema_yaml,
)
from docir.modules.indexing.api import EmbeddingScheduler, build_scheduler
from docir.modules.tags.api import TagService
from docir.platform.clock import Clock, SystemClock
from docir.platform.embedding import Embedder
from docir.platform.embedding.catalogue import DEFAULT_EMBED_MODEL, VERIFIED_EMBED_MODELS
from docir.platform.embedding.deterministic import DeterministicEmbedder
from docir.platform.errors import DocirError, SchemaError
from docir.platform.filesystem.code_matcher import RepositoryCodeMatcher
from docir.platform.filesystem.git_history import GitFileHistory
from docir.platform.filesystem.markdown_store import MarkdownDocumentFileStore
from docir.platform.filesystem.schema_store import YamlSchemaFileStore
from docir.platform.filesystem.tag_store import YamlTagFileStore
from docir.platform.persistence.unit_of_work import UnitOfWork
from docir.platform.transport.messages import Request, RequestExecutor, Response

# SQLAlchemy and Alembic are ~360ms of import, and a command that never builds a
# container never needs them — which is *every* command in daemon mode, where the
# CLI is a socket client (issue-9509f9fa3631). They are therefore imported inside
# the functions that construct an engine, and the annotation-only name here is
# resolved by the type checker rather than at runtime.
if TYPE_CHECKING:
    from sqlalchemy import Engine

#: Environment variable selecting the embedder implementation. Unset means the
#: real model; ``deterministic`` selects the dependency-free hashing embedder.
EMBEDDER_ENV = "DOCIR_EMBEDDER"

#: The id style ``docir init`` writes when the caller does not choose one.
#: ``random`` rather than the schema-level fallback: ``init`` scopes docs to a
#: *repository*, which is exactly where two branches can each mint ``adr-0007``
#: and only collide at merge. Readable numbers stay one flag away.
DEFAULT_INIT_ID_STYLE = "random"


@dataclass
class Container:
    """The wired application object graph plus the resources it owns."""

    settings: Settings
    #: The federated wrapper, not the bare dispatcher: reads fan out to declared
    #: peers and everything else delegates unchanged (adr-fb938175f72a). With no
    #: peers declared it is a pass-through.
    dispatcher: FederatedDispatcher
    scheduler: EmbeddingScheduler
    engine: Engine
    #: The embedder actually built, not the one requested. `build_embedder`
    #: falls back when fastembed is missing, so anything reporting the
    #: configuration (benchmarks) must read the resolved object, not the env var.
    embedder: Embedder
    #: What :func:`_bootstrap_index` rebuilt while opening the store, or ``None``
    #: when there was nothing to rebuild — which is every ordinary open. Carried
    #: rather than printed here so the one caller with a human on the other end
    #: can say so and the daemon can stay quiet.
    bootstrapped: ReindexResult | None = None

    def close(self) -> None:
        """Stop the scheduler and dispose of the database engine."""
        self.scheduler.stop()
        self.engine.dispose()


class InProcessExecutor(RequestExecutor):
    """Dispatches requests directly against the local use-case services.

    Typed to :class:`Reader` rather than :class:`Dispatcher` because the
    federated wrapper is what the container hands over; the executor only ever
    calls ``dispatch``.
    """

    def __init__(self, dispatcher: Reader) -> None:
        self._dispatcher = dispatcher

    def execute(self, request: Request) -> Response:
        try:
            data = self._dispatcher.dispatch(request.command, request.payload)
            return Response(ok=True, data=data)
        except DocirError as exc:
            return Response(
                ok=False,
                error={
                    "type": type(exc).__name__,
                    "message": str(exc),
                    "exit_code": exc.exit_code,
                },
            )


def verify_embed_model(model_name: str | None) -> None:
    """Check a schema's ``embed_model:`` names a real model, and warn if unvetted.

    A recommendation, not a gate (see
    :mod:`docir.platform.embedding.catalogue`). A verified name returns
    silently and — the reason the fast path is written first — without importing
    ``fastembed`` at all, which is most of a cold start. Any other name is
    checked against what ``fastembed`` actually supports: known but unmeasured
    is accepted with one warning, and a name nothing supports is refused here
    rather than at first use, which is the scheduler thread, where a swallowed
    exception leaves a daemon that looks healthy and has stopped embedding.

    The warning is worth its noise because the failure it describes is silent:
    a model trained on asymmetric query/passage prefixes will embed, rank and
    score below its own published numbers with no finding to name it.
    """
    if model_name is None or model_name in VERIFIED_EMBED_MODELS:
        return
    try:
        from fastembed import TextEmbedding
    except ImportError:  # pragma: no cover - dependency is required
        return
    supported = {str(entry["model"]) for entry in TextEmbedding.list_supported_models()}
    if model_name not in supported:
        verified = ", ".join(VERIFIED_EMBED_MODELS)
        raise SchemaError(
            f"embed_model {model_name!r} is not a model fastembed supports; "
            f"docir has measured: {verified} — any other fastembed model is "
            f"accepted with a warning"
        )
    warnings.warn(
        f"embed_model {model_name!r} is supported by fastembed but not measured by docir: "
        "`docir context` treats queries and documents identically, so a model trained on "
        "asymmetric query/passage prefixes will rank below its published numbers. "
        "Run benchmarks/run.py against your corpus before trusting it.",
        RuntimeWarning,
        stacklevel=2,
    )


def build_embedder(model_name: str | None = None) -> Embedder:
    """Pick the embedder: the real model unless asked for, or unable to, do otherwise.

    ``model_name`` is the store's ``embed_model:`` schema key, or ``None`` for
    the default. It is validated when the schema loads, so an unsupported name
    never reaches here — which is the point: the alternative failed inside
    ``TextEmbedding`` on first use, in the scheduler thread, where a swallowed
    exception leaves a daemon that looks healthy and has stopped embedding.

    ``fastembed`` is a hard dependency and the default, because the hashing
    embedder scores shared vocabulary rather than meaning — with it, ``docir
    context`` is barely distinguishable from plain full-text search (see
    ``benchmarks/``). ``DOCIR_EMBEDDER=deterministic`` opts out, which is what
    the test suite does to stay hermetic and model-free.

    If the dependency is somehow absent, fall back rather than refuse to run: a
    weaker index beats no CLI at all. Vectors record which model produced them,
    so switching back and forth re-embeds instead of comparing across spaces.
    """
    choice = os.environ.get(EMBEDDER_ENV, "").lower()
    if choice in ("deterministic", "hash"):
        return DeterministicEmbedder()
    verify_embed_model(model_name)
    if importlib.util.find_spec("fastembed") is None:
        warnings.warn(
            "fastembed is not installed, falling back to the hashing embedder: "
            "`docir context` will match on shared words rather than meaning. "
            "Reinstall docir, or set DOCIR_EMBEDDER=deterministic to silence this.",
            RuntimeWarning,
            stacklevel=2,
        )
        return DeterministicEmbedder()
    from docir.platform.embedding.fastembed import FastEmbedEmbedder

    return FastEmbedEmbedder(
        model_name or DEFAULT_EMBED_MODEL,
        cache_dir=model_cache_home(),
        threads=embed_threads(),
    )


def active_embedder_id(model_name: str | None = None) -> str:
    """The ``model_id`` a command would embed with, without loading the model.

    Goes through :func:`build_embedder` rather than repeating its branch: the
    two disagreeing would make ``self status`` report a model no read actually
    uses. Cheap because both embedders load lazily — constructing one costs no
    download and no ONNX session.
    """
    return build_embedder(model_name).model_id


def build_container(
    settings: Settings,
    *,
    background_embeddings: bool,
    clock: Clock | None = None,
    expand_mentions: bool = True,
) -> Container:
    """Construct the full object graph for one process.

    ``clock`` is injectable so tests can freeze the date; production passes the
    default :class:`SystemClock`.

    ``expand_mentions`` decides whether `context` expansion follows the derived
    mention graph as well as the authored one. On by default, measured; the
    parameter remains so ``benchmarks/mentions.py`` can build both object graphs
    in one run — the rule adr-ab9c454b760c set for anything that moves ranking.
    """
    from docir.platform.persistence.engine import (
        create_index_engine,
        create_session_factory,
        run_migrations,
    )
    from docir.platform.persistence.sqlalchemy_uow import SqlAlchemyUnitOfWork

    settings.ensure_directories()
    run_migrations(settings.database_url)

    schema = load_schema(settings.schema_path)
    engine = create_index_engine(settings.database_url)
    session_factory = create_session_factory(engine)

    def uow_factory() -> UnitOfWork:
        return SqlAlchemyUnitOfWork(session_factory)

    embedder = build_embedder(schema.embed_model)
    scheduler = build_scheduler(uow_factory, embedder, background=background_embeddings)

    file_store = MarkdownDocumentFileStore(settings.docs_root)
    tag_file_store = YamlTagFileStore(settings.tags_path)
    clock = clock or SystemClock()
    # No repository above the store means no tree to resolve a `code` glob
    # against; the check that reads this is skipped rather than reporting every
    # pattern in a global store as missing.
    code_root = settings.code_root
    code_matcher = None if code_root is None else RepositoryCodeMatcher(code_root)
    # Same condition, different question: which of two colliding files arrived
    # later. Only `check --fix` reads it, and only when a collision exists, so a
    # store outside a repository simply falls through to its next tiebreak.
    history = None if code_root is None else GitFileHistory(settings.docs_root)

    document_service = DocumentService(
        uow_factory,
        file_store,
        scheduler,
        embedder,
        clock,
        schema,
        code_matcher=code_matcher,
        expand_mentions=expand_mentions,
    )
    tag_service = TagService(uow_factory, tag_file_store, file_store)
    maintenance_service = MaintenanceService(
        uow_factory,
        file_store,
        tag_file_store,
        scheduler,
        embedder,
        schema,
        clock,
        __version__,
        code_matcher,
        history,
        YamlSchemaFileStore(settings.schema_path),
    )
    dispatcher = Dispatcher(document_service, tag_service, maintenance_service, clock)
    bootstrapped = _bootstrap_index(
        maintenance_service, scheduler, background=background_embeddings
    )

    def open_peer(home: Path) -> tuple[Reader | None, str]:
        return build_peer_reader(home, embedder=embedder, clock=clock)

    return Container(
        settings=settings,
        dispatcher=FederatedDispatcher(dispatcher, settings.home, open_peer),
        scheduler=scheduler,
        engine=engine,
        embedder=embedder,
        bootstrapped=bootstrapped,
    )


def _bootstrap_index(
    maintenance: MaintenanceService,
    scheduler: EmbeddingScheduler,
    *,
    background: bool,
) -> ReindexResult | None:
    """Build the index when the store has files and no projection of them.

    `.docir/docs/` is committed and the index is gitignored, so a fresh clone
    and every new `git worktree` open a store whose every read answers nothing
    and whose every write reports the document missing. Nothing built it: the
    daemon's watcher rebuilds what *changes*, and an untouched checkout changes
    nothing, so the state persisted until somebody ran `docir reindex`
    (issue-e5a0cb196607).

    The condition is `index_is_empty`, the same comparison behind `check`'s and
    `doctor`'s `empty-index` — so a store that is merely *behind* is untouched
    and stays their business. The bootstrap asks it again under the write
    lock, so of two first commands only one builds (GitHub #42). The rebuild
    is safe for the reason the whole architecture rests on: the files are
    canonical and the index is derived, so it can only make the two agree, and
    it writes no markdown.

    It is affordable because it defers the vectors — ~0.9s against ~70s on this
    repository's 191 documents — and :meth:`MaintenanceService.bootstrap`
    documents what that leaves pending. The wake is conditional for the same
    reason: a background scheduler has a worker to start, while waking a
    synchronous one means draining inline, which is the cost this avoids.

    Peers do not come through here. `build_peer_reader` opens them read-only,
    and a federated read that rebuilt somebody else's index would make a read
    a write in a repository nobody asked us to touch.
    """
    result = maintenance.bootstrap()
    if result is not None and background:
        scheduler.wake()
    return result


def peer_status(home: Path) -> str:
    """Why a peer store cannot be read, or ``""`` when it can.

    One implementation, two callers: the reader factory refuses to open an
    unreadable peer, and the CLI warns about it before dispatching (the daemon's
    own stderr is a log nobody reads — the same reason the schema notice is
    emitted client-side). Two copies of "is this peer usable?" would answer
    differently the first time one of them learned about a new failure.
    """
    if not home.is_dir():
        return "no such store"
    settings = Settings.resolve(home)
    if not settings.db_path.is_file():
        return "no index — run `docir reindex` in that store"
    if not settings.schema_path.is_file():
        return f"no {settings.schema_path.name}"
    return _peer_schema_status(settings.db_path)


def _peer_schema_status(db_path: Path) -> str:
    """Why a peer's index schema is unusable by this build, or ``""``.

    A peer is opened read-only and never migrated — it is someone else's
    repository — so its index can be at any revision this or any other docir
    ever shipped. Reads assumed the current one, and every table or column a
    migration added was one an older peer did not have: `mentions` (0008) took
    down `context` and `get` with ``no such table``, and `document_code.digest`
    (0007) took down every hydrate, which is `query` as well. One un-reindexed
    repository became an outage for everyone pointing at it.

    Guarding each column as it was added did work and did not scale: the next
    migration reintroduces the bug by default, and the guard has to be
    remembered rather than enforced. Comparing the revision instead covers every
    past and future migration with one rule.

    **Only a peer this build knows to be older is skipped.** A revision absent
    from :func:`known_revisions` is from a *newer* docir, and that direction is
    safe: every query names its columns, so a table with extra ones reads fine.
    Refusing it would make an upgrade in one repository break every repository
    that had not upgraded yet — backwards from what this protects.

    The cost is real and deliberate: upgrading docir takes every peer dark until
    each is reindexed. The message says exactly that, because the alternative
    was a stack trace that named a column.
    """
    from docir.platform.persistence.engine import head_revision, index_revision, known_revisions

    revision = index_revision(db_path)
    if revision is None:
        return "index has no schema version — run `docir reindex` in that store"
    if revision != head_revision() and revision in known_revisions():
        return (
            f"index was built at schema {revision}, this docir expects "
            f"{head_revision()} — run `docir reindex` in that store"
        )
    return ""


def build_peer_reader(home: Path, *, embedder: Embedder, clock: Clock) -> tuple[Reader | None, str]:
    """Open a peer store for reading, or say why it stayed shut.

    Deliberately **not** ``build_container``: that runs migrations and creates
    directories, and a peer is someone else's repository. The engine's URL
    carries ``mode=ro``, so SQLite refuses a write rather than docir promising
    not to attempt one — the guarantee is the database's, not this function's.

    The reader is a full :class:`Dispatcher` rather than a hand-rolled read
    surface, so a peer's ``context`` is coerced and executed by exactly the code
    the local one is; a second vocabulary here is the drift the dispatcher
    exists to prevent. The embedder is shared with the primary, so N peers still
    load one model.
    """
    from sqlalchemy.exc import SQLAlchemyError

    from docir.platform.persistence.engine import create_index_engine, create_session_factory
    from docir.platform.persistence.sqlalchemy_uow import SqlAlchemyUnitOfWork

    reason = peer_status(home)
    if reason:
        return None, reason
    settings = Settings.resolve(home)
    try:
        schema = load_schema(settings.schema_path)
        engine = create_index_engine(f"sqlite:///file:{settings.db_path}?mode=ro&uri=true")
        session_factory = create_session_factory(engine)

        def uow_factory() -> UnitOfWork:
            return SqlAlchemyUnitOfWork(session_factory)

        file_store = MarkdownDocumentFileStore(settings.docs_root)
        # An inline scheduler is never reached on a read path (only writes
        # schedule), and a write would be refused by the read-only connection
        # before it could enqueue anything.
        scheduler = build_scheduler(uow_factory, embedder, background=False)
        # A peer's `get` records nothing: its index is someone else's, and the
        # read-only connection would refuse the write anyway.
        documents = DocumentService(
            uow_factory, file_store, scheduler, embedder, clock, schema, acknowledge_reads=False
        )
        tags = TagService(uow_factory, YamlTagFileStore(settings.tags_path), file_store)
        maintenance = MaintenanceService(
            uow_factory,
            file_store,
            YamlTagFileStore(settings.tags_path),
            scheduler,
            embedder,
            schema,
            clock,
            __version__,
            None,
        )
    except (DocirError, SQLAlchemyError, OSError) as exc:
        return None, f"cannot be read ({type(exc).__name__})"
    return Dispatcher(documents, tags, maintenance), ""


def build_in_process_executor(
    settings: Settings,
) -> tuple[RequestExecutor, Container]:
    """Build an in-process executor and the container it owns (caller closes)."""
    container = build_container(settings, background_embeddings=False)
    return InProcessExecutor(container.dispatcher), container


UnitOfWorkFactory = Callable[[], UnitOfWork]


# -- store initialization (``docir init``) ----------------------------------

#: What docir gitignores inside the store: the derived index, the daemon's
#: runtime files, the release check's cached answer, and the upstream-feedback
#: drafts (adr-7144cf291b1a) — a report about docir written *here* is
#: correspondence, not corpus, and it holds the one thing in the store nobody
#: reviewed for redaction yet. Only ``docs/`` + ``docs-schema.yaml`` are
#: committed, which is the line the list is checked against: every path docir
#: writes into ``home`` belongs here, and ``test_init_store`` asserts it by
#: walking a store docir has actually written to rather than by reading this
#: text (issue-712f5bd17908).
_STORE_GITIGNORE = """\
# docir derived index + daemon runtime — rebuildable from docs/, do not commit.
index.db
index.db-journal
index.db-wal
index.db-shm
daemon.pid
daemon.log
# The release check's cached answer: this machine's, and dated.
release-check.json
# The embedding model, when this store *is* the global ~/.docir it downloads to
# (adr-78090be868ec). 64 MB, per-machine, and re-fetchable.
models/
# Drafted upstream bug reports, awaiting a human's review — never committed.
feedback/
"""


#: The store's committed settings, written by ``init`` and topped up by
#: ``self upgrade``. It is the store's *answer*, not docir's default — which is
#: why the value is written out rather than left implicit, and why a store that
#: sets it to ``false`` keeps that through both commands.
#:
#: Creating a store is the act that opts into the one network call docir makes
#: (adr-a555ee6bc484 keeps it from happening unasked). Recording the answer here
#: rather than in each person's shell is what makes it a decision the team takes
#: once: the file is committed, so a teammate's clone and their agent inherit it,
#: and ``DOCIR_UPDATE_CHECK=0`` is how one of them opts back out.
_STORE_CONFIG = """\
# docir store settings — committed, and shared by everyone who clones this repo.
# Per-machine choices do not belong here; they are environment variables.

# Tell this store's readers when a newer docir has been published. The daemon
# then asks PyPI at most once a day (docir's only network call) and each command
# prints at most one line about it. `DOCIR_UPDATE_CHECK=0` overrides it for one
# shell; a CI run never checks.
update_check: true
"""


def refresh_store_config(home: Path) -> tuple[str, ...]:
    """Add the settings this build writes that ``home``'s config lacks.

    The same contract as :func:`refresh_store_gitignore`, for the same reason: a
    store created before a setting existed should gain it on the upgrade its
    owner runs anyway, and a store that has answered the question already keeps
    its answer. So this **appends and never rewrites** — a key already present,
    whatever its value, is a decision somebody took.
    """
    path = home / STORE_CONFIG_FILENAME
    existing = path.read_text(encoding="utf-8") if path.exists() else ""
    if not existing.strip():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(_STORE_CONFIG, encoding="utf-8")
        return _config_keys(_STORE_CONFIG)
    declared = set(_config_keys(existing))
    missing = tuple(key for key in _config_keys(_STORE_CONFIG) if key not in declared)
    if not missing:
        return ()
    block = "".join(f"{key}: true\n" for key in missing)
    path.write_text(f"{existing.rstrip()}\n\n{block}", encoding="utf-8")
    return missing


def _config_keys(text: str) -> tuple[str, ...]:
    """The top-level keys a store config declares.

    Read as text rather than as YAML on purpose: this decides what to *append*
    to a file a person may have commented, and a parse-and-dump round trip is how
    those comments get deleted by a command that was asked to add one line.
    """
    keys = []
    for line in text.splitlines():
        if not line or line.startswith((" ", "\t", "#")):
            continue
        key, separator, _ = line.partition(":")
        if separator and key.strip():
            keys.append(key.strip())
    return tuple(keys)


def _gitignore_entries(text: str) -> tuple[str, ...]:
    """The patterns a gitignore declares — its lines, less blanks and comments."""
    return tuple(
        line.strip()
        for line in text.splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    )


def refresh_store_gitignore(home: Path, *, version: str = __version__) -> tuple[str, ...]:
    """Add the entries this build generates that ``home``'s gitignore lacks.

    A store's ``.gitignore`` is written once, by the ``init`` that created it,
    and every entry docir has added since lands only in stores created after it
    — so the guarantee the file states ("only ``docs/`` + ``docs-schema.yaml``
    are committed") decays with the store's age rather than with anything its
    owner did. `feedback/` is the case that cost something: the drafts an agent
    writes there are the one thing in the store nobody has reviewed for
    redaction, and in a store predating the entry the first one shows up as
    untracked, one ``git add -A`` from being committed (issue-712f5bd17908).

    Missing entries are **appended, not rewritten over**. `init --force`
    regenerates the file because the caller asked for exactly that; `self
    upgrade` is routine, and a store's ignore file is somewhere people add their
    own lines, so replacing it with the constant would delete work nobody was
    asked about — the defect `--force` already grew a second flag to avoid for
    the schema. Appending converges on the same set from any starting point and
    is idempotent, which rewriting is not.

    Returns the patterns it added, empty when there was nothing to add.
    """
    path = home / ".gitignore"
    try:
        existing = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        # A store that never ran `init` — a global `~/.docir` grown by first
        # use. Writing the file costs nothing outside a repository and is the
        # whole point inside one.
        path.write_text(_STORE_GITIGNORE, encoding="utf-8")
        return _gitignore_entries(_STORE_GITIGNORE)
    declared = set(_gitignore_entries(existing))
    missing = tuple(
        entry for entry in _gitignore_entries(_STORE_GITIGNORE) if entry not in declared
    )
    if not missing:
        return ()
    separator = "" if existing.endswith("\n") or not existing else "\n"
    added = "".join(f"{entry}\n" for entry in missing)
    header = (
        f"# Added by docir {version}: files docir writes here that this store did not ignore yet."
    )
    # One header per version, not per run. Two releases that each add an entry
    # each say so, which is the point; one version saying it twice is noise in a
    # committed file, and it happens whenever a store is upgraded again before
    # the next release.
    banner = "" if header in existing else f"{header}\n"
    path.write_text(f"{existing}{separator}{banner}{added}", encoding="utf-8")
    return missing


@dataclass(frozen=True)
class SchemaValidation:
    """The outcome of ``docir schema validate`` — the file, and what it costs.

    Two answers in one object because they are two halves of one question.
    Whether the file parses is a property of the file; whether the corpus still
    fits it is a property of the pair, and it is the half that used to go
    unreported at exactly the moment it mattered (issue-3678c897295f).
    """

    path: Path
    types: int
    corpus: ConformanceReport


def validate_schema(settings: Settings) -> SchemaValidation:
    """Load the schema and measure the documents on disk against it.

    Deliberately builds no container: ``build_container`` opens an engine and
    runs migrations, and this command has to stay reachable for a store too
    broken to start. The file store is the only adapter it needs, and reading
    files is all it does.
    """
    schema = load_schema(settings.schema_path)
    # The command run immediately after editing the key has to be the one that
    # checks it; the loader cannot, since answering costs a fastembed import.
    verify_embed_model(schema.embed_model)
    corpus = check_schema_conformance(schema, MarkdownDocumentFileStore(settings.docs_root))
    return SchemaValidation(path=settings.schema_path, types=len(schema.types), corpus=corpus)


@dataclass(frozen=True)
class InitResult:
    """The outcome of ``docir init`` — where the store is and what was written."""

    home: Path
    profiles: tuple[str, ...]
    schema_written: bool
    gitignore_written: bool
    #: Whether this run wrote the store's ``config.yaml`` (or added a key to it).
    config_written: bool = False
    id_style: str = DEFAULT_INIT_ID_STYLE
    #: ``--force`` was given but the existing schema had been customised, so it
    #: was kept. Not an error: the caller asked to regenerate the store's files
    #: and got everything that is safe to regenerate.
    schema_preserved: bool = False
    #: A project store that already exists above this one, if any. The new store
    #: shadows it for every command run beneath it, which is legitimate (a
    #: monorepo subproject) and easy to do by accident, so it is reported rather
    #: than refused.
    enclosing_home: Path | None = None


def initialize_store(
    settings: Settings,
    *,
    profiles: tuple[str, ...] = (),
    force: bool = False,
    force_schema: bool = False,
    id_style: str = DEFAULT_INIT_ID_STYLE,
) -> InitResult:
    """Create/validate a docir store at ``settings.home`` (the ``docir init`` core).

    Writes a ``docs-schema.yaml`` (default, or with the requested ``profiles``)
    and a ``.gitignore`` for the derived index, ensures the directory layout, and
    runs migrations — the same startup path every command uses, so an initialized
    store is immediately valid. Existing files are preserved unless ``force``.

    The two files are **not** equally replaceable, so ``force`` no longer treats
    them the same. The ``.gitignore`` is a constant this module generates: losing
    it costs nothing. The schema is the one file in the store that cannot be
    reconstructed from the documents — every type, status and cadence a person
    decided on lives only there. So ``force`` overwrites a schema only while it
    still matches what ``init`` would generate; once it has been customised,
    replacing it takes ``force_schema`` as well. Re-running ``init --force`` to
    refresh the ``.gitignore`` used to destroy that work silently.
    """
    unknown = [name for name in profiles if name not in PROFILE_NAMES]
    if unknown:
        available = ", ".join(PROFILE_NAMES)
        raise SchemaError(f"unknown profile(s): {', '.join(unknown)}; available: {available}")
    if id_style not in ID_STYLES:
        raise SchemaError(f"unknown id_style {id_style!r}; available: {', '.join(ID_STYLES)}")

    # Before creating anything: a store above this one is about to be shadowed
    # for every command run beneath it, and nothing used to say so.
    enclosing = enclosing_project_home(settings.home)

    settings.ensure_directories()

    schema_path = settings.schema_path
    generated = render_schema_yaml(profiles, id_style)
    schema_written, schema_preserved = _schema_write_plan(
        schema_path, generated, force=force, force_schema=force_schema
    )
    if schema_written:
        schema_path.write_text(generated, encoding="utf-8")

    gitignore_path = settings.home / ".gitignore"
    gitignore_written = force or not gitignore_path.exists()
    if gitignore_written:
        gitignore_path.write_text(_STORE_GITIGNORE, encoding="utf-8")

    # Not regenerated by ``force``, unlike the gitignore beside it: this file
    # holds an answer somebody gave, and the gitignore holds a constant this
    # module generates. ``--force`` exists to repair the generated files.
    config_written = bool(refresh_store_config(settings.home))

    from docir.platform.persistence.engine import run_migrations

    run_migrations(settings.database_url)
    load_schema(schema_path)  # validate the merged core + profiles (raises SchemaError)
    return InitResult(
        home=settings.home,
        profiles=profiles or ("software",),
        schema_written=schema_written,
        gitignore_written=gitignore_written,
        config_written=config_written,
        id_style=id_style,
        schema_preserved=schema_preserved,
        enclosing_home=enclosing,
    )


# -- post-upgrade maintenance (``docir self upgrade``) -----------------------

#: Runs one dispatcher command and returns its data (the CLI supplies the
#: error handling, so this module never decides an exit code).
CommandRunner = Callable[[str, dict[str, object]], object]


@dataclass(frozen=True)
class UpgradeResult:
    """What ``docir self upgrade`` did, in the order it did it."""

    version: str
    reindex: dict[str, object]
    agents: tuple[InstalledFile, ...]
    findings: tuple[dict[str, object], ...]
    #: The version that ran the package step, when one ran and handed off to
    #: this process. ``None`` means the package was left alone — a store-only
    #: resync, or an environment docir does not own.
    upgraded_from: str | None = None
    #: Ignore patterns this build generates that the store's ``.gitignore`` was
    #: missing, and now carries. Empty is the ordinary case.
    gitignore_added: tuple[str, ...] = ()
    #: Settings this build writes that the store's ``config.yaml`` was missing.
    config_added: tuple[str, ...] = ()


def upgrade_store(
    run: CommandRunner,
    *,
    project_root: Path,
    store_home: Path,
    version: str = __version__,
    upgraded_from: str | None = None,
) -> UpgradeResult:
    """Bring one store and its generated files in line with the running docir.

    Three commands in a fixed order, which is two more than a user should have
    to remember and exactly the sequence they had to run by hand:

    * ``reindex`` — the index is derived and gitignored, and it is the only
      writer of the schema baseline and of the version that built it, so a store
      reports no drift and no stale build until it is rebuilt. It runs in
      ``resync`` mode, which rebuilds in full only when the build stamp says
      some other version produced this index; against a store the running build
      already indexed there is nothing for a full pass to recompute, and paying
      for one cost ~60 s per 300 documents.
    * ``agent update`` — the instruction files are rendered from a template
      inside the package and stamped with the version that rendered them.
      Nothing else reports that the stamp has fallen behind.
    * the store's ``.gitignore`` — generated the same way and by the same
      module, and until this step nothing refreshed it. It is written by the
      ``init`` that created the store, so every entry docir has added since
      reached only the stores created afterwards, and the guarantee the file
      states decayed with the store's age rather than with anything its owner
      did (issue-712f5bd17908). Entries are appended, never rewritten over —
      see :func:`refresh_store_gitignore`.
    * ``check`` — **last**, so its findings describe the state the upgrade left
      behind rather than the one it started from.

    The *package* is upgraded before any of this, by a process that then hands
    off to the one it installed: everything here has to be the new build's work,
    starting with the rebuild that records which version built the index
    (adr-31aa7aa60d11). ``upgraded_from`` is what that handoff carries, and is
    ``None`` when no install happened.

    It deliberately does *not* gate the rebuild. ``upgraded_from`` knows only
    whether an install happened in *this* invocation, so it is blind to a docir
    upgraded out of band — ``uv tool upgrade docir`` and then ``self upgrade``,
    which finds the package current — and would skip the full pass that new
    build needs. The stamp in the index answers the question directly, and in
    both directions.
    """
    reindex = run("reindex", {"resync": True})
    setup = build_agent_service(version).update(
        UpdateRequest(project_root=project_root, global_root=Path.home())
    )
    gitignore_added = refresh_store_gitignore(store_home, version=version)
    config_added = refresh_store_config(store_home)
    findings = run("check", {})
    return UpgradeResult(
        version=version,
        reindex=_as_mapping(reindex),
        agents=setup.files,
        findings=tuple(
            _as_mapping(item) for item in (findings if isinstance(findings, list) else [])
        ),
        upgraded_from=upgraded_from,
        gitignore_added=gitignore_added,
        config_added=config_added,
    )


def _as_mapping(value: object) -> dict[str, object]:
    """A response payload as a plain mapping (the wire type is ``object``)."""
    if not isinstance(value, dict):
        return {}
    return {str(key): item for key, item in value.items()}


def _schema_write_plan(
    schema_path: Path, generated: str, *, force: bool, force_schema: bool
) -> tuple[bool, bool]:
    """``(write_it, preserved_a_customised_one)`` for ``init``'s schema write.

    The two files ``init`` writes are not equally replaceable. The ``.gitignore``
    is a constant this module generates, so losing it costs nothing. The schema
    is the one file in the store that cannot be reconstructed from the
    documents — every type, status and cadence a person decided on lives only
    there — and ``--force`` used to replace both under one flag, so re-running
    ``init`` to refresh the gitignore destroyed that work silently.

    A customised schema is therefore **skipped rather than refused**: the caller
    asked to regenerate the store's files and gets everything safe to
    regenerate, with ``schema_preserved`` saying what was left alone. Raising
    instead would abort before the gitignore was written, which is the one thing
    they could still have had.
    """
    if not schema_path.exists():
        return True, False
    if force_schema:
        # Stands alone: it names the schema specifically, so requiring --force
        # as well meant the more precise flag silently did nothing. Someone
        # replacing the schema should not have to regenerate the gitignore too.
        return True, False
    if not force:
        return False, False
    if schema_path.read_text(encoding="utf-8") == generated:
        return True, False  # identical bytes: rewriting loses nothing
    return False, True
