"""add ZIM digests to book location

Revision ID: 7c8d9e0f1a2b
Revises: 5b6c7d8e9f0a
Create Date: 2026-12-17 10:00:00.000000

"""

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision = "7c8d9e0f1a2b"
down_revision = "5b6c7d8e9f0a"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("book_location", sa.Column("md5_digest", sa.Text(), nullable=True))
    op.add_column("book_location", sa.Column("sha1_digest", sa.Text(), nullable=True))
    op.add_column("book_location", sa.Column("sha256_digest", sa.Text(), nullable=True))


def downgrade():
    op.drop_column("book_location", "sha256_digest")
    op.drop_column("book_location", "sha1_digest")
    op.drop_column("book_location", "md5_digest")
