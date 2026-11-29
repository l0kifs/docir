"""Domain exception hierarchy.

Every error the domain and application layers raise derives from
:class:`DocirError`, so the presentation layer can catch a single base type
and render it as a clean CLI message with an appropriate exit code.
"""

from __future__ import annotations


class DocirError(Exception):
    """Base class for all expected, user-facing errors in the system."""

    #: Process exit code the CLI should return for this error class.
    exit_code: int = 1


# --- Validation (Tier 0, blocks the write) ---------------------------------


class ValidationError(DocirError):
    """A Tier 0 validation rule was violated during a write."""

    exit_code = 2


class SchemaError(DocirError):
    """The docs-schema.yaml configuration itself is invalid or incomplete."""

    exit_code = 3


class TagRegistryError(DocirError):
    """``docs/tags.yaml`` will not parse.

    Separate from :class:`SchemaError` only because it names a different file;
    both are store-level files a human edits by hand, where a syntax slip used
    to escape as a raw ``yaml.ParserError`` traceback.
    """

    exit_code = 3


class MissingRequiredFieldError(ValidationError):
    """A required frontmatter field for the document's type is absent."""


class UnknownDocumentTypeError(ValidationError):
    """The requested document type is not defined in the schema."""


class InvalidStatusError(ValidationError):
    """A status value is not part of the type's status enum."""


class InvalidStatusTransitionError(ValidationError):
    """A status transition is not permitted by the type's schema."""


class UnknownTagError(ValidationError):
    """A referenced tag key is not present in the tag registry."""


class UnknownRelatedError(ValidationError):
    """A ``related`` id does not exist in the index."""


class UnknownRelationKindError(ValidationError):
    """A ``related`` edge names a relation kind not in the schema registry."""


class DisallowedRelationError(ValidationError):
    """A relation kind (or its target type) is not permitted by the source type."""


class InvalidCodeReferenceError(ValidationError):
    """A ``code`` entry is not a usable repo-relative glob.

    Shape only — that a pattern currently matches nothing is a Tier 1 warning,
    not a write-blocking error: a decision may land before the code it governs.
    """


class BodyTooLargeError(ValidationError):
    """The write would leave the body over its type's ``max_body_chars``.

    Its own exit code rather than :class:`ValidationError`'s, because the
    caller's next move is different in kind. Every other Tier 0 refusal names a
    field that was written wrong and is fixed by writing it right; this one
    names a document that outgrew its type, and is fixed by splitting it (or by
    deciding the limit is wrong). An agent branching on exit 2 would retry the
    same body forever.
    """

    exit_code = 9


# --- Lookups ---------------------------------------------------------------


class DocumentNotFoundError(DocirError):
    """No document exists for the requested id."""

    exit_code = 4


class TagNotFoundError(DocirError):
    """No tag exists for the requested key."""

    exit_code = 4


# --- Conflicts / integrity -------------------------------------------------


class TagAlreadyExistsError(DocirError):
    """A tag with the given key is already registered."""

    exit_code = 5


class TagInUseError(DocirError):
    """A tag cannot be removed because documents still reference it."""

    exit_code = 5


class DanglingReferenceError(DocirError):
    """A delete is blocked because other documents link to the target."""

    exit_code = 5


class DuplicateDocumentIdError(DocirError):
    """More than one file claims an id, so a write that needs one was refused.

    Two routes, and the second is why the name is about the *state* rather than
    about the create path. A **create** hits it when the index's id counter is
    behind the canonical files — what a rebuild used to leave behind before
    ``reindex`` restored the counter. A **delete** hits it when two files
    already claim the id, which a merge of two branches on sequential ids
    produces: the index keeps one row per id, so every read of it names a file
    nobody chose (adr-3cfa867c8537).
    """

    exit_code = 5


class StaleWriteError(DocirError):
    """The document changed on disk since it was last read; write refused."""

    exit_code = 6


class UnknownIndexRevisionError(DocirError):
    """The index is stamped with a migration revision this build does not ship.

    Raised before Alembic is asked to upgrade it, because Alembic's own answer
    is a ``CommandError`` naming a revision id and nothing else — no store, no
    versions, no recovery — raised through every command that opens the index,
    ``reindex`` and ``doctor`` included (issue-38a4f13b1e61). Those two are the
    documented repair paths, so the state that needs them was the one state they
    could not be run in.

    Refusing rather than skipping the upgrade is the deliberate half. The
    equivalent peer check reads a newer index happily, on the grounds that every
    query names its columns and extra ones are harmless — but a peer is opened
    read-only and never migrated, while this build would go on to *write*
    through a schema it cannot see. ``0009`` happens to be additive with a
    server default; the next migration is not required to be, and there is no
    way to ask from here.
    """

    exit_code = 8


class DaemonError(DocirError):
    """The daemon transport failed in a way the caller must handle."""

    exit_code = 7


class DaemonTimeoutError(DaemonError):
    """The daemon took the request and then stopped sending anything at all.

    Separate from :class:`DaemonError` because the two demand opposite responses.
    A refused connection or a dead peer means the request never landed, so
    respawning the daemon and resending is safe — and is what
    ``SocketExecutor`` does. This one means the daemon *has* the request and may
    still be executing it; resending would run the command a second time, which
    for a write means a duplicate document. So this one is never retried.

    A running command keepalives every few seconds, so slow work no longer
    raises this — it means wedged or killed. That is why the message says so:
    the advice it used to give ("raise the timeout for a large corpus") pointed
    at the one cause that can no longer produce it.
    """


class DaemonCrashError(DaemonError):
    """The daemon took the request and then closed the connection unanswered.

    The sibling of :class:`DaemonTimeoutError`, and never retried for the same
    reason: the daemon acknowledges a request before it runs it, so a close
    *after* that frame means the command started and died partway. It used to
    read as "never landed" and be resent, and for ``add`` that was a second
    document — the first daemon had written its file before its commit failed
    (issue-d75df898a99a). A close with no frame at all is still the plain,
    resendable :class:`DaemonError`.
    """


class DaemonIndexReplacedError(DaemonError):
    """The index the daemon opened is no longer the file at the index path.

    The index is derived and gitignored, so deleting it is ordinary
    (``git clean -fdX``). A daemon's open connections keep the deleted file, so
    it answered reads from an index nobody could see and refused every write.
    The daemon checks before each request and refuses it *unexecuted* under
    this name, which is what makes it the one refusal ``SocketExecutor`` may
    answer by respawning and resending.
    """


# --- Agent instruction setup -----------------------------------------------


class AgentSetupError(DocirError):
    """A ``docir agent install/update`` request is not satisfiable as asked.

    Raised for usage errors such as requesting a global install of a target that
    has no global location (e.g. ``AGENTS.md``).
    """

    exit_code = 2
