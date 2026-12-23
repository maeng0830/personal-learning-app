import copy
import json
from datetime import timedelta
from uuid import UUID

import pytest
from learning_llm_helpers import generated_item
from sqlalchemy import func, insert, select, update
from sqlalchemy.orm import Session
from test_knowledge_recovery import database_state
from test_knowledge_storage import apply, document_for
from test_quiz_today_api import GENERATE
from test_quiz_today_api import available as available

from personal_learning_app.learning import LearningUnitKey, RecipeKey
from personal_learning_app.learning_models import (
    DailySession,
    LearningUnitState,
    QuizGenerationJob,
    RecipeState,
)
from personal_learning_app.learning_storage import ensure_generation_recipe, ensure_learning_unit
from personal_learning_app.quiz import GenerationPlan
from personal_learning_app.quiz_generation_execution import claim_generation
from personal_learning_app.quiz_item_storage import ensure_generation_slots, store_generated_item
from personal_learning_app.quiz_selection import select_generation_plan

pytestmark = pytest.mark.integration


def select_plan(engine, now=None):
    with Session(engine.execution_options(isolation_level="REPEATABLE READ")) as session:
        return select_generation_plan(
            session, now or session.scalar(select(func.clock_timestamp()))
        )


def state(engine, objective, now, *, theta=0.0, due=False, risk=0):
    with Session(engine) as session, session.begin():
        unit = ensure_learning_unit(
            session,
            LearningUnitKey(
                vault_id="vault:demo", concept_id="concept:demo:ready", objective=objective
            ),
        )
        last = now - timedelta(days=2) if due else now
        session.execute(
            insert(LearningUnitState).values(
                unit_id=unit.id,
                source_version=0,
                algorithm_version="simple-learning-v1",
                theta=theta,
                uncertainty=0.5,
                effective_answer_count=1,
                correct_count=0 if risk else 1,
                incorrect_count=1 if risk else 0,
                partial_count=0,
                interval_days=1,
                last_answer_at=last,
                next_review_at=last + timedelta(days=1),
                high_confidence_error_count=risk,
            )
        )


def publish_selected(engine, data):
    with Session(engine) as session, session.begin():
        job_id = UUID(data["job"]["id"])
        job = session.get(QuizGenerationJob, job_id)
        plan = GenerationPlan.model_validate_json(json.dumps(job.input_snapshot))
        ensure_generation_slots(session, job_id)
        claim = claim_generation(session, job_id)
        for slot in plan.slots:
            output = generated_item(slot.slot_no, subjective=slot.recipe.format == "SUBJECTIVE")
            store_generated_item(
                session,
                job_id,
                slot.slot_no,
                output,
                execution_token=claim.execution_token,
                recovery_epoch=claim.recovery_epoch,
            )
        now = session.scalar(select(func.clock_timestamp()))
        session.execute(
            update(DailySession).values(status="READY", generation_status="READY", published_at=now)
        )
        session.execute(
            update(QuizGenerationJob).values(
                status="SUCCEEDED", execution_token=None, lease_expires_at=None
            )
        )
        return now


def test_selection_is_deterministic_read_only_and_prior_uses_role(available, migrated_engine):
    with Session(migrated_engine) as session:
        now = session.scalar(select(func.clock_timestamp()))
    before = database_state(migrated_engine)
    plan = select_plan(migrated_engine, now)
    assert plan == select_plan(migrated_engine, now)
    assert plan.prompt_version == "quiz-generation-v2"
    assert database_state(migrated_engine) == before
    assert [s.unit.objective for s in plan.slots] == ["ANALYZE", "APPLY", "COMPARE", "RECALL"]
    assert [c.target_b for c in plan.selection.choices] == [-0.4, 0.0, 0.3, 0.0]
    # ANALYZE의 최소 prior는 0.8이라 목표 -0.4에 가장 가까운 깊이/맥락 1을 씁니다.
    assert plan.slots[0].item_estimated_b == 0.8
    assert plan.slots[0].recipe.reasoning_depth == plan.slots[0].recipe.context_complexity == 1


