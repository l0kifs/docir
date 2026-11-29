"""Maps command names + payloads onto the use-case services.

The dispatcher is the single place that knows the command vocabulary and how to
(de)serialize DTOs. Both the in-process executor and the daemon server run
requests through it, so the wire contract and the local contract can never
drift apart.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import asdict

from docir.modules.documents.api import (
    DEFAULT_CONTEXT_EXPAND,
    AddDocumentRequest,
    BenchRequest,
    BenchTask,
    ContextRequest,
    DocumentService,
    MaintenanceService,
    QueryRequest,
    SearchRequest,
    UpdateDocumentRequest,
)
from docir.modules.release.api import describe_deprecations
from docir.modules.tags.api import DEFAULT_TAG_PAGE, TagService
from docir.platform.clock import Clock, SystemClock
from docir.platform.errors import DocirError, ValidationError

Payload = dict[str, object]
Handler = Callable[[Payload], object]

#: ``get`` payload key: ``False`` reads without recording the read as seen by a
#: caller (``acknowledged_hash``). For a reader that is nobody's eyes — ``docir
#: build`` renders every body into a site — so it cannot license a forced
#: ``--replace-body`` over an edit no person or agent was shown. Absent is
#: ``True``: every other ``get`` hands the body to the one who asked.
ACKNOWLEDGE_KEY = "acknowledge"


class Dispatcher:
    """Routes a ``(command, payload)`` pair to the matching use case."""

    def __init__(
        self,
        documents: DocumentService,
        tags: TagService,
        maintenance: MaintenanceService,
        clock: Clock | None = None,
    ) -> None:
        self._documents = documents
        self._tags = tags
        self._maintenance = maintenance
        #: Read by ``deprecations`` alone, which asks whether a date has passed.
        #: Injected rather than reached for, like every other clock in docir, so
        #: a test can stand on the far side of a sunset without waiting for it.
        self._clock = clock or SystemClock()
        self._handlers: dict[str, Handler] = {
            "ping": self._ping,
            "add": self._add,
            "update": self._update,
            "get": self._get,
            "query": self._query,
            "search": self._search,
            "context": self._context,
            "archive": self._archive,
            "unarchive": self._unarchive,
            "delete": self._delete,
            "tag_add": self._tag_add,
            "tag_list": self._tag_list,
            "tag_rename": self._tag_rename,
            "tag_remove": self._tag_remove,
            "reindex": self._reindex,
            "check": self._check,
            "schema_drift": self._schema_drift,
            "store_status": self._store_status,
            "deprecations": self._deprecations,
            "repair": self._repair,
            "lint": self._lint,
            "bench": self._bench,
            "embed_flush": self._embed_flush,
        }

    @property
    def commands(self) -> frozenset[str]:
        """The command vocabulary, for anything that must cover all of it.

        Public because two guards depend on it — the MCP surface asserts a tool
        per command, and federation asserts which commands fan out — and a guard
        reaching into a private attribute breaks silently the day the attribute
        is renamed.
        """
        return frozenset(self._handlers)

    def dispatch(self, command: str, payload: Payload) -> object:
        handler = self._handlers.get(command)
        if handler is None:
            raise DocirError(f"unknown command {command!r}")
        return handler(payload)

    # -- handlers -----------------------------------------------------------

    def _ping(self, _payload: Payload) -> object:
        return {"pong": True}

    def _add(self, payload: Payload) -> object:
        request = AddDocumentRequest(
            type=_str(payload, "type"),
            title=_str(payload, "title"),
            description=_str(payload, "description"),
            tags=_tuple(payload, "tags"),
            related=_tuple(payload, "related"),
            body=_str(payload, "body", default=""),
            status=_opt_str(payload, "status"),
            owner=_opt_str(payload, "owner"),
            code=_tuple(payload, "code"),
            isolated=_opt_str(payload, "isolated"),
            doc_id=_opt_str(payload, "id"),
            wait_embeddings=_bool(payload, "wait_embeddings"),
        )
        return asdict(self._documents.add(request))

    def _update(self, payload: Payload) -> object:
        """Edit a document, refusing body text that no edit mode would write."""
        append_section = _opt_pair(payload, "append_section")
        replace_section = _opt_pair(payload, "replace_section")
        remove_section = _opt_str(payload, "remove_section")
        replace_body = _opt_str(payload, "replace_body")
        consumed = [
            text
            for text in (
                append_section[1] if append_section else None,
                replace_section[1] if replace_section else None,
                replace_body,
            )
            if text is not None
        ]
        _refuse_unconsumed_body(_opt_str(payload, "body") or "", consumed, remove_section)
        request = UpdateDocumentRequest(
            doc_id=_str(payload, "doc_id"),
            status=_opt_str(payload, "status"),
            set_type=_opt_str(payload, "set_type"),
            set_title=_opt_str(payload, "set_title"),
            set_description=_opt_str(payload, "set_description"),
            set_tags=_opt_tuple(payload, "set_tags"),
            set_related=_opt_tuple(payload, "set_related"),
            set_owner=_opt_str(payload, "set_owner"),
            set_code=_opt_tuple(payload, "set_code"),
            set_isolated=_opt_str(payload, "set_isolated"),
            mark_verified=_bool(payload, "mark_verified"),
            clear_verified=_bool(payload, "clear_verified"),
            append_section=append_section,
            replace_section=replace_section,
            remove_section=remove_section,
            replace_body=replace_body,
            force=_bool(payload, "force"),
            allow_transition_override=_bool(payload, "allow_transition_override"),
            wait_embeddings=_bool(payload, "wait_embeddings"),
        )
        return asdict(self._documents.update(request))

    def _get(self, payload: Payload) -> object:
        """One document, or several — the shape follows the key, not the count.

        ``doc_id`` answers with the document object, exactly as it always has.
        ``doc_ids`` answers with ``{documents, missing}``, and does so even for a
        list of one: a caller that asked in the plural gets the plural shape, so
        nothing has to branch on how many results came back. The CLI picks the
        key from how many ids were typed; every other client says which it wants.
        """
        refs = payload.get("doc_ids")
        acknowledge = bool(payload.get(ACKNOWLEDGE_KEY, True))
        if refs is None:
            view = self._documents.get(
                _str(payload, "doc_id"), _opt_str(payload, "section"), acknowledge=acknowledge
            )
            return asdict(view)
        if payload.get("doc_id") is not None:
            raise ValidationError("get takes 'doc_id' or 'doc_ids', not both")
        if payload.get("section") is not None:
            raise ValidationError(
                "'section' takes one document; with 'doc_ids' write '<id>#<heading>'"
            )
        return asdict(
            self._documents.get_many(_str_list(payload, "doc_ids"), acknowledge=acknowledge)
        )

    def _query(self, payload: Payload) -> object:
        request = QueryRequest(
            types=_tuple(payload, "types"),
            statuses=_tuple(payload, "statuses"),
            tags=_tuple(payload, "tags"),
            include_archived=_bool(payload, "include_archived"),
            include_inactive=_bool(payload, "include_inactive"),
            owner=_opt_str(payload, "owner"),
            stale_only=_bool(payload, "stale"),
            expression=_opt_str(payload, "expr"),
            code_paths=_tuple(payload, "code"),
            limit=_int(payload, "limit", default=50),
            offset=_int(payload, "offset", default=0),
        )
        return [asdict(view) for view in self._documents.query(request)]

    def _search(self, payload: Payload) -> object:
        request = SearchRequest(
            text=_str(payload, "text"),
            limit=_int(payload, "limit", default=20),
            explain=_bool(payload, "explain"),
            include_inactive=_bool(payload, "include_inactive"),
            offset=_int(payload, "offset", default=0),
        )
        return [asdict(view) for view in self._documents.search(request)]

    def _context(self, payload: Payload) -> object:
        request = ContextRequest(
            task=_str(payload, "task"),
            limit=_int(payload, "limit", default=5),
            include_inactive=_bool(payload, "include_inactive"),
            expand=_int(payload, "expand", default=DEFAULT_CONTEXT_EXPAND),
            min_score=_opt_float(payload, "min_score"),
            explain=_bool(payload, "explain"),
            also=tuple(_str_list(payload, "also")),
        )
        return [asdict(view) for view in self._documents.context(request)]

    def _archive(self, payload: Payload) -> object:
        return asdict(self._documents.archive(_str(payload, "doc_id")))

    def _unarchive(self, payload: Payload) -> object:
        return asdict(self._documents.unarchive(_str(payload, "doc_id")))

    def _delete(self, payload: Payload) -> object:
        doc_id = _str(payload, "doc_id")
        unlinked = self._documents.delete(doc_id, force=_bool(payload, "force"))
        return {"deleted": doc_id, "unlinked": list(unlinked)}

    def _tag_add(self, payload: Payload) -> object:
        view = self._tags.add(_str(payload, "key"), _str(payload, "description"))
        return asdict(view)

    def _tag_list(self, payload: Payload) -> object:
        views = self._tags.list_all(
            limit=_int(payload, "limit", default=DEFAULT_TAG_PAGE),
            offset=_int(payload, "offset", default=0),
        )
        return [asdict(view) for view in views]

    def _tag_rename(self, payload: Payload) -> object:
        old, new = _str(payload, "old"), _str(payload, "new")
        rewritten = self._tags.rename(old, new, merge=_bool(payload, "merge"))
        return {"renamed": [old, new], "documents": list(rewritten)}

    def _tag_remove(self, payload: Payload) -> object:
        key = _str(payload, "key")
        stripped = self._tags.remove(key, force=_bool(payload, "force"))
        return {"removed": key, "documents": list(stripped)}

    def _reindex(self, payload: Payload) -> object:
        # There is no `embeddings` key. It used to return here with vectors
        # recomputed and neither stamp written, so a store that had just been
        # reindexed still reported `stale-index-build`; the rebuild it skipped
        # recomputes the same vectors anyway — it queues every document it
        # re-saves, and the drain recomputes each whose inputs moved, which on a
        # model change is all of them (adr-6a4718fa7a7d, issue-b24e14474820,
        # issue-77dd42e3a03a).
        # `resync` is a payload key rather than a command of its own: it is
        # reached only by `docir self upgrade`, which is deliberately not an MCP
        # tool (the halves it orchestrates already are, adr-31aa7aa60d11), and a
        # new command would force one into existence to satisfy the tool-parity
        # guard. It picks the mode from the build stamp instead of taking it
        # from the caller, so the choice cannot be made by a client that cannot
        # see the stamp.
        if _bool(payload, "resync"):
            return asdict(self._maintenance.resync())
        result = self._maintenance.reindex(changed_only=_bool(payload, "changed_only"))
        return asdict(result)

    def _check(self, payload: Payload) -> object:
        against = payload.get("against")
        return [
            asdict(issue) for issue in self._maintenance.check(str(against) if against else None)
        ]

    def _schema_drift(self, _payload: Payload) -> object:
        return {"drift": self._maintenance.schema_drift()}

    def _store_status(self, _payload: Payload) -> object:
        return asdict(self._maintenance.store_status())

    def _deprecations(self, _payload: Payload) -> object:
        """What this build will stop accepting, with the date each stops.

        The one command here that answers about the **build** rather than about
        a store, which is the decision adr-237b117a7916 records. It earns
        the place on the property that makes it safe: the register is a constant
        in the package plus today's date, so it reads the same in the daemon as
        in the shell — unlike the rest of `docir doctor`, which is about the
        client process and is deliberately not askable here (adr-909734bced92).

        It exists because the reader these dates were written for is an agent,
        and an agent driving docir over MCP had no way to ask
        (issue-8b227c299e63). A `docir doctor` an MCP client cannot run is a
        deprecation nobody it applies to can see.
        """
        return {"deprecations": describe_deprecations(self._clock.today())}

    def _repair(self, _payload: Payload) -> object:
        return asdict(self._maintenance.repair())

    def _bench(self, payload: Payload) -> object:
        """Score the read path against judged tasks carried in the payload.

        The fixture is parsed by the caller, not here: the CLI reads a file, an
        MCP client sends the tasks inline, and the dispatcher stays the one
        place that knows the command vocabulary rather than gaining a second
        job reading paths off a disk it may not share with the client.
        """
        raw = payload.get("tasks")
        if not isinstance(raw, list) or not raw:
            raise ValidationError("bench needs a non-empty 'tasks' list")
        tasks = tuple(_bench_task(index, entry) for index, entry in enumerate(raw))
        request = BenchRequest(
            tasks=tasks,
            limit=_int(payload, "limit", default=5),
            expand=_int(payload, "expand", default=DEFAULT_CONTEXT_EXPAND),
        )
        result = asdict(self._documents.bench(request))
        # Lists, not the dataclass's tuples: over the socket and over MCP these
        # are JSON and arrive as lists anyway, so leaving them as tuples would
        # make an in-process caller see a shape no other transport produces.
        for key in ("strategies", "unresolved", "dropped"):
            result[key] = list(result[key])
        return result

    def _lint(self, _payload: Payload) -> object:
        return [asdict(finding) for finding in self._maintenance.lint_deep()]

    def _embed_flush(self, _payload: Payload) -> object:
        drained = self._maintenance.flush_embeddings()
        # `embedded` keeps meaning documents — it always did, and a client
        # reading it must not silently start getting a 4x larger number.
        return {"embedded": drained.documents, "vectors": drained.vectors}


def _refuse_unconsumed_body(body: str, consumed: list[str], remove_section: str | None) -> None:
    """Refuse body text that no edit mode in the call would write.

    ``update --body "..."`` with no mode, or with a metadata flag only, printed
    the unchanged document and exited 0, so a caller could not tell the edit
    had not landed (GitHub #36). ``--remove-section X --body "..."`` is the same
    silence in a worse shape: it reads like "delete this text from X" and
    deletes the whole section instead (issue-9d4db5cd5f29). The check lives at
    the dispatcher, beside the one ``_get`` makes, because each transport folds
    ``body`` into a mode its own way and neither can be the place a wire rule is
    decided — over MCP, ``body`` beside ``replace_body`` is a third shape of it.

    Only when nothing consumes the text: naming two writing modes is a different
    mistake with its own error ("only one body edit mode"), and answering it
    with this one would blame the wrong argument. Blank text writes nothing and
    loses nothing, so it is let through.
    """
    modes = len(consumed) + (remove_section is not None)
    if not body.strip() or body in consumed or modes > 1:
        return
    if consumed:
        raise ValidationError(
            "'body' is the text for append_section / replace_section, and replace_body "
            "carries its own: this body would be dropped. Pass the new body as replace_body alone"
        )
    if remove_section is not None:
        raise ValidationError(
            "--remove-section takes no body text: it deletes the heading and everything "
            "under it. Use --replace-section to rewrite a section instead"
        )
    raise ValidationError(
        "body text was given with no body edit mode, so it would be dropped: name one — "
        "--append-section <heading>, --replace-section <heading>, or --replace-body --force"
    )


# -- payload coercion helpers ----------------------------------------------


def _str_list(payload: Payload, key: str) -> list[str]:
    """A repeated string option, absent-tolerant and blank-tolerant.

    Blanks are dropped rather than refused: a shell loop that expands to
    nothing should retrieve as if the flag were absent, not fail the read.
    """
    raw = payload.get(key)
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ValidationError(f"{key!r} must be a list of strings")
    return [str(item).strip() for item in raw if str(item).strip()]


def _bench_task(index: int, entry: object) -> BenchTask:
    """One fixture entry, validated where the caller can still fix it.

    Reported with the entry's position as well as its id, because a fixture is
    hand-written and the id is exactly what may be missing.
    """
    if not isinstance(entry, dict):
        raise ValidationError(f"bench task #{index + 1} must be a mapping")
    task = entry.get("task")
    if not isinstance(task, str) or not task.strip():
        raise ValidationError(f"bench task #{index + 1} needs a non-empty 'task'")
    relevant = entry.get("relevant")
    if not isinstance(relevant, list) or not relevant:
        raise ValidationError(f"bench task {task[:40]!r} needs a non-empty 'relevant' list")
    if any(not isinstance(ref, str) or not ref.strip() for ref in relevant):
        raise ValidationError(f"bench task {task[:40]!r} has a 'relevant' entry that is not an id")
    identifier = entry.get("id")
    return BenchTask(
        id=str(identifier) if identifier is not None else f"#{index + 1}",
        task=task.strip(),
        relevant=tuple(str(ref).strip() for ref in relevant),
    )


def _str(payload: Payload, key: str, *, default: str | None = None) -> str:
    value = payload.get(key, default)
    if value is None:
        raise DocirError(f"missing required field {key!r}")
    return str(value)


def _opt_str(payload: Payload, key: str) -> str | None:
    value = payload.get(key)
    return None if value is None else str(value)


def _bool(payload: Payload, key: str) -> bool:
    return bool(payload.get(key, False))


def _int(payload: Payload, key: str, *, default: int) -> int:
    value = payload.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int | float | str):
        return default
    return int(value)


def _opt_float(payload: Payload, key: str) -> float | None:
    """A float the caller may omit — absent means "no floor", not 0.0."""
    value = payload.get(key)
    if value is None or isinstance(value, bool) or not isinstance(value, int | float | str):
        return None
    try:
        return float(value)
    except ValueError:
        return None


def _tuple(payload: Payload, key: str) -> tuple[str, ...]:
    value = payload.get(key)
    if isinstance(value, str):
        return (value,)
    if isinstance(value, list | tuple):
        return tuple(str(item) for item in value)
    return ()


def _opt_tuple(payload: Payload, key: str) -> tuple[str, ...] | None:
    if key not in payload or payload[key] is None:
        return None
    return _tuple(payload, key)


def _opt_pair(payload: Payload, key: str) -> tuple[str, str] | None:
    value = payload.get(key)
    if not isinstance(value, list | tuple) or len(value) < 2:
        return None
    items = list(value)
    return (str(items[0]), str(items[1]))
