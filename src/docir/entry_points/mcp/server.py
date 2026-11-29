"""The MCP tool surface — the CLI's vocabulary over a second transport.

This is a *third* client of :class:`~docir.entry_points.dispatch.Dispatcher`,
beside the CLI and the daemon socket. Every tool below is one ``Request``
through a :class:`RequestExecutor`, so an MCP tool and its CLI command cannot
answer differently: the command vocabulary still lives in exactly one place.
Nothing here knows what a document is — it knows commands and payloads.

Two properties are inherited rather than reimplemented, and both are the point:

* the executor is the **daemon** one by default, so an MCP client gets the warm
  embedding model and the daemon's write serialization for free;
* every result goes through the same :func:`~docir.entry_points.payload.trim`
  the CLI's piped-JSON path uses, so a tool result costs an agent what the
  captured CLI output costs it.

``fastmcp`` is imported at module scope here and this module is imported lazily
by :mod:`docir.entry_points.mcp.cmds` — see that module for why the ~0.3s stays
off every other command's path.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError

from docir.config.settings import Settings
from docir.entry_points.federation import STORES_KEY, resolve_extra
from docir.entry_points.payload import trim
from docir.modules.documents.api import DEFAULT_CONTEXT_EXPAND
from docir.platform.errors import DocirError
from docir.platform.transport.messages import Request, RequestExecutor

#: Handed to the client as the server's `instructions`. It carries the two
#: rules an agent cannot infer from the tool list: reads are body-less, and
#: markdown is never edited directly.
INSTRUCTIONS = """\
docir stores this project's design documents (decisions/ADRs, issues,
architecture notes) as git-backed markdown compiled into a derived index.

Two rules govern every use of these tools:

1. Never edit the markdown files directly — `docir_add` and `docir_update` are
   the only write path, and they are what guarantee schema-valid frontmatter
   and collision-free ids.
2. `docir_context`, `docir_search` and `docir_query` return *skeletons*:
   frontmatter, typed relation edges and staleness, with no body. Scan wide
   with those, then fetch the bodies you need with `docir_get` — one call with
   `doc_ids`, not one call per document.

Start a task with `docir_context "<what you are about to change>"`. Call
`docir_schema` before your first write to learn the valid types, statuses and
relation kinds — an invalid one is refused, not corrected.
"""

#: MCP behaviour hints. A read tool is `readOnlyHint`; a tool that can drop a
#: document or rewrite other documents' frontmatter is `destructiveHint`.
_READ_ONLY = {"readOnlyHint": True}
_DESTRUCTIVE = {"destructiveHint": True}

#: The default `--expand` for `docir_context` and `docir_bench`: the CLI's own
#: constant, so the two transports return the same neighbourhood for the same
#: query. It was a literal `1` beside a CLI default of 2 from the day MCP
#: shipped, under this same comment; `test_mcp_server.py` now pins the parity.
_DEFAULT_EXPAND = DEFAULT_CONTEXT_EXPAND

#: What each ``Settings.home_origin`` means, in the words a client reads at the
#: handshake. Keyed on the one origin concept `config/settings.py` defines and
#: `docir doctor` reports, never a second vocabulary; an origin missing here is
#: still named, just without the gloss.
_ORIGIN_MEANING = {
    "flag": "chosen with --home",
    "env": "chosen by DOCIR_HOME",
    "project": "the project-local .docir/ found above the working directory",
    "global": "the global default — no .docir/ was found above the working directory",
}


@dataclass(frozen=True)
class ServedStore:
    """Which store this server answers for, and how it was chosen.

    Facts about the *process serving these tools*, not about the index, which
    is why they are added here rather than by a dispatcher command: with the
    daemon, the dispatcher runs in a process spawned with ``DOCIR_HOME`` set,
    so its own ``home_origin`` is always ``env`` — it cannot tell a project
    store from a global fallback. This process resolved the home, so it is the
    one that can say (issue-29f4b96efdaa).
    """

    home: Path
    #: ``Settings.home_origin``: ``flag`` | ``env`` | ``project`` | ``global``.
    origin: str
    #: ``Settings.global_fallback_warning()`` — the sentence the CLI prints on
    #: stderr, or ``""`` when the store is not an unintended global fallback.
    warning: str = ""

    @classmethod
    def of(cls, settings: Settings) -> ServedStore:
        """Read off resolved settings — once, since a server keeps its CWD."""
        return cls(
            home=settings.home,
            origin=settings.home_origin,
            warning=settings.global_fallback_warning(),
        )

    def fields(self) -> dict[str, str]:
        """The keys ``docir doctor`` reports the same facts under, plus the warning."""
        named = {"home": str(self.home), "home_origin": self.origin}
        return {**named, "warning": self.warning} if self.warning else named

    def sentence(self) -> str:
        """The handshake's opening line: the store, and why it is this one."""
        meaning = _ORIGIN_MEANING.get(self.origin, self.origin)
        return (
            f"This server reads and writes the docir store at {self.home} "
            f"({self.origin}: {meaning})."
        )


