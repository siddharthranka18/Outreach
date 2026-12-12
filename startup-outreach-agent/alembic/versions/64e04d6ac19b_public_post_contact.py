"""Store a lead's verified public contact separately from generated text."""

from alembic import op
import sqlalchemy as sa

revision = "64e04d6ac19b"
down_revision = "de44675fd601"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("jobs", sa.Column("public_contact_email", sa.Text(), nullable=True))


def downgrade():
    with op.batch_alter_table("jobs") as batch:
        batch.drop_column("public_contact_email")
