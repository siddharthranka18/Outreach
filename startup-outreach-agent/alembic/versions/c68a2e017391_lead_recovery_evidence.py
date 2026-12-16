"""Persist early-stage provenance and recruiting contacts from live job posts."""

from alembic import op
import sqlalchemy as sa


revision = "c68a2e017391"
down_revision = "64e04d6ac19b"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("companies", sa.Column("seed_verified_on", sa.Date()))
    op.add_column("jobs", sa.Column("jd_contacts_json", sa.Text()))
    op.add_column("ats_boards", sa.Column("last_polled_at", sa.DateTime(timezone=True)))
    op.create_table("source_refreshes", sa.Column("source", sa.String(100), primary_key=True),
                    sa.Column("refreshed_on", sa.Date(), nullable=False))


def downgrade():
    op.drop_table("source_refreshes")
    with op.batch_alter_table("ats_boards") as batch:
        batch.drop_column("last_polled_at")
    with op.batch_alter_table("jobs") as batch:
        batch.drop_column("jd_contacts_json")
    with op.batch_alter_table("companies") as batch:
        batch.drop_column("seed_verified_on")
