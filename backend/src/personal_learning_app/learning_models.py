"""학습 identity와 퀴즈 세션·생성 작업을 같은 ORM metadata에 등록합니다."""

from datetime import date, datetime
from uuid import UUID

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Integer,
    SmallInteger,
    Text,
    UniqueConstraint,
    Uuid,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from personal_learning_app.knowledge_models import Base


class LearningUnit(Base):
    __tablename__ = "learning_units"
    __table_args__ = (
        ForeignKeyConstraint(
            ["vault_id", "concept_id"],
            ["knowledge_concepts.vault_id", "knowledge_concepts.concept_id"],
            name="learning_units_concept",
        ),
        UniqueConstraint("vault_id", "concept_id", "objective", name="learning_units_identity"),
        CheckConstraint(
            "objective IN ('RECALL','UNDERSTAND','COMPARE','APPLY','ANALYZE')",
            name="learning_units_objective",
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    vault_id: Mapped[str] = mapped_column(Text)
    concept_id: Mapped[str] = mapped_column(Text)
    objective: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class GenerationRecipe(Base):
    __tablename__ = "generation_recipes"
    __table_args__ = (
        UniqueConstraint(
            "prior_version",
            "format",
            "objective",
            "reasoning_depth",
            "context_complexity",
            name="generation_recipes_identity",
        ),
        CheckConstraint("prior_version = 'recipe-prior-v1'", name="generation_recipes_prior"),
        CheckConstraint("format IN ('MCQ','SUBJECTIVE')", name="generation_recipes_format"),
        CheckConstraint(
            "objective IN ('RECALL','UNDERSTAND','COMPARE','APPLY','ANALYZE')",
            name="generation_recipes_objective",
        ),
        CheckConstraint("reasoning_depth BETWEEN 1 AND 4", name="generation_recipes_depth"),
        CheckConstraint("context_complexity BETWEEN 1 AND 4", name="generation_recipes_context"),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    prior_version: Mapped[str] = mapped_column(Text)
    format: Mapped[str] = mapped_column(Text)
    objective: Mapped[str] = mapped_column(Text)
    reasoning_depth: Mapped[int] = mapped_column(Integer)
    context_complexity: Mapped[int] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class LearningControl(Base):
    __tablename__ = "learning_control"
    __table_args__ = (
        CheckConstraint("id = 1", name="learning_control_singleton"),
        CheckConstraint(
            "NOT recovery_required OR (recovery_epoch IS NOT NULL AND projection_rebuild_required)",
            name="learning_control_recovery",
        ),
    )

    id: Mapped[int] = mapped_column(SmallInteger, primary_key=True, autoincrement=False)
    recovery_epoch: Mapped[UUID | None] = mapped_column(Uuid)
    recovery_required: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    projection_rebuild_required: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))


class DailySession(Base):
    __tablename__ = "daily_sessions"
    __table_args__ = (
        UniqueConstraint("session_date", name="daily_sessions_date"),
        CheckConstraint(
            "deadline_at = ((session_date + 1)::timestamp AT TIME ZONE 'Asia/Seoul')",
            name="daily_sessions_deadline",
        ),
        CheckConstraint("planned_count >= 0", name="daily_sessions_count"),
        CheckConstraint(
            "status IN ('PLANNED','READY','IN_PROGRESS','WAITING_FOR_GRADING','COMPLETED',"
            "'COMPLETED_WITH_UNGRADED','NO_VALID_ITEMS','FAILED','ABANDONED')",
            name="daily_sessions_status",
        ),
        CheckConstraint(
            "generation_status IN ('PENDING','QUEUED','RUNNING','RETRY_WAIT',"
            "'BLOCKED_BY_BUDGET','BLOCKED_BY_RECOVERY','READY','PARTIAL','EMPTY','FAILED','EXPIRED')",
            name="daily_sessions_generation_status",
        ),
        CheckConstraint(
            "(generation_status IN ('READY','PARTIAL')) = (published_at IS NOT NULL)",
            name="daily_sessions_publication",
        ),
        CheckConstraint(
            "status NOT IN ('READY','IN_PROGRESS','WAITING_FOR_GRADING','COMPLETED',"
            "'COMPLETED_WITH_UNGRADED') OR published_at IS NOT NULL",
            name="daily_sessions_public_progress",
        ),
        CheckConstraint(
            "(status IN ('COMPLETED','COMPLETED_WITH_UNGRADED','NO_VALID_ITEMS',"
            "'FAILED','ABANDONED') "
            "AND closed_at IS NOT NULL AND closed_reason IS NOT NULL) OR "
            "(status IN ('PLANNED','READY','IN_PROGRESS','WAITING_FOR_GRADING') "
            "AND closed_at IS NULL AND closed_reason IS NULL)",
            name="daily_sessions_closure",
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    session_date: Mapped[date] = mapped_column(Date)
    deadline_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(Text, server_default=text("'PLANNED'"))
    generation_status: Mapped[str] = mapped_column(Text, server_default=text("'PENDING'"))
    planned_count: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    closed_reason: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class QuizGenerationJob(Base):
    __tablename__ = "quiz_generation_jobs"
    __table_args__ = (
        UniqueConstraint("session_id", name="quiz_generation_jobs_session"),
        CheckConstraint(
            "status IN ('QUEUED','RUNNING','RETRY_WAIT','BLOCKED_BY_BUDGET','BLOCKED_BY_RECOVERY',"
            "'SUCCEEDED','FAILED','CANCELLED','EXPIRED')",
            name="quiz_generation_jobs_status",
        ),
        CheckConstraint(
            "(status = 'RUNNING' AND execution_token IS NOT NULL AND lease_expires_at IS NOT NULL) "
            "OR (status <> 'RUNNING' AND execution_token IS NULL AND lease_expires_at IS NULL)",
            name="quiz_generation_jobs_lease",
        ),
        CheckConstraint(
            "(status = 'BLOCKED_BY_RECOVERY' AND recovery_epoch IS NOT NULL "
            "AND recovery_previous_status IS NOT NULL "
            "AND recovery_previous_status IN ('QUEUED','RUNNING','RETRY_WAIT',"
            "'BLOCKED_BY_BUDGET')) "
            "OR (status <> 'BLOCKED_BY_RECOVERY' AND recovery_previous_status IS NULL)",
            name="quiz_generation_jobs_recovery",
        ),
        CheckConstraint(
            "recovery_approved_at IS NULL OR recovery_epoch IS NOT NULL",
            name="quiz_generation_jobs_approval",
        ),
        CheckConstraint(
            "jsonb_typeof(input_snapshot) = 'object' AND input_snapshot ? 'schema_version' "
            "AND input_snapshot -> 'schema_version' = '1'::jsonb",
            name="quiz_generation_jobs_snapshot",
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    session_id: Mapped[UUID] = mapped_column(Uuid, ForeignKey("daily_sessions.id"))
    status: Mapped[str] = mapped_column(Text, server_default=text("'QUEUED'"))
    input_snapshot: Mapped[dict] = mapped_column(JSONB)
    execution_token: Mapped[UUID | None] = mapped_column(Uuid)
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    next_run_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    recovery_epoch: Mapped[UUID | None] = mapped_column(Uuid)
    recovery_previous_status: Mapped[str | None] = mapped_column(Text)
    recovery_approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
