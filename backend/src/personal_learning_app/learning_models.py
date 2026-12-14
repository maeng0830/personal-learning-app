"""학습 identity와 퀴즈 세션·생성 작업을 같은 ORM metadata에 등록합니다."""

from datetime import date, datetime
from decimal import Decimal
from uuid import UUID

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    Float,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    Numeric,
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


class LlmInputCount(Base):
    __tablename__ = "llm_input_counts"
    __table_args__ = (
        CheckConstraint("body_hash ~ '^[0-9a-f]{64}$'", name="llm_count_hash"),
        CheckConstraint("tokens BETWEEN 1 AND 272000", name="llm_count_range"),
    )

    request_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    body_hash: Mapped[str] = mapped_column(Text)
    tokens: Mapped[int | None] = mapped_column(Integer)


class LlmModelCatalog(Base):
    __tablename__ = "llm_model_catalogs"
    __table_args__ = (
        CheckConstraint("key_digest ~ '^[0-9a-f]{64}$'", name="catalog_digest"),
        CheckConstraint("jsonb_typeof(models) = 'object'", name="catalog_models"),
    )

    key_digest: Mapped[str] = mapped_column(Text, primary_key=True)
    models: Mapped[dict] = mapped_column(JSONB)
    synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error: Mapped[str | None] = mapped_column(Text)


class LlmPolicy(Base):
    __tablename__ = "llm_policies"
    __table_args__ = (
        CheckConstraint(
            "purpose IN ('QUIZ_GENERATION','SUBJECTIVE_GRADING')", name="llm_policies_purpose"
        ),
        CheckConstraint("provider = 'OPENAI'", name="llm_policies_provider"),
        CheckConstraint("length(model) BETWEEN 1 AND 128", name="llm_policies_model"),
        CheckConstraint("max_output_tokens BETWEEN 16 AND 128000", name="llm_policies_output"),
        CheckConstraint("timeout_seconds > 0", name="llm_policies_timeout"),
        CheckConstraint("version > 0", name="llm_policies_version"),
    )

    purpose: Mapped[str] = mapped_column(Text, primary_key=True)
    provider: Mapped[str] = mapped_column(Text)
    model: Mapped[str] = mapped_column(Text)
    max_output_tokens: Mapped[int] = mapped_column(Integer)
    timeout_seconds: Mapped[int] = mapped_column(Integer)
    version: Mapped[int] = mapped_column(Integer)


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


class LearningUnitState(Base):
    __tablename__ = "learning_unit_states"
    __table_args__ = (
        CheckConstraint("source_version >= 0", name="learning_unit_states_version"),
        CheckConstraint(
            "algorithm_version = 'simple-learning-v1'", name="learning_unit_states_algorithm"
        ),
        CheckConstraint("theta BETWEEN -3 AND 3", name="learning_unit_states_theta"),
        CheckConstraint("uncertainty BETWEEN 0 AND 1", name="learning_unit_states_uncertainty"),
        CheckConstraint(
            "effective_answer_count > 0 AND correct_count >= 0 AND partial_count >= 0 "
            "AND incorrect_count >= 0 AND "
            "effective_answer_count = correct_count + partial_count + incorrect_count",
            name="learning_unit_states_counts",
        ),
        CheckConstraint(
            "high_confidence_error_count BETWEEN 0 AND LEAST(5, incorrect_count)",
            name="learning_unit_states_risk",
        ),
        CheckConstraint("interval_days BETWEEN 1 AND 30", name="learning_unit_states_interval"),
        CheckConstraint(
            "isfinite(last_answer_at) AND isfinite(next_review_at) AND "
            "EXTRACT(EPOCH FROM (next_review_at - last_answer_at)) = interval_days * 86400",
            name="learning_unit_states_review",
        ),
    )

    unit_id: Mapped[UUID] = mapped_column(Uuid, ForeignKey("learning_units.id"), primary_key=True)
    source_version: Mapped[int] = mapped_column(BigInteger)
    algorithm_version: Mapped[str] = mapped_column(Text)
    theta: Mapped[float] = mapped_column(Float)
    uncertainty: Mapped[float] = mapped_column(Float)
    effective_answer_count: Mapped[int] = mapped_column(BigInteger)
    correct_count: Mapped[int] = mapped_column(BigInteger)
    partial_count: Mapped[int] = mapped_column(BigInteger)
    incorrect_count: Mapped[int] = mapped_column(BigInteger)
    interval_days: Mapped[int] = mapped_column(Integer)
    next_review_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    last_answer_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    high_confidence_error_count: Mapped[int] = mapped_column(Integer)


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


