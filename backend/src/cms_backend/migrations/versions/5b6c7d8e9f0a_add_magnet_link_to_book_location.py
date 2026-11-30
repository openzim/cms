"""add magnet link to book location

Revision ID: 5b6c7d8e9f0a
Revises: d3e4f5a6b7c8
Create Date: 2026-11-30 11:30:00.000000

"""

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision = "5b6c7d8e9f0a"
down_revision = "d3e4f5a6b7c8"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("book_location", sa.Column("magnet_link", sa.Text(), nullable=True))


def downgrade():
    op.drop_column("book_location", "magnet_link")
