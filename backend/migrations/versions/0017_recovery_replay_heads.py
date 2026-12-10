"""복구 replay의 승인 head와 이전 작업의 종료 사유를 보존합니다."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0017_recovery_replay_heads"
down_revision = "0016_grading_attempts"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("learning_replay_jobs", sa.Column("recovery_heads", postgresql.JSONB()))
    op.add_column("learning_replay_jobs", sa.Column("closed_reason", sa.Text()))
    op.create_check_constraint(
        "learning_replay_jobs_heads",
        "learning_replay_jobs",
        "recovery_heads IS NULL OR jsonb_typeof(recovery_heads) = 'array'",
    )
    op.create_check_constraint(
        "learning_replay_jobs_closed_reason",
        "learning_replay_jobs",
        "closed_reason IS NULL OR status = 'CANCELLED'",
    )


def downgrade() -> None:
    op.drop_constraint("learning_replay_jobs_closed_reason", "learning_replay_jobs")
    op.drop_constraint("learning_replay_jobs_heads", "learning_replay_jobs")
    op.drop_column("learning_replay_jobs", "closed_reason")
    op.drop_column("learning_replay_jobs", "recovery_heads")