class RecipeState(Base):
    __tablename__ = "recipe_states"
    __table_args__ = (
        CheckConstraint("source_version >= 0", name="recipe_states_version"),
        CheckConstraint("algorithm_version = 'simple-learning-v1'", name="recipe_states_algorithm"),
        CheckConstraint("calibration_offset BETWEEN -1 AND 1", name="recipe_states_offset"),
        CheckConstraint("effective_answer_count > 0", name="recipe_states_count"),
    )

    recipe_id: Mapped[UUID] = mapped_column(
        Uuid, ForeignKey("generation_recipes.id"), primary_key=True
    )
    source_version: Mapped[int] = mapped_column(BigInteger)
    algorithm_version: Mapped[str] = mapped_column(Text)
    calibration_offset: Mapped[float] = mapped_column(Float)
    effective_answer_count: Mapped[int] = mapped_column(BigInteger)


class LearningControl(Base):
    __tablename__ = "learning_control"
    __table_args__ = (
        CheckConstraint("id = 1", name="learning_control_singleton"),
        CheckConstraint("next_receipt_seq > 0", name="learning_control_receipt"),
        CheckConstraint(
            "source_version >= published_source_version AND published_source_version >= 0",
            name="learning_control_versions",
        ),
        CheckConstraint(
            "NOT recovery_required OR (recovery_epoch IS NOT NULL AND projection_rebuild_required)",
            name="learning_control_recovery",
        ),
    )

    id: Mapped[int] = mapped_column(SmallInteger, primary_key=True, autoincrement=False)
    next_receipt_seq: Mapped[int] = mapped_column(BigInteger, server_default=text("1"))
    source_version: Mapped[int] = mapped_column(BigInteger, server_default=text("0"))
    published_source_version: Mapped[int] = mapped_column(BigInteger, server_default=text("0"))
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