class _Gateway:
    """Runs one command through the executor and shapes the reply for a tool.

    Serialized by a lock: FastMCP runs sync tools in a thread pool, so two tool
    calls can land at once, and neither executor promises to be re-entrant. The
    daemon serializes writes anyway — this makes the in-process executor
    (``--no-daemon``) behave the same way rather than differently.
    """

    def __init__(self, executor: RequestExecutor, store: ServedStore) -> None:
        self._executor = executor
        self._store = store
        self._lock = threading.Lock()

    def __call__(self, command: str, payload: dict[str, object]) -> object:
        request = Request(command=command, payload=payload)
        try:
            with self._lock:
                response = self._executor.execute(request)
        except DocirError as exc:
            # Raised client-side by the transport (unreachable daemon, a reply
            # that never came) rather than returned by the dispatcher.
            raise ToolError(str(exc)) from exc
        if response.ok:
            return trim(response.data)
        error = response.error or {}
        raise ToolError(str(error.get("message", "unknown error")))

    def one(self, command: str, payload: dict[str, object]) -> dict[str, Any]:
        """A command whose result is a single object."""
        return cast(dict[str, Any], self(command, payload))

    def many(self, command: str, payload: dict[str, object]) -> list[dict[str, Any]]:
        """A command whose result is a list of objects."""
        return cast(list[dict[str, Any]], self(command, payload))

    def write(self, command: str, payload: dict[str, object]) -> dict[str, Any]:
        """A command that writes the store's files, stamped with which store.

        ``store`` is filled the way the CLI's ``with_store`` fills it — only
        when the reply names none — because a document's ``path`` is relative
        to the store, and in a repository nobody ran ``docir init`` in it reads
        as repo-local while the file lands in the user's home directory. The
        ``warning`` rides on the result, not on an error: the global store is a
        legitimate default, so the write succeeded and must say so, but the CLI
        prints this sentence on every such write and a client reads no stderr.
        """
        result = self.one(command, payload)
        stamped = {"store": str(self._store.home), **result}
        if self._store.warning:
            stamped["warning"] = self._store.warning
        return stamped

    def status(self) -> dict[str, Any]:
        """``store_status`` plus the facts only this process can supply."""
        return {**self.one("store_status", {}), **self._store.fields()}


def build_mcp_server(
    executor: RequestExecutor,
    *,
    describe_schema: Callable[[], dict[str, object]],
    diagnose: Callable[[], dict[str, object]],
    version: str,
    store: ServedStore,
    unavailable: str = "",
    release_notice: str = "",
) -> FastMCP:
    """Wire the docir command vocabulary onto a FastMCP server.

    ``describe_schema`` is injected rather than read here: the schema is the one
    thing an agent needs that is not a dispatcher command (it is a file the
    store owns, not an index query), and passing it in keeps this module a pure
    client of :class:`RequestExecutor`.

    ``diagnose`` is injected for the reason ``describe_schema`` is: the report
    describes the *process this server runs in* — its environment, its daemon,
    its thread cap — which is not a dispatcher command and never could be, since
    dispatching is what replaces a stale daemon and builds a missing index. The
    composition lives in ``entry_points/doctor.py`` and is shared with the CLI,
    so the two transports cannot come to describe the same machine differently.

    ``unavailable`` is the reason the store would not open, when it would not.
    It goes into the server's *instructions* rather than being left for the
    first failing call, because instructions are read at the handshake: an agent
    that has to call a tool to discover the store is unreadable has already
    written its plan around tools that cannot work.

    ``store`` names the store for the same reason, and for every store rather
    than only a broken one: a project store and the global fallback otherwise
    produce byte-identical instructions, so a client following them writes a
    repository's decisions where its team never sees them (issue-29f4b96efdaa).
    """
    mcp: FastMCP = FastMCP(
        name="docir",
        instructions=_instructions(store, unavailable, release_notice),
        version=version,
    )
    run = _Gateway(executor, store)

    _register_read_tools(mcp, run, describe_schema=describe_schema, diagnose=diagnose)
    _register_write_tools(mcp, run)
    _register_tag_tools(mcp, run)
    _register_maintenance_tools(mcp, run)

    return mcp


def _instructions(store: ServedStore, unavailable: str, release_notice: str = "") -> str:
    """The usual instructions, plus whatever the client has to know up front.

    The store error goes in front rather than instead: the surface is still
    described, because the reader has to be able to tell that these tools exist
    and would work — the difference between "docir is broken here" and "this
    store cannot be opened by this build", which is the difference between
    upgrading and giving up.

    **The release notice rides here and nowhere else.** Instructions are read
    once, at the handshake, which is exactly the cadence the notice wants: a tool
    result cannot carry it (three of these tools answer with a bare JSON array,
    which has nowhere to put a key) and appending a line to every result would
    spend the context budget that `docir_context` and `docir_query` return
    body-less skeletons to protect. It goes *after* the store error and before
    the surface: an unopenable store is the more urgent of the two, and is often
    the same news told properly.

    **The store comes first of all**, and its global-fallback warning with it:
    every other line is about how to use tools whose writes land there, so a
    reader that stops early must still have read where. The warning is the
    CLI's own sentence (``Settings.global_fallback_warning``), so the two
    transports cannot word it differently.
    """
    parts = [store.sentence()]
    if store.warning:
        parts[0] += (
            f"\n\nWARNING: {store.warning} Every write tool's result repeats this as "
            "`warning`; tell the user before writing project documents here."
        )
    if unavailable:
        parts.append(
            f"THIS STORE CANNOT BE OPENED: {unavailable}\n\n"
            f"Every tool below will return that error until it is resolved. "
            f"The tools and their contracts are unchanged."
        )
    if release_notice:
        parts.append(release_notice)
    parts.append(INSTRUCTIONS)
    return "\n\n".join(parts)


