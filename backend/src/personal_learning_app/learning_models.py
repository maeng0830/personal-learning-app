"""학습 identity를 지식·인증과 같은 ORM metadata에 등록합니다."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKeyConstraint,
    Integer,
    Text,
    UniqueConstraint,
    Uuid,
    func,
)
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