def test_due_precedes_new_and_supplement_and_risk_breaks_due_tie(available, migrated_engine):
    with Session(migrated_engine) as session:
        now = session.scalar(select(func.clock_timestamp()))
    state(migrated_engine, "RECALL", now, due=True, theta=1.0, risk=1)
    state(migrated_engine, "UNDERSTAND", now, due=True, theta=-1.0)
    state(migrated_engine, "ANALYZE", now, theta=-3.0)
    plan = select_plan(migrated_engine, now)
    assert [s.unit.objective for s in plan.slots] == ["RECALL", "UNDERSTAND", "APPLY", "COMPARE"]
    assert {c.unit.objective: c.bucket for c in plan.selection.candidates}[
        "ANALYZE"
    ] == "SUPPLEMENT"


def test_supplement_requires_24_hours_since_publication_and_exact_boundary_is_allowed(
    available, migrated_engine
):
    data = available.post(GENERATE, json={}).json()
    now = publish_selected(migrated_engine, data)
    state(migrated_engine, "RECALL", now + timedelta(days=5))
    before = database_state(migrated_engine)
    early = select_plan(migrated_engine, now + timedelta(hours=24) - timedelta(microseconds=1))
    at = select_plan(migrated_engine, now + timedelta(hours=24))

    def candidate(plan):
        return next(c for c in plan.selection.candidates if c.unit.objective == "RECALL")

    assert candidate(early).reasons == ("RECENT_UNIT_EXPOSURE",)
    assert candidate(at).reasons == () and candidate(at).bucket == "SUPPLEMENT"
    assert database_state(migrated_engine) == before


@pytest.mark.parametrize("kind", ["unverified", "too_many", "none"])
def test_all_core_claims_are_required_and_never_truncated(available, migrated_engine, kind):
    value = document_for(revision=43)
    value["concepts"][0]["learning_objectives"] = [
        "RECALL",
        "UNDERSTAND",
        "COMPARE",
        "APPLY",
        "ANALYZE",
    ]
    if kind == "none":
        value["claims"] = []
    else:
        for number in range(1, 9 if kind == "too_many" else 2):
            extra = copy.deepcopy(value["claims"][0])
            extra["claim_id"] = f"claim:demo:extra:{number}"
            extra["verification"]["record_id"] = f"verification:demo:extra:{number}"
            extra["verification"]["evidence"][0]["evidence_id"] = f"evidence:demo:extra:{number}"
            if kind == "unverified":
                extra["verification"]["status"] = "UNVERIFIED"
            value["claims"].append(extra)
    apply(migrated_engine, value)
    before = database_state(migrated_engine)
    assert select_plan(migrated_engine) is None
    assert database_state(migrated_engine) == before


def test_due_and_new_are_exempt_from_24_hour_supplement_limit(available, migrated_engine):
    data = available.post(GENERATE, json={}).json()
    now = publish_selected(migrated_engine, data)
    state(migrated_engine, "RECALL", now, due=True)
    plan = select_plan(migrated_engine, now + timedelta(seconds=1))
    assert plan.slots[0].unit.objective == "RECALL"
    assert all(c.reasons == () for c in plan.selection.candidates)


def test_recipe_selection_uses_and_preserves_calibration_input(available, migrated_engine):
    key = RecipeKey(
        prior_version="recipe-prior-v1",
        format="MCQ",
        objective="ANALYZE",
        reasoning_depth=2,
        context_complexity=1,
    )
    with Session(migrated_engine) as session, session.begin():
        recipe = ensure_generation_recipe(session, key)
        session.execute(
            insert(RecipeState).values(
                recipe_id=recipe.id,
                source_version=0,
                algorithm_version="simple-learning-v1",
                calibration_offset=-1.0,
                effective_answer_count=1,
            )
        )
    plan = select_plan(migrated_engine)
    assert plan.slots[0].recipe == key and plan.slots[0].item_estimated_b == 0.0
    assert plan.selection.choices[0].calibration_offset == -1.0
    assert [(s.recipe, s.calibration_offset) for s in plan.selection.recipe_offsets] == [
        (key, -1.0)
    ]
