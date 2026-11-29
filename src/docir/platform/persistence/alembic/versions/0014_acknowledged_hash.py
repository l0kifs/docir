"""what docir last showed a caller of each document

Adds ``documents.acknowledged_hash``: the ``content_hash`` of the version docir
last wrote, or last returned in full through ``get``. ``--replace-body`` is
refused when the file no longer hashes to it, so the guard asks "did the file
change since docir last showed it to anybody?" rather than "does the file differ
from the index?" — a question the daemon's watcher answered "no" a second after
every hand edit, by re-indexing it.

Nullable with no backfill, and null is the correct reading: an index built by an
earlier release has no record of what any caller saw, and the guard falls back
to the old file-versus-index comparison for a document with none. Inventing one
here — the indexed hash, say — would claim a read that never happened. The value
lives only in the index, like the id counter: deleting the index loses it, and
the fallback is what remains.

Revision ID: 0014
Revises: 0013
Create Date: 2026-11-29
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0014"
down_revision: str | None = "0013"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("documents", sa.Column("acknowledged_hash", sa.String(), nullable=True))


def downgrade() -> None:
    op.drop_column("documents", "acknowledged_hash")