class QuizSlot(Base):
    __tablename__ = "quiz_slots"
    __table_args__ = (
        UniqueConstraint("generation_job_id", "slot_no", name="quiz_slots_number"),
        UniqueConstraint("generation_job_id", "unit_id", name="quiz_slots_unit"),
        CheckConstraint("slot_no > 0", name="quiz_slots_positive_number"),
        CheckConstraint(
            "status IN ('PENDING','GENERATING','VALIDATED','EXCLUDED')", name="quiz_slots_status"
        ),
        CheckConstraint(
            "jsonb_typeof(input_snapshot) = 'object' AND input_snapshot ? 'slot_no' "
            "AND input_snapshot -> 'slot_no' = to_jsonb(slot_no)",
            name="quiz_slots_snapshot",
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    generation_job_id: Mapped[UUID] = mapped_column(Uuid, ForeignKey("quiz_generation_jobs.id"))
    slot_no: Mapped[int] = mapped_column(Integer)
    unit_id: Mapped[UUID] = mapped_column(Uuid, ForeignKey("learning_units.id"))
    recipe_id: Mapped[UUID] = mapped_column(Uuid, ForeignKey("generation_recipes.id"))
    input_snapshot: Mapped[dict] = mapped_column(JSONB)
    status: Mapped[str] = mapped_column(Text, server_default=text("'PENDING'"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class QuizItem(Base):
    __tablename__ = "quiz_items"
    __table_args__ = (
        UniqueConstraint("slot_id", name="quiz_items_slot"),
        CheckConstraint("version = 1", name="quiz_items_version"),
        CheckConstraint("format IN ('MCQ','SUBJECTIVE')", name="quiz_items_format"),
        CheckConstraint("estimated_b BETWEEN -3 AND 3", name="quiz_items_difficulty"),
        CheckConstraint(
            "jsonb_typeof(data) = 'object' AND data ? 'format' "
            "AND data -> 'format' = to_jsonb(format)",
            name="quiz_items_data",
        ),
        CheckConstraint(
            "jsonb_typeof(parameters_snapshot) = 'object' "
            "AND parameters_snapshot ? 'algorithm_version' "
            "AND parameters_snapshot -> 'algorithm_version' = to_jsonb('simple-learning-v1'::text)",
            name="quiz_items_parameters",
        ),
        CheckConstraint(
            "(invalidated_at IS NULL AND invalidation_reason IS NULL) OR "
            "(invalidated_at IS NOT NULL AND invalidation_reason IS NOT NULL)",
            name="quiz_items_invalidation",
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    slot_id: Mapped[UUID] = mapped_column(Uuid, ForeignKey("quiz_slots.id"))
    version: Mapped[int] = mapped_column(Integer, server_default=text("1"))
    format: Mapped[str] = mapped_column(Text)
    estimated_b: Mapped[float] = mapped_column(Float)
    data: Mapped[dict] = mapped_column(JSONB)
    parameters_snapshot: Mapped[dict] = mapped_column(JSONB)
    invalidated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    invalidation_reason: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class QuizItemClaim(Base):
    __tablename__ = "quiz_item_claims"
    __table_args__ = (
        ForeignKeyConstraint(
            ["import_id", "vault_id", "claim_id"],
            [
                "knowledge_claim_versions.import_id",
                "knowledge_claim_versions.vault_id",
                "knowledge_claim_versions.claim_id",
            ],
            name="quiz_item_claims_version",
        ),
        CheckConstraint("verification_revision > 0", name="quiz_item_claims_revision"),
        CheckConstraint("content_hash ~ '^[0-9a-f]{64}$'", name="quiz_item_claims_hash"),
        CheckConstraint(
            "jsonb_typeof(claim_snapshot) = 'object' AND claim_snapshot ? 'claim_id' "
            "AND claim_snapshot -> 'claim_id' = to_jsonb(claim_id)",
            name="quiz_item_claims_snapshot",
        ),
    )

    item_id: Mapped[UUID] = mapped_column(Uuid, ForeignKey("quiz_items.id"), primary_key=True)
    vault_id: Mapped[str] = mapped_column(Text, primary_key=True)
    claim_id: Mapped[str] = mapped_column(Text, primary_key=True)
    import_id: Mapped[UUID] = mapped_column(Uuid)
    content_hash: Mapped[str] = mapped_column(Text)
    verification_revision: Mapped[int] = mapped_column(BigInteger)
    claim_snapshot: Mapped[dict] = mapped_column(JSONB)


class GenerationRequest(Base):
    __tablename__ = "generation_requests"
    __table_args__ = (
        CheckConstraint("input_hash ~ '^[0-9a-f]{64}$'", name="generation_requests_hash"),
        CheckConstraint(
            "COALESCE(jsonb_typeof(input_snapshot) = 'object' AND "
            "input_snapshot -> 'schema_version' = '1'::jsonb AND "
            "input_snapshot -> 'purpose' = to_jsonb('QUIZ_GENERATION'::text) AND "
            "input_snapshot -> 'request_id' = to_jsonb(id::text), false)",
            name="generation_requests_snapshot",
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    job_id: Mapped[UUID] = mapped_column(Uuid, ForeignKey("quiz_generation_jobs.id"))
    input_snapshot: Mapped[dict] = mapped_column(JSONB)
    input_hash: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class GenerationRequestSlot(Base):
    __tablename__ = "generation_request_slots"
    __table_args__ = (
        UniqueConstraint("slot_id", "quality_round", name="generation_request_slots_round"),
        CheckConstraint("quality_round BETWEEN 1 AND 3", name="generation_request_slots_limit"),
    )

    request_id: Mapped[UUID] = mapped_column(
        Uuid, ForeignKey("generation_requests.id"), primary_key=True
    )
    slot_id: Mapped[UUID] = mapped_column(Uuid, ForeignKey("quiz_slots.id"), primary_key=True)
    quality_round: Mapped[int] = mapped_column(SmallInteger)


class GenerationAttempt(Base):
    __tablename__ = "generation_attempts"
    __table_args__ = (
        UniqueConstraint("request_id", "attempt_no", name="generation_attempts_number"),
        CheckConstraint("attempt_no BETWEEN 1 AND 3", name="generation_attempts_limit"),
        CheckConstraint(
            "(status = 'STARTED' AND finished_at IS NULL AND result IS NULL AND "
            "error_code IS NULL AND retry_not_before IS NULL) OR "
            "(status = 'RESPONDED' AND finished_at IS NOT NULL AND result IS NOT NULL AND "
            "error_code IS NULL AND retry_not_before IS NULL) OR "
            "(status = 'FAILED' AND finished_at IS NOT NULL AND result IS NULL AND "
            "error_code IS NOT NULL)",
            name="generation_attempts_state",
        ),
        CheckConstraint(
            "error_code IS NULL OR error_code IN ('TIMEOUT','TRANSIENT_ERROR','RATE_LIMITED',"
            "'NOT_CONFIGURED','PERMANENT_ERROR','SCRIPT_EXHAUSTED','UNEXPECTED_REQUEST')",
            name="generation_attempts_error",
        ),
        CheckConstraint(
            "isfinite(started_at) AND (finished_at IS NULL OR "
            "(isfinite(finished_at) AND finished_at >= started_at)) AND "
            "(retry_not_before IS NULL OR (status = 'FAILED' AND attempt_no < 3 AND "
            "error_code IN ('TIMEOUT','TRANSIENT_ERROR','RATE_LIMITED') AND "
            "isfinite(retry_not_before) AND retry_not_before >= finished_at))",
            name="generation_attempts_times",
        ),
        CheckConstraint(
            "result IS NULL OR jsonb_typeof(result) = 'object'", name="generation_attempts_result"
        ),
        CheckConstraint(
            "retry_after_seconds IS NULL OR (status = 'FAILED' AND "
            "retry_after_seconds BETWEEN 0 AND 2147483647)",
            name="generation_attempts_retry_after",
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    request_id: Mapped[UUID] = mapped_column(Uuid, ForeignKey("generation_requests.id"))
    attempt_no: Mapped[int] = mapped_column(SmallInteger)
    execution_token: Mapped[UUID] = mapped_column(Uuid)
    recovery_epoch: Mapped[UUID | None] = mapped_column(Uuid)
    status: Mapped[str] = mapped_column(Text, server_default=text("'STARTED'"))
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    result: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True))
    error_code: Mapped[str | None] = mapped_column(Text)
    retry_not_before: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    retry_after_seconds: Mapped[int | None] = mapped_column(Integer)


class QuizResponse(Base):
    __tablename__ = "responses"
    __table_args__ = (
        UniqueConstraint("item_id", name="responses_item"),
        UniqueConstraint("submission_key", name="responses_submission"),
        UniqueConstraint("receipt_seq", name="responses_receipt"),
        CheckConstraint("question_version = 1", name="responses_version"),
        CheckConstraint("confidence BETWEEN 1 AND 4", name="responses_confidence"),
        CheckConstraint("receipt_seq > 0", name="responses_positive_receipt"),
        CheckConstraint(
            "COALESCE(jsonb_typeof(answer) = 'object' AND ((answer -> 'format' = '\"MCQ\"'::jsonb "
            "AND answer ? 'choice_id' AND jsonb_typeof(answer -> 'choice_id') = 'string') OR "
            "(answer -> 'format' = '\"SUBJECTIVE\"'::jsonb AND answer ? 'text' "
            "AND jsonb_typeof(answer -> 'text') = 'string')) AND answer ? 'format', false)",
            name="responses_answer",
        ),
        CheckConstraint(
            "jsonb_typeof(input_snapshot) = 'object' AND input_snapshot ? 'schema_version' "
            "AND input_snapshot -> 'schema_version' = '1'::jsonb",
            name="responses_snapshot",
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    item_id: Mapped[UUID] = mapped_column(Uuid, ForeignKey("quiz_items.id"))
    submission_key: Mapped[UUID] = mapped_column(Uuid)
    question_version: Mapped[int] = mapped_column(Integer)
    confidence: Mapped[int] = mapped_column(Integer)
    receipt_seq: Mapped[int] = mapped_column(BigInteger)
    accepted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    answer: Mapped[dict] = mapped_column(JSONB)
    input_snapshot: Mapped[dict] = mapped_column(JSONB)


class GradingJob(Base):
    __tablename__ = "grading_jobs"
    __table_args__ = (
        UniqueConstraint("response_id", name="grading_jobs_response"),
        CheckConstraint(
            "status IN ('QUEUED','RUNNING','RETRY_WAIT','BLOCKED_BY_RECOVERY',"
            "'SUCCEEDED','FAILED','CANCELLED')",
            name="grading_jobs_status",
        ),
        CheckConstraint(
            "(status = 'RUNNING' AND execution_token IS NOT NULL AND lease_expires_at IS NOT NULL) "
            "OR (status <> 'RUNNING' AND execution_token IS NULL AND lease_expires_at IS NULL)",
            name="grading_jobs_lease",
        ),
        CheckConstraint(
            "(status = 'BLOCKED_BY_RECOVERY' AND recovery_epoch IS NOT NULL "
            "AND recovery_previous_status IS NOT NULL "
            "AND recovery_previous_status IN ('QUEUED','RUNNING','RETRY_WAIT')) "
            "OR (status <> 'BLOCKED_BY_RECOVERY' AND recovery_previous_status IS NULL)",
            name="grading_jobs_recovery",
        ),
        CheckConstraint(
            "COALESCE(jsonb_typeof(input_snapshot) = 'object' "
            "AND input_snapshot -> 'schema_version' = '1'::jsonb "
            "AND (input_snapshot ->> 'execution_backend' IN ('SCRIPTED','UNCONFIGURED') "
            "OR (input_snapshot ->> 'execution_backend' = 'OPENAI' "
            "AND jsonb_typeof(input_snapshot -> 'execution') = 'object')) "
            "AND input_snapshot -> 'request' -> 'schema_version' = '1'::jsonb "
            "AND input_snapshot -> 'request' -> 'purpose' = '\"SUBJECTIVE_GRADING\"'::jsonb "
            "AND input_snapshot -> 'request' -> 'response_id' = "
            "to_jsonb(response_id::text), false)",
            name="grading_jobs_snapshot",
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    response_id: Mapped[UUID] = mapped_column(Uuid, ForeignKey("responses.id"))
    status: Mapped[str] = mapped_column(Text, server_default=text("'QUEUED'"))
    input_snapshot: Mapped[dict] = mapped_column(JSONB)
    execution_token: Mapped[UUID | None] = mapped_column(Uuid)
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    next_run_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    recovery_epoch: Mapped[UUID | None] = mapped_column(Uuid)
    recovery_previous_status: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class GradingAttempt(Base):
    __tablename__ = "grading_attempts"
    __table_args__ = (
        UniqueConstraint("job_id", "attempt_no", name="grading_attempts_number"),
        CheckConstraint("attempt_no BETWEEN 1 AND 3", name="grading_attempts_limit"),
        CheckConstraint("input_hash ~ '^[0-9a-f]{64}$'", name="grading_attempts_hash"),
        CheckConstraint(
            "(status='STARTED' AND finished_at IS NULL AND result IS NULL AND error_code IS NULL "
            "AND retry_not_before IS NULL AND retry_after_seconds IS NULL) OR "
            "(status='RESPONDED' AND finished_at IS NOT NULL AND result IS NOT NULL "
            "AND error_code IS NULL AND retry_not_before IS NULL "
            "AND retry_after_seconds IS NULL) OR "
            "(status='FAILED' AND finished_at IS NOT NULL AND result IS NULL "
            "AND error_code IS NOT NULL)",
            name="grading_attempts_state",
        ),
        CheckConstraint(
            "error_code IS NULL OR error_code IN ('TIMEOUT','TRANSIENT_ERROR','RATE_LIMITED',"
            "'INVALID_OUTPUT','OUTPUT_TOO_LARGE','NOT_CONFIGURED','PERMANENT_ERROR',"
            "'SCRIPT_EXHAUSTED','UNEXPECTED_REQUEST','BUDGET_UNAVAILABLE')",
            name="grading_attempts_error",
        ),
        CheckConstraint(
            "isfinite(started_at) AND (finished_at IS NULL OR (isfinite(finished_at) "
            "AND finished_at>=started_at)) AND (retry_not_before IS NULL OR "
            "(status='FAILED' AND attempt_no<3 AND error_code IN "
            "('TIMEOUT','TRANSIENT_ERROR','RATE_LIMITED') AND isfinite(retry_not_before) "
            "AND retry_not_before>=finished_at))",
            name="grading_attempts_times",
        ),
        CheckConstraint(
            "result IS NULL OR jsonb_typeof(result)='object'", name="grading_attempts_result"
        ),
        CheckConstraint(
            "retry_after_seconds IS NULL OR (status='FAILED' "
            "AND retry_after_seconds BETWEEN 0 AND 2147483647)",
            name="grading_attempts_retry_after",
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    job_id: Mapped[UUID] = mapped_column(Uuid, ForeignKey("grading_jobs.id"))
    request_id: Mapped[UUID] = mapped_column(Uuid)
    input_hash: Mapped[str] = mapped_column(Text)
    attempt_no: Mapped[int] = mapped_column(SmallInteger)
    execution_token: Mapped[UUID] = mapped_column(Uuid)
    recovery_epoch: Mapped[UUID | None] = mapped_column(Uuid)
    status: Mapped[str] = mapped_column(Text, server_default=text("'STARTED'"))
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    result: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True))
    error_code: Mapped[str | None] = mapped_column(Text)
    retry_not_before: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    retry_after_seconds: Mapped[int | None] = mapped_column(Integer)


class GradingOutcome(Base):
    __tablename__ = "grading_outcomes"
    __table_args__ = (
        UniqueConstraint("response_id", name="grading_outcomes_response"),
        CheckConstraint(
            "status IN ('GRADED','UNCERTAIN','FAILED','SKIPPED_BUDGET','INVALIDATED')",
            name="grading_outcomes_status",
        ),
        CheckConstraint(
            "(grading_version = 'mcq-v1' AND max_score = 1 "
            "AND status IN ('GRADED','INVALIDATED')) OR "
            "(grading_version = 'subjective-grading-v1' AND max_score = 3)",
            name="grading_outcomes_version",
        ),
        CheckConstraint(
            "(status = 'GRADED' AND score IS NOT NULL AND score BETWEEN 0 AND max_score "
            "AND reason IS NULL) OR (status <> 'GRADED' AND score IS NULL AND reason IS NOT NULL)",
            name="grading_outcomes_score",
        ),
        CheckConstraint(
            "char_length(feedback) BETWEEN 1 AND 8000", name="grading_outcomes_feedback"
        ),
        CheckConstraint(
            "reason IS NULL OR char_length(reason) BETWEEN 1 AND 1000",
            name="grading_outcomes_reason",
        ),
        CheckConstraint(
            "COALESCE(jsonb_typeof(data) = 'object' AND data -> 'schema_version' = '1'::jsonb "
            "AND data -> 'grading_version' = to_jsonb(grading_version) "
            "AND data -> 'status' = to_jsonb(status), false)",
            name="grading_outcomes_data",
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    response_id: Mapped[UUID] = mapped_column(Uuid, ForeignKey("responses.id"))
    status: Mapped[str] = mapped_column(Text)
    score: Mapped[int | None] = mapped_column(Integer)
    max_score: Mapped[int] = mapped_column(Integer)
    reason: Mapped[str | None] = mapped_column(Text)
    feedback: Mapped[str] = mapped_column(Text)
    grading_version: Mapped[str] = mapped_column(Text)
    data: Mapped[dict] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class LearningEvent(Base):
    __tablename__ = "learning_events"
    __table_args__ = (
        UniqueConstraint("response_id", "event_type", name="learning_events_cause"),
        UniqueConstraint("source_version", name="learning_events_version"),
        CheckConstraint("event_type IN ('GRADED','EXCLUDED')", name="learning_events_type"),
        CheckConstraint("source_version > 0 AND receipt_seq > 0", name="learning_events_positive"),
        CheckConstraint(
            "COALESCE(jsonb_typeof(data) = 'object' AND data -> 'schema_version' = '1'::jsonb "
            "AND data -> 'event_type' = to_jsonb(event_type) "
            "AND jsonb_typeof(data -> 'observation') = 'object' "
            "AND data -> 'observation' -> 'response_id' = to_jsonb(response_id::text) "
            "AND data -> 'observation' -> 'receipt_seq' = to_jsonb(receipt_seq) "
            "AND data -> 'observation' -> 'valid' = to_jsonb(event_type = 'GRADED'), false)",
            name="learning_events_snapshot",
        ),
        CheckConstraint(
            "COALESCE(data -> 'observation' -> 'max_score' IN ('1'::jsonb,'3'::jsonb) AND "
            "(data -> 'observation' -> 'score' IN ('0'::jsonb,'1'::jsonb,'2'::jsonb,'3'::jsonb) "
            "OR (event_type = 'EXCLUDED' AND data -> 'observation' -> 'score' = 'null'::jsonb)) "
            "AND (data -> 'observation' -> 'max_score' = '3'::jsonb OR "
            "data -> 'observation' -> 'score' IN ('0'::jsonb,'1'::jsonb,'null'::jsonb)), false)",
            name="learning_events_score",
        ),
        CheckConstraint(
            "COALESCE((event_type = 'GRADED' AND data -> 'invalidation' = 'null'::jsonb) OR "
            "(event_type = 'EXCLUDED' AND jsonb_typeof(data -> 'invalidation') = 'object' "
            "AND jsonb_typeof(data -> 'invalidation' -> 'at') = 'string' "
            "AND jsonb_typeof(data -> 'invalidation' -> 'reason') = 'string' "
            "AND char_length(data -> 'invalidation' ->> 'reason') > 0), false)",
            name="learning_events_invalidation",
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    response_id: Mapped[UUID] = mapped_column(Uuid, ForeignKey("responses.id"))
    outcome_id: Mapped[UUID] = mapped_column(Uuid, ForeignKey("grading_outcomes.id"))
    source_version: Mapped[int] = mapped_column(BigInteger)
    event_type: Mapped[str] = mapped_column(Text)
    receipt_seq: Mapped[int] = mapped_column(BigInteger)
    unit_id: Mapped[UUID] = mapped_column(Uuid, ForeignKey("learning_units.id"))
    recipe_id: Mapped[UUID] = mapped_column(Uuid, ForeignKey("generation_recipes.id"))
    data: Mapped[dict] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class LearningReplayJob(Base):
    __tablename__ = "learning_replay_jobs"
    __table_args__ = (
        Index(
            "learning_replay_jobs_active",
            text("(true)"),
            unique=True,
            postgresql_where=text(
                "status IN ('QUEUED','RUNNING','RETRY_WAIT','BLOCKED_BY_RECOVERY')"
            ),
        ),
        CheckConstraint(
            "status IN ('QUEUED','RUNNING','RETRY_WAIT','BLOCKED_BY_RECOVERY',"
            "'SUCCEEDED','FAILED','CANCELLED')",
            name="learning_replay_jobs_status",
        ),
        CheckConstraint(
            "target_source_version IS NULL OR target_source_version >= 0",
            name="learning_replay_jobs_target",
        ),
        CheckConstraint(
            "(status = 'RUNNING' AND execution_token IS NOT NULL AND lease_expires_at IS NOT NULL "
            "AND target_source_version IS NOT NULL) OR (status <> 'RUNNING' "
            "AND execution_token IS NULL AND lease_expires_at IS NULL)",
            name="learning_replay_jobs_lease",
        ),
        CheckConstraint(
            "(status = 'BLOCKED_BY_RECOVERY' AND recovery_epoch IS NOT NULL "
            "AND recovery_previous_status IS NOT NULL "
            "AND recovery_previous_status IN ('QUEUED','RUNNING','RETRY_WAIT') "
            "AND (recovery_previous_status <> 'RUNNING' OR target_source_version IS NOT NULL)) "
            "OR (status <> 'BLOCKED_BY_RECOVERY' AND recovery_previous_status IS NULL)",
            name="learning_replay_jobs_recovery",
        ),
        CheckConstraint(
            "status <> 'SUCCEEDED' OR target_source_version IS NOT NULL",
            name="learning_replay_jobs_success",
        ),
        CheckConstraint(
            "recovery_heads IS NULL OR jsonb_typeof(recovery_heads) = 'array'",
            name="learning_replay_jobs_heads",
        ),
        CheckConstraint(
            "closed_reason IS NULL OR status = 'CANCELLED'",
            name="learning_replay_jobs_closed_reason",
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    status: Mapped[str] = mapped_column(Text, server_default=text("'QUEUED'"))
    target_source_version: Mapped[int | None] = mapped_column(BigInteger)
    execution_token: Mapped[UUID | None] = mapped_column(Uuid)
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    next_run_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    recovery_epoch: Mapped[UUID | None] = mapped_column(Uuid)
    recovery_previous_status: Mapped[str | None] = mapped_column(Text)
    recovery_heads: Mapped[list | None] = mapped_column(JSONB(none_as_null=True))
    closed_reason: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class LlmBudgetMonth(Base):
    __tablename__ = "llm_budget_months"
    __table_args__ = (
        CheckConstraint("isfinite(month) AND EXTRACT(DAY FROM month)=1", name="budget_month_start"),
    )

    month: Mapped[date] = mapped_column(Date, primary_key=True)


class LlmReservation(Base):
    __tablename__ = "llm_reservations"
    __table_args__ = (
        CheckConstraint(
            "num_nonnulls(generation_attempt_id, grading_attempt_id)=1 AND "
            "attempt_id=coalesce(generation_attempt_id, grading_attempt_id)",
            name="reservation_attempt",
        ),
        CheckConstraint(
            "isfinite(reserved_at) AND "
            "month=date_trunc('month', reserved_at AT TIME ZONE 'Asia/Seoul')::date",
            name="reservation_month",
        ),
        CheckConstraint("reserved_usd > 0 AND reserved_usd <= 10", name="reservation_amount"),
        CheckConstraint(
            "COALESCE(jsonb_typeof(call_snapshot)='object' AND "
            "call_snapshot #>> '{policy,purpose}' = CASE WHEN generation_attempt_id IS NOT NULL "
            "THEN 'QUIZ_GENERATION' ELSE 'SUBJECTIVE_GRADING' END, false)",
            name="reservation_purpose",
        ),
        CheckConstraint("count_hash ~ '^[0-9a-f]{64}$'", name="reservation_count_hash"),
        Index("llm_reservation_month", "month"),
    )

    attempt_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    generation_attempt_id: Mapped[UUID | None] = mapped_column(ForeignKey("generation_attempts.id"))
    grading_attempt_id: Mapped[UUID | None] = mapped_column(ForeignKey("grading_attempts.id"))
    month: Mapped[date] = mapped_column(ForeignKey("llm_budget_months.month"))
    reserved_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    reserved_usd: Mapped[Decimal] = mapped_column(Numeric(20, 9))
    call_snapshot: Mapped[dict] = mapped_column(JSONB)
    count_hash: Mapped[str] = mapped_column(Text)


class LlmCostEvent(Base):
    __tablename__ = "llm_cost_events"
    __table_args__ = (
        CheckConstraint(
            "(status='SETTLED' AND amount_usd IS NOT NULL AND amount_usd >= 0 AND "
            "amount_usd <= 10) OR (status IN ('UNCONFIRMED','REVIEW') AND amount_usd IS NULL)",
            name="cost_event_state",
        ),
        CheckConstraint("jsonb_typeof(receipt)='object'", name="cost_event_receipt"),
        CheckConstraint("isfinite(recorded_at)", name="cost_event_time"),
        CheckConstraint(
            "occurrence >= 1 AND (status='REVIEW' OR occurrence=1)", name="cost_event_occurrence"
        ),
    )

    attempt_id: Mapped[UUID] = mapped_column(
        ForeignKey("llm_reservations.attempt_id"), primary_key=True
    )
    status: Mapped[str] = mapped_column(Text, primary_key=True)
    occurrence: Mapped[int] = mapped_column(Integer, primary_key=True, server_default=text("1"))
    amount_usd: Mapped[Decimal | None] = mapped_column(Numeric(20, 9))
    receipt: Mapped[dict] = mapped_column(JSONB)
    error_code: Mapped[str | None] = mapped_column(Text)
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class LlmRestoreWindow(Base):
    __tablename__ = "llm_restore_windows"
    __table_args__ = (
        CheckConstraint(
            "isfinite(start_month) AND EXTRACT(DAY FROM start_month)=1", name="restore_window_month"
        ),
    )

    recovery_epoch: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    start_month: Mapped[date] = mapped_column(Date, primary_key=True)


class LlmReconciliation(Base):
    __tablename__ = "llm_reconciliations"
    __table_args__ = (
        CheckConstraint("source IN ('PROJECT','KEY')", name="reconciliation_source"),
        CheckConstraint("evidence_hash ~ '^[0-9a-f]{64}$'", name="reconciliation_evidence"),
        CheckConstraint("operator ~ '^[A-Za-z0-9_.-]{1,64}$'", name="reconciliation_operator"),
        CheckConstraint("isfinite(confirmed_at)", name="reconciliation_time"),
        CheckConstraint(
            "(recovery_epoch IS NULL) = (backup_month IS NULL) AND "
            "isfinite(backup_month) AND EXTRACT(DAY FROM backup_month)=1",
            name="reconciliation_backup",
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    recovery_epoch: Mapped[UUID | None] = mapped_column(Uuid, unique=True)
    backup_month: Mapped[date | None] = mapped_column(Date)
    source: Mapped[str] = mapped_column(Text)
    evidence_hash: Mapped[str] = mapped_column(Text, unique=True)
    operator: Mapped[str] = mapped_column(Text)
    confirmed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class LlmAttemptCheck(Base):
    __tablename__ = "llm_attempt_checks"
    __table_args__ = (
        CheckConstraint(
            "previous_usd >= 0 AND previous_usd < 'Infinity' AND "
            "amount_usd >= 0 AND amount_usd < 'Infinity'",
            name="attempt_check_amounts",
        ),
        CheckConstraint("review_no >= 0", name="attempt_check_review"),
    )

    attempt_id: Mapped[UUID] = mapped_column(
        ForeignKey("llm_reservations.attempt_id"), primary_key=True
    )
    review_no: Mapped[int] = mapped_column(Integer, primary_key=True)
    reconciliation_id: Mapped[UUID] = mapped_column(ForeignKey("llm_reconciliations.id"))
    previous_usd: Mapped[Decimal] = mapped_column(Numeric(20, 9))
    amount_usd: Mapped[Decimal] = mapped_column(Numeric(20, 9))


class LlmMonthCheck(Base):
    __tablename__ = "llm_month_checks"
    __table_args__ = (
        CheckConstraint(
            "known_usd >= 0 AND verified_usd >= known_usd AND verified_usd < 'Infinity'",
            name="month_check_amounts",
        ),
        Index("llm_month_check_month", "month"),
    )

    reconciliation_id: Mapped[UUID] = mapped_column(
        ForeignKey("llm_reconciliations.id"), primary_key=True
    )
    month: Mapped[date] = mapped_column(ForeignKey("llm_budget_months.month"), primary_key=True)
    known_usd: Mapped[Decimal] = mapped_column(Numeric(20, 9))
    verified_usd: Mapped[Decimal] = mapped_column(Numeric(20, 9))