def _register_read_tools(
    mcp: FastMCP,
    run: _Gateway,
    *,
    describe_schema: Callable[[], dict[str, object]],
    diagnose: Callable[[], dict[str, object]],
) -> None:
    """The tools that only read: ranking, filtering, fetching, and the schema.

    ``docir_tag_list`` is here rather than with the tag registry because this
    is the read surface, and an agent reaching for the tag vocabulary is
    reading it — registering one is the write that belongs next to a rename.
    """
    # -- read path ----------------------------------------------------------

    @mcp.tool(annotations=_READ_ONLY)
    def docir_context(
        task: str,
        limit: int = 5,
        expand: int = _DEFAULT_EXPAND,
        min_score: float | None = None,
        include_inactive: bool = False,
        also: list[str] | None = None,
        explain: bool = False,
        stores: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Rank the documents relevant to a task. Start here.

        Fuses full-text and vector rankings, then pulls in graph neighbours of
        what ranked — including the documents that supersede or contradict them,
        so a replaced decision arrives with its replacement. Returns skeletons
        (no body); fetch a body with `docir_get`.

        A hit that matched through one of its sections carries
        `matched_section` — pass that heading straight to `docir_get(section=)`
        rather than pulling the whole body. Absent means the match was not
        addressable as a section (the document's own vector, a full-text hit, or
        a graph neighbour), not that nothing matched.

        Args:
            task: What you are about to do, in your own words.
            limit: Maximum documents to return — a token budget, not a page.
            expand: How many of `limit`'s slots may go to graph neighbours of
                what ranked (0 disables expansion) — a slot count, not hops.
            min_score: Drop hits whose raw cosine `similarity` is below this.
                Filters on `similarity`, never on `score` (which is rank-derived
                and has no absolute meaning). Omit for no floor.
            include_inactive: Also return archived documents and ones in a
                status their type marks inactive.
            also: Other phrasings of the same need, retrieved beside `task` and
                fused with it. docir writes none of them — you are the model
                that has read the code. The case that pays is a hypothetical
                *answer*: a question and an answer do not look alike to an
                embedder, so searching with the answer's shape is what finds the
                document. Use it when you could defend the answer you are
                guessing — a correct one takes recall@5 from 0.88 to 1.00 on
                docir's own corpus and a confidently wrong one takes it to 0.75.
            explain: Attach the retrieval trace to each hit — where it placed in
                the full-text and vector rankings, each RRF term, the raw
                cosine, and for a graph-reached document the seed and whether
                that edge was a successor, a relation or a mention.
            stores: Extra store paths to read alongside this one, for this call.
                Added to whatever `stores.yaml` already declares. Never written
                to; every row of the reply names the `store` it came from.
        """
        return run.many(
            "context",
            {
                "task": task,
                "limit": limit,
                "expand": expand,
                "min_score": min_score,
                "include_inactive": include_inactive,
                "also": list(also or []),
                "explain": explain,
                STORES_KEY: resolve_extra(stores or []),
            },
        )

    @mcp.tool(annotations=_READ_ONLY)
    def docir_search(
        text: str,
        limit: int = 20,
        offset: int = 0,
        include_inactive: bool = False,
        stores: list[str] | None = None,
        explain: bool = False,
    ) -> list[dict[str, Any]]:
        """Full-text search over title, description and body.

        Not over tags — those are a controlled vocabulary, queried with
        `docir_query`. Returns skeletons. Pages with `limit`/`offset`; a page
        shorter than `limit` is the end.

        Args:
            text: The search terms.
            limit: Page size.
            offset: How many matches to skip.
            include_inactive: Also return documents in an inactive status.
            stores: Extra store paths to read alongside this one, for this call.
        """
        return run.many(
            "search",
            {
                "text": text,
                "limit": limit,
                "offset": offset,
                "include_inactive": include_inactive,
                "explain": explain,
                STORES_KEY: resolve_extra(stores or []),
            },
        )

    @mcp.tool(annotations=_READ_ONLY)
    def docir_query(
        types: list[str] | None = None,
        statuses: list[str] | None = None,
        tags: list[str] | None = None,
        owner: str | None = None,
        stale: bool = False,
        code: list[str] | None = None,
        include_archived: bool = False,
        include_inactive: bool = False,
        limit: int = 50,
        offset: int = 0,
        expr: str | None = None,
        stores: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Filter documents by their frontmatter. No text matching.

        `expr` is a JMESPath expression over each document, for the questions
        these flags cannot ask. It sees the document's own fields plus its edges
        resolved in **both** directions, each carrying the other document's type
        and status:

            id type status title description tags owner verified revoked
            created updated archived stale code isolated
            related     [{to, kind, type, status}]   outgoing
            related_by  [{to, kind, type, status}]   incoming

        A truthy result keeps the document, so `related[?status=='superseded']`
        is a filter with no comparison bolted on. Applied before `limit`, like
        `stale`. Examples: `stale && owner == `null``,
        `length(related_by[?kind!='relates_to']) == `0``, and `isolated` — every
        document exempted from the `orphan` warning, with the recorded reason.

        `owner` plus `stale` is a review queue: the documents one steward is
        responsible for that are past their type's review cadence. Staleness is
        applied before `limit`, so `stale=True, limit=10` means ten stale
        documents, not the stale ones among the first ten.

        `code` is the question in the other direction — which documents claim to
        govern the files you are about to change. Pass the paths you are
        editing; a path that no longer exists still finds its documents, which
        is the case that matters when a change deletes code.

        Args:
            types: Document types to include (e.g. ["decision", "issue"]).
            statuses: Statuses to include.
            tags: Registered tag keys — a document must carry all of them.
            owner: The staleness steward to filter by.
            stale: Only documents past their type's review cadence. Measured
                against `verified`, else the date a verification was `revoked`,
                else `created` — never the last edit. Only
                `update(verified=True)` clears an entry; editing the title,
                description or body of a verified document withdraws the stamp
                and restarts the cadence from that day.
            code: Paths to find governing documents for; any match counts.
            include_archived: Also return archived documents.
            include_inactive: Also return documents in an inactive status.
            limit: Page size.
            offset: How many documents to skip.
            stores: Extra store paths to read alongside this one, for this call.
        """
        return run.many(
            "query",
            {
                "types": types or [],
                "statuses": statuses or [],
                "tags": tags or [],
                "owner": owner,
                "stale": stale,
                "expr": expr,
                "code": code or [],
                "include_archived": include_archived,
                "include_inactive": include_inactive,
                "limit": limit,
                "offset": offset,
                STORES_KEY: resolve_extra(stores or []),
            },
        )

    @mcp.tool(annotations=_READ_ONLY)
    def docir_get(
        doc_id: str | None = None,
        section: str | None = None,
        doc_ids: list[str] | None = None,
        stores: list[str] | None = None,
    ) -> dict[str, Any]:
        """Fetch documents in full — whole bodies, or single sections of them.

        The only read path that returns a body. Reach for it after skeletons
        from `docir_context` / `docir_search` / `docir_query` tell you which
        documents are worth the tokens.

        **Pass `doc_ids` whenever you want more than one.** Reading five
        documents with five calls costs five turns; one call costs one, and the
        reply is the same content. There is no penalty for batching.

        Prefer sections on a long document: architecture notes here run to tens
        of thousands of characters, and one section is usually the part that
        answers you. An unknown heading is an error listing the ones that exist,
        so you can find the right name without fetching the whole body first.

        Args:
            doc_id: One document id (e.g. "adr-3f9a2b1c7d4e"). Answers with that
                document. Use `doc_ids` instead for two or more.
            section: A heading. Returns that heading and the text under it.
                Applies to `doc_id`; with `doc_ids`, write the heading into each
                address instead.
            doc_ids: Several addresses, read in one request. Each is an id, or
                `"<id>#<heading>"` for one section of it — which is exactly what
                a hit's `matched_section` gives you. Answers with
                `{"documents": [...], "missing": [{"ref", "error"}]}`: an id that
                no longer exists, or a heading that does not, is reported beside
                the documents that did resolve rather than failing the request.
            stores: Extra store paths to search alongside this one. A federated
                hit names its `store`; this is how you then read it.
        """
        if doc_ids:
            return run.one(
                "get",
                {"doc_ids": doc_ids, STORES_KEY: resolve_extra(stores or [])},
            )
        return run.one(
            "get",
            {
                "doc_id": doc_id,
                "section": section,
                STORES_KEY: resolve_extra(stores or []),
            },
        )

    @mcp.tool(annotations=_READ_ONLY)
    def docir_schema() -> dict[str, Any]:
        """The merged schema: valid types, statuses, transitions, relation kinds.

        This is what validation enforces, so read it before a first write. A
        status or relation kind it does not list is refused, not corrected.
        """
        return cast(dict[str, Any], trim(describe_schema()))

    @mcp.tool(annotations=_READ_ONLY)
    def docir_doctor() -> dict[str, Any]:
        """Is this docir installation healthy, and what is it running with?

        The environment behind every other tool here, in one call: the version,
        the store and whether it loads, the embedding model actually in force,
        the daemon, and the peers a read would silently skip.

        Read it when an answer looks wrong rather than absent — a read that
        contradicts the files, semantic ranking behaving like word matching, a
        peer whose documents never appear. Each is a finding beside the fact
        that produced it, which is what makes it actionable.

        Read `ok` first. `findings` is **absent** on a healthy install rather
        than empty, because every result here is trimmed like the CLI's piped
        JSON, so keying on it raises. An `error` finding means docir cannot work
        correctly here; a `warning` means it works less well than you think.

        `embedding.threads` is the cap on the model's CPU use, and `null` means
        every core — the answer to "why is docir eating my machine". Nothing
        here can change it: `DOCIR_EMBED_THREADS` is read where this server was
        launched, so tell the person what to export.

        The corpus is `docir_check`'s question, not this one.
        """
        return cast(dict[str, Any], trim(diagnose()))

    @mcp.tool(annotations=_READ_ONLY)
    def docir_tag_list(limit: int = 100, offset: int = 0) -> list[dict[str, Any]]:
        """The registered tag vocabulary.

        Only these keys may appear on a document; an unregistered tag is a
        refused write, so read this before tagging.

        Args:
            limit: Page size.
            offset: How many tags to skip.
        """
        return run.many("tag_list", {"limit": limit, "offset": offset})


def _register_write_tools(mcp: FastMCP, run: _Gateway) -> None:
    """The document write path — the only sanctioned way to change a file."""
    # -- write path ---------------------------------------------------------

    @mcp.tool
    def docir_add(
        # Named `type` to match the frontmatter field and the CLI flag; a
        # different name here would be a third spelling of one concept.
        type: str,
        title: str,
        description: str,
        body: str = "",
        tags: list[str] | None = None,
        related: list[str] | None = None,
        status: str | None = None,
        owner: str | None = None,
        code: list[str] | None = None,
        isolated: str | None = None,
        wait_embeddings: bool = False,
    ) -> dict[str, Any]:
        """Create a document. The single write path — never write the file yourself.

        The id is allocated for you and returned; ids are never chosen by the
        caller. The write is refused outright on an unknown type, an undeclared
        status, an unregistered tag or a `related` id that does not exist.

        The result names the `store` the file landed in — `path` is relative to
        it. A `warning` means that store is the global default reached from a
        git repository with no `.docir/`: the write succeeded, outside the repo.

        Args:
            type: A type from `docir_schema` (e.g. "decision").
            title: One line, the document's name.
            description: One sentence — this is what search and ranked results
                show instead of the body, so make it say what the document is.
            body: The markdown body.
            tags: Registered tag keys — see `docir_tag_list`.
            related: Typed edges, each "<id>" or "<id>:<kind>" (e.g.
                "adr-3f9a2b1c7d4e:supersedes"). A bare id means `relates_to`.
            status: Initial status; omit for the type's default.
            owner: Who vouches for this document staying true.
            code: Repo-relative globs naming the code this document governs
                (e.g. "src/docir/platform/persistence/**"). Only the shape is
                checked: a pattern may name code that does not exist yet.
            isolated: Why this document is meant to carry no relations, which
                exempts it from the `orphan` warning. Set it only when the
                isolation is the conclusion — an edge is the usual answer.
            wait_embeddings: Block until the vector is computed. Only needed
                when the very next call is a `docir_context` that must find it.
        """
        return run.write(
            "add",
            {
                "type": type,
                "title": title,
                "description": description,
                "body": body,
                "tags": tags or [],
                "related": related or [],
                "status": status,
                "owner": owner,
                "code": code or [],
                "isolated": isolated,
                "wait_embeddings": wait_embeddings,
            },
        )

    @mcp.tool
    def docir_update(
        doc_id: str,
        status: str | None = None,
        set_type: str | None = None,
        set_title: str | None = None,
        set_description: str | None = None,
        set_tags: list[str] | None = None,
        set_related: list[str] | None = None,
        set_owner: str | None = None,
        set_code: list[str] | None = None,
        set_isolated: str | None = None,
        verified: bool = False,
        clear_verified: bool = False,
        append_section: str | None = None,
        replace_section: str | None = None,
        remove_section: str | None = None,
        replace_body: str | None = None,
        body: str | None = None,
        force: bool = False,
        override: bool = False,
        wait_embeddings: bool = False,
    ) -> dict[str, Any]:
        """Edit a document: a metadata patch, a body edit, or both.

        Every edit but `replace_body` is applied to the document as it is on
        disk, so it composes with an out-of-band change. `replace_body` throws
        the on-disk body away, so it needs `force` every time, and is refused
        outright — `force` or not — if the file changed since docir last
        returned it in full or wrote it (a hand edit, a merge, a pull), even
        after the daemon re-indexed it. `docir_get` it again (not with
        `section`) and the refusal clears. Prefer `append_section` /
        `replace_section`; at most one body edit mode per call, and `body` with
        none is refused rather than dropped.

        Args:
            doc_id: The document to edit.
            status: New status. Must be a legal transition from the current one.
            set_type: Retype the document. The id never changes, prefix
                included — it is the corpus's only address. The file moves to
                the new type's directory. The status carries over if the new
                type declares it; if it does not, pass `status` too.
            set_title: Replace the title.
            set_description: Replace the description.
            set_tags: Replace the tag list wholesale (not a merge).
            set_related: Replace the edges wholesale, each "<id>" or
                "<id>:<kind>".
            set_owner: Replace the staleness steward.
            set_code: Replace the governed globs wholesale (not a merge); an
                empty list clears them.
            set_isolated: Record why this document is meant to carry no
                relations, which exempts it from the `orphan` warning. Pass ""
                to withdraw the exemption and put it back in the queue.
                Prefer `set_related` — an exemption is for
                the document that is isolated by design, not the one nobody has
                got round to wiring.
            verified: Stamp today as the last-verified date. Assert this only
                when a human has actually re-read the document — it is the one
                trust signal docir offers. Pass it alongside a body edit to keep
                the stamp: that is "I rewrote it and re-read it", and without it
                the edit withdraws the verification by itself. It also digests
                the text it covers, so `check` reports a stamp left standing over
                text edited around the CLI.
            clear_verified: Withdraw the standing verification and leave no
                review window: the document ages from `created` again, as one
                nobody ever verified does. The way back from a stamp asserting a
                review nobody did. Refused together with `verified`, and refused
                when no verification is standing.
            append_section: Heading to append `body` under. An existing one is
                extended — prose before its first sub-heading, text opening with
                a sub-heading after its last — and never written twice; a missing
                one becomes a new section at the end. `body` carrying a heading
                at that section's level or above is refused.
            replace_section: Heading whose section `body` replaces.
            remove_section: Heading to delete, with the text under it. Passing
                `body` alongside it is refused, not ignored. The way out of a
                body that spells one heading twice —
                `replace_section` keeps the first heading line by contract, so it
                cannot undo one, and a repeated heading resolves to the first.
            replace_body: New markdown replacing the whole body.
            body: The text for `append_section` / `replace_section`, and only
                for them: passed alone or beside `replace_body` (which carries
                its own text) it is refused. Both supply the heading line, so
                this is only what goes *under* the heading: text opening with
                that same heading — what `docir_get(section=)` returns — is
                refused.
            force: Required by `replace_body`, and only by it. Confirms you
                mean to discard the whole existing body.
            override: Force an illegal status transition. Last resort.
            wait_embeddings: Block until the vector is recomputed.
        """
        payload: dict[str, object] = {
            "doc_id": doc_id,
            "status": status,
            "set_type": set_type,
            "set_title": set_title,
            "set_description": set_description,
            "set_tags": set_tags,
            "set_related": set_related,
            "set_owner": set_owner,
            "set_code": set_code,
            "set_isolated": set_isolated,
            "mark_verified": verified,
            "clear_verified": clear_verified,
            "remove_section": remove_section,
            "body": body,
            "replace_body": replace_body,
            "force": force,
            "allow_transition_override": override,
            "wait_embeddings": wait_embeddings,
        }
        if append_section is not None:
            payload["append_section"] = [append_section, body or ""]
        if replace_section is not None:
            payload["replace_section"] = [replace_section, body or ""]
        return run.write("update", payload)

    @mcp.tool
    def docir_archive(doc_id: str) -> dict[str, Any]:
        """Soft-remove a document from the default read paths.

        Reversible with `docir_unarchive`, and preferred over `docir_delete`:
        the file and its edges survive.

        Args:
            doc_id: The document to archive.
        """
        return run.write("archive", {"doc_id": doc_id})

    @mcp.tool
    def docir_unarchive(doc_id: str) -> dict[str, Any]:
        """Return an archived document to the default read paths.

        Args:
            doc_id: The document to restore.
        """
        return run.write("unarchive", {"doc_id": doc_id})

    @mcp.tool(annotations=_DESTRUCTIVE)
    def docir_delete(doc_id: str, force: bool = False) -> dict[str, Any]:
        """Delete a document and its file. Prefer `docir_archive`.

        Refused while other documents link to it, unless `force`, which strips
        the edge from every referencing document in the same transaction and
        returns their ids — so a delete can never leave a dangling reference.

        Also refused, `force` included, when more than one file claims the id —
        the state a merge of two branches on sequential ids produces. `force`
        overrides inbound references, not ambiguity about which document is
        meant. Repair it with `docir_check_fix`, which re-issues all but one,
        then delete.

        Args:
            doc_id: The document to delete.
            force: Also strip the inbound edges. Cannot be undone.
        """
        return run.write("delete", {"doc_id": doc_id, "force": force})


def _register_tag_tools(mcp: FastMCP, run: _Gateway) -> None:
    """The tag registry: a tag must exist here before a document may carry it."""
    # -- tag registry -------------------------------------------------------

    @mcp.tool
    def docir_tag_add(key: str, description: str) -> dict[str, Any]:
        """Register a tag before any document may use it.

        Args:
            key: The tag key (lowercase, dash-separated).
            description: What the tag means — this is the vocabulary's contract.
        """
        return run.write("tag_add", {"key": key, "description": description})

    @mcp.tool
    def docir_tag_rename(old: str, new: str, merge: bool = False) -> dict[str, Any]:
        """Rename a tag and rewrite every document carrying it.

        Args:
            old: The current key.
            new: The replacement key.
            merge: Allow `new` to already exist, folding the two together.
        """
        return run.write("tag_rename", {"old": old, "new": new, "merge": merge})

    @mcp.tool(annotations=_DESTRUCTIVE)
    def docir_tag_remove(key: str, force: bool = False) -> dict[str, Any]:
        """Retire a tag from the registry.

        Refused while documents still carry it, unless `force`, which strips it
        from each of them and returns their ids.

        Args:
            key: The tag to remove.
            force: Also strip the tag from the documents using it.
        """
        return run.write("tag_remove", {"key": key, "force": force})


def _register_maintenance_tools(mcp: FastMCP, run: _Gateway) -> None:
    """Rebuilding, checking and repairing the derived index."""
    # -- maintenance --------------------------------------------------------

    @mcp.tool(annotations=_READ_ONLY)
    def docir_check(against: str | None = None) -> list[dict[str, Any]]:
        """Structural findings over the corpus. Read the severity.

        `error` means the corpus is broken — a duplicate id hiding a document,
        an edge pointing at nothing, a file that will not parse. `warning`
        describes shape or age (orphan, cycle, layering, staleness), and an
        orphan is the normal state of a new document, not a defect.

        `unresolved-link` is `dangling` in the other syntax: a `[[...]]` in a
        body naming no document. The target may be an id, a filename stem, a
        title slug or the title, and it resolves against inactive and archived
        documents too — so a report means the link is broken, not merely
        pointing somewhere `docir_query` hides. Find what it meant with
        `docir_search`, then rewrite the body to name the id.

        `orphan` reads `related:` alone. Neither an id named in a paragraph nor
        a `[[...]]` link clears it — a triage that lists the orphans is exactly
        the prose that would. Close each one with an edge
        (`docir_update(set_related=...)`), or, when standing alone is the
        conclusion, with `docir_update(set_isolated="<why>")`;
        `docir_query(expr="isolated")` lists every exemption and
        `set_isolated=""` withdraws one.

        `code-drifted` says a `code:` glob no longer matches the files it
        matched when the document declared it. Read the document against that
        code and either fix it or stamp `docir_update(verified=True)` — which
        also upgrades the finding to `code-changed`, the same comparison
        against what a reader actually saw. Neither is repairable: a repair has
        nothing to read with.

        `against` names a git ref and turns this into a **pre-merge** gate.
        Two branches cut from one base each allocate the next free sequential
        id; both are correct alone and neither can see the other, so the
        collision only surfaces when the second merges — after renumbering has
        stopped being that branch's own cheap edit. Passing `against="origin/main"`
        asks while it is still cheap, and adds two error findings that exist only
        then: `branch-id-collision` (your id, your file, theirs) and
        `unreadable-ref` (the ref could not be read — an error on purpose, since
        a gate silent for that reason looks exactly like a clean branch).

        There is no renumber tool — an id is a document's only address — so the
        repair for a collision is to merge the base into this branch and call
        `docir_check_fix`, which then sees both files and re-issues this
        branch's, the base's having been committed first.

        `code-unwatched` is what a store looks like before either can fire: the
        glob exists on disk and no digest is watching it, so no edit to it will
        ever be reported. That is the state of a glob declared before the code
        it governs was written, and of one written by a build that minted no
        baseline. `docir_check_fix` files the baseline; watching starts at the
        next change, not at the one already missed.

        `code-unchecked` means none of the code findings could look: no git
        repository encloses the store, so their silence is not a clean result.
        It carries no ids — no document is wrong; read the store inside its
        repository instead of a copy.

        Args:
            against: A git ref to compare allocations against, e.g.
                `"origin/main"`. Omit for the ordinary local check.
        """
        return run.many("check", {"against": against} if against else {})

    @mcp.tool(annotations=_READ_ONLY)
    def docir_deprecations() -> dict[str, Any]:
        """What this docir will stop accepting, and the date each stops.

        Read it before scripting around a flag or a field. Each entry names what
        is going (`subject`), what to write instead (`replacement`), and the day
        it stops working (`sunset`) — so "is this urgent" is answerable here
        rather than by asking somebody.

        `overdue: true` means the date has passed and the thing still answers:
        a removal docir announced and did not make. That is a defect in docir,
        not in this store, and worth reporting upstream.

        An empty list is the ordinary state. This says nothing about whether
        *you* use any of them — docir cannot see which flags a caller types, and
        a date does not depend on it.
        """
        return run.one("deprecations", {})

    @mcp.tool(annotations=_READ_ONLY)
    def docir_schema_drift() -> dict[str, Any]:
        """How the active schema differs from the one the index was built against.

        One line per change (`+type test_plan`, `type decision: required [] ->
        ['owner']`). The types and cadences come from the installed docir as
        much as from `docs-schema.yaml`, so an upgrade can move them with no
        edit to the file and nothing in `git diff` to read — this is that diff.
        Empty means nothing moved, or that the store has no baseline yet.
        """
        return run.one("schema_drift", {})

    @mcp.tool(annotations=_READ_ONLY)
    def docir_store_status() -> dict[str, Any]:
        """Whether this store's derived index is current, and worth trusting.

        The store half of `docir doctor`: how many documents are indexed, the
        docir version that built the index when it is not the running one
        (`stale_index_build`), how the schema has moved since
        (`schema_drift`), which embedding model reads score with, and how many
        documents have no current vector for it (`embeddings_pending`).

        Call it when a read answers something that looks wrong. A stale build
        stamp or a pending queue means the index is behind the files — reads
        still answer, they answer from older state, and nothing else in a
        result says so. `docir_reindex` fixes the first, `docir_embed_flush`
        the second.

        It also carries the three store-format numbers: what this store's schema
        declares, what its contents need, and the highest this build reads.
        Compare `store_format_required` against another machine's
        `store_format_supported` to know whether that docir can open this store
        — the alternative is running the experiment and reading a parse error.

        It names the store: `home` is its path and `home_origin` how it was
        chosen — `flag` (--home), `env` (DOCIR_HOME), `project` (a `.docir/`
        above the server's working directory) or `global` (the `~/.docir`
        default). A `warning` appears when that default was reached from inside
        a git repository with no `.docir/`: writes then land outside the
        repository, where its team and its history never see them.

        It says nothing about the corpus; `docir_check` owns that. For the rest
        of the environment — the daemon, the environment variables — call
        `docir_doctor`.
        """
        return run.status()

    @mcp.tool
    def docir_check_fix() -> dict[str, Any]:
        """Repair what needs no guess, and start watching what nothing watched.

        Re-issues the newer of two files sharing an id and drops edges pointing
        at nothing. The **established** file keeps the id, because existing
        edges were written against it and an edge cannot say which of the two it
        meant: decided by which git added first, else the older `created`, else
        the filename. The action's message names which of the three decided, and
        a filename tiebreak says so outright — that one means nothing separated
        them, so check the survivor is the document your readers cited.

        Malformed files and unknown types are left alone and reported
        under `remaining` — each needs somebody to read it and decide. Does not
        advance any `updated` date: a mechanical repair is not a human
        re-verification.

        It also records `store_format:` in `docs-schema.yaml` when that file
        uses a construct needing a higher floor than it declares — the line that
        makes an older docir refuse this store by naming a version instead of
        failing on a key it does not recognise. Written textually, so the file's
        comments survive, and only ever raised.

        It drops a tag, glob or identical edge that a file lists twice
        (`repeated-entry`) — docir already reads each once, so the rewrite
        loses nothing and makes the file say what every read answers.

        And it files a `code_baseline` for every `code:` glob that carries
        none — the documents a store written by an older docir left watching
        nothing — and returns one action per document naming the globs it put
        under watch. That records what the tree holds now, never that anybody
        read it, so no review state moves; drift is reported from this run
        onward, and what moved before it is not recoverable.
        """
        return run.write("repair", {})

    @mcp.tool(annotations=_READ_ONLY)
    def docir_lint() -> list[dict[str, Any]]:
        """Advisory heuristics: near-duplicate documents, scope creep.

        Tier 2 — suggestions, never rules. Nothing here blocks a write.

        `duplicate` names two documents whose whole-document vectors sit at or
        above 0.90 cosine: the same document written twice, which
        `docir_search` cannot find because the copies share no phrasing. A pair
        already joined by a `related` edge is never reported, so every finding
        is one nobody has explained yet. Read both with `docir_get`, then link
        them with `docir_update` — `set_related` *replaces* the edge list, so
        pass the edges the read showed you along with the new one. A delete is
        rarely the answer, and an edge is also how a false positive is retired.

        0.90 is the copy-paste bar, not the paraphrase bar: one decision
        written twice in independent words measures around 0.83 and is not
        reported. Catch those before writing, with `docir_context` on the
        description you are about to file, judged on `similarity`.

        Duplication is detected; disagreement is not. Nothing compares two
        claims, so record a contradiction yourself as a `contradicts` edge —
        symmetric and a successor kind, so one edge makes `docir_context` and
        `docir_get` surface each document from the other afterwards.

        The rest are shape: `scope-creep`, `oversized-section`,
        `ambiguous-heading`, `unqualified-section-ref`, `unresolved-mention`
        and `broken-expression`.
        """
        return run.many("lint", {})

    @mcp.tool(annotations=_READ_ONLY)
    def docir_bench(
        tasks: list[dict[str, Any]],
        limit: int = 5,
        expand: int = _DEFAULT_EXPAND,
    ) -> dict[str, Any]:
        """Score this store's retrieval against tasks whose answers you know.

        Each task is `{"id": ..., "task": "...", "relevant": ["adr-...", ...]}`
        — the document **ids** a reader would need. Ids rather than paths,
        because a retitle moves the filename and a retype moves the directory.

        Three rows come back. `context` is the shipped read path; `context
        --expand 0` removes graph expansion, which lifts every embedder and
        hides the difference between them, so the pair isolates the semantic
        signal; `search` is full-text alone, the floor semantics must beat.

        Ids no document carries come back under `unresolved`, and a task whose
        ids were all unknown under `dropped`. Neither is scored: removing an id
        quietly would shrink recall's denominator and raise the score for the
        wrong reason.

        A measurement, not a check. Nothing here blocks a write, and a fixture
        is one annotator's opinion of what is relevant.
        """
        return run.one("bench", {"tasks": tasks, "limit": limit, "expand": expand})

    @mcp.tool
    def docir_reindex(changed_only: bool = False) -> dict[str, Any]:
        """Rebuild the derived index from the markdown files.

        The recovery path after anything edits the files out of band (a branch
        merge, a hand edit, a fresh clone — the index is gitignored). The files
        are canonical; this makes the index agree with them again.

        Every document it re-saves is queued, and the drain runs before it
        returns, recomputing only the vectors whose inputs (model, text,
        chunking) moved; `embeddings_recomputed` says how many. After a model
        or chunking change that is every vector, so this is also how you
        recompute them all.

        Args:
            changed_only: Only reindex files whose content hash moved.
        """
        return run.one("reindex", {"changed_only": changed_only})

    @mcp.tool
    def docir_embed_flush() -> dict[str, Any]:
        """Compute every pending embedding now, and report how many.

        Embeddings are the one deferred piece: a write flags the vector dirty
        and returns. Flush when the next `docir_context` must see a document
        you just wrote.
        """
        return run.one("embed_flush", {})
