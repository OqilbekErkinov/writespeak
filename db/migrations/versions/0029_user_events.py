"""user events

Revision ID: 0029
Revises: 0028
Create Date: 2026-12-02

The owner's request (2026-12-02): follow what each user does in the bot step by step - where they stop, and
whether it is the payment - not only "signed up / made a check / paid".
- user_events: one row per step (bot/utils/events.py): the user, a short event key, a few small facts (JSON),
  the time. Written in batches by the bot; read by the panel's 📍 Qadamlar page and the user's profile.
- A new table only: nothing existing is rewritten or locked. The users from before it have no earlier steps -
  the panel counts only the people who signed up after the first recorded step.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0029"
down_revision: Union[str, None] = "0028"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "user_events",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("event", sa.String(64), nullable=False),
        sa.Column("meta", sa.JSON(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    op.create_index("ix_user_events_user_at", "user_events", ["user_id", "created_at"])
    op.create_index("ix_user_events_event_at", "user_events", ["event", "created_at"])
    op.create_index("ix_user_events_at", "user_events", ["created_at"])


def downgrade() -> None:
    op.drop_index("ix_user_events_at", table_name="user_events")
    op.drop_index("ix_user_events_event_at", table_name="user_events")
    op.drop_index("ix_user_events_user_at", table_name="user_events")
    op.drop_table("user_events")
