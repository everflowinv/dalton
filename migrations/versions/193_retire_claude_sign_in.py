"""Migration 193: upstream retires the Claude sign-in here; this build keeps it.

DALTON-HOOK(claude-oauth): the ``claude-oauth`` provider stays, so nothing
stored on it is touched. The revision stays in the chain, empty, for the
migrations after it.
"""

revision = "193"
down_revision = "192"
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
