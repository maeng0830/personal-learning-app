"""선정한 단위·Recipe만 등록합니다. 인증·출제 게이트·commit은 호출자 책임입니다."""

from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from personal_learning_app.db import require_transaction
from personal_learning_app.learning import LearningUnitKey, RecipeKey
from personal_learning_app.learning_models import GenerationRecipe, LearningUnit


def get_learning_unit(session: Session, key: LearningUnitKey) -> LearningUnit | None:
    with session.no_autoflush:
        return session.scalar(select(LearningUnit).filter_by(**key.model_dump()))


def get_generation_recipe(session: Session, key: RecipeKey) -> GenerationRecipe | None:
    with session.no_autoflush:
        return session.scalar(select(GenerationRecipe).filter_by(**key.model_dump()))


def ensure_learning_unit(session: Session, key: LearningUnitKey) -> LearningUnit:
    require_transaction(session)
    with session.no_autoflush:
        row = session.scalar(
            insert(LearningUnit)
            .values(id=uuid4(), **key.model_dump())
            .on_conflict_do_nothing(constraint="learning_units_identity")
            .returning(LearningUnit)
        )
        if row is None:
            row = get_learning_unit(session, key)
        if row is None:
            raise RuntimeError("Identity is not visible; retry the transaction")
        return row


def ensure_generation_recipe(session: Session, key: RecipeKey) -> GenerationRecipe:
    require_transaction(session)
    with session.no_autoflush:
        row = session.scalar(
            insert(GenerationRecipe)
            .values(id=uuid4(), **key.model_dump())
            .on_conflict_do_nothing(constraint="generation_recipes_identity")
            .returning(GenerationRecipe)
        )
        if row is None:
            row = get_generation_recipe(session, key)
        if row is None:
            raise RuntimeError("Identity is not visible; retry the transaction")
        return row
