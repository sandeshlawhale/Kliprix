"""LLM keys: several saved keys, each with a name, and the one to use at start (D-084).

Revision ID: 0008
Revises: 0007
Create Date: 2026-12-12

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0008"
down_revision: str | Sequence[str] | None = "0007"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema. The one D-053 row, if any, stays the key used at start."""
    op.add_column(
        "llm_credentials", sa.Column("name", sa.String(), nullable=False, server_default="")
    )
    op.add_column(
        "llm_credentials",
        sa.Column("use_at_start", sa.Integer(), nullable=False, server_default="0"),
    )
    op.execute("UPDATE llm_credentials SET use_at_start = 1")


def downgrade() -> None:
    """Downgrade schema (SQLite 3.35+ drops a column in place).

    D-053 code reads only row 1, so one key is kept there: the one used at start, else the newest.
    """
    op.execute(
        "DELETE FROM llm_credentials WHERE id NOT IN (SELECT id FROM llm_credentials"
        " ORDER BY use_at_start DESC, saved_at DESC, id DESC LIMIT 1)"
    )
    op.execute("UPDATE llm_credentials SET id = 1")
    op.drop_column("llm_credentials", "use_at_start")
    op.drop_column("llm_credentials", "name")
