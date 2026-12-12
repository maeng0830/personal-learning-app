"""현재 지식과 게시된 학습 상태로 출제 입력을 고정합니다. 읽기 중에는 등록하지 않습니다."""

from datetime import UTC, datetime, timedelta
from itertools import product

from sqlalchemy import func, select

from personal_learning_app.knowledge import Claim, Concept
from personal_learning_app.knowledge_eligibility import claim_eligibility
from personal_learning_app.knowledge_models import (
    KnowledgeClaim,
    KnowledgeClaimVersion,
    KnowledgeConcept,
    KnowledgeConceptVersion,
    KnowledgeScope,
)
from personal_learning_app.learning import (
    V1_PARAMETERS,
    LearningUnitKey,
    RecipeKey,
    estimate_item_difficulty,
    target_item_difficulty,
)
from personal_learning_app.learning_llm import ClaimContext, GenerationSlot
from personal_learning_app.learning_models import (
    DailySession,
    GenerationRecipe,
    LearningControl,
    LearningUnit,
    LearningUnitState,
    QuizGenerationJob,
    QuizSlot,
    RecipeState,
)
from personal_learning_app.quiz import (
    GenerationPlan,
    SelectionAudit,
    SelectionCandidate,
    SelectionChoice,
    SelectionRecipeOffset,
)
from personal_learning_app.quiz_storage import QuizStorageError

ROLES = ("REVIEW", "STANDARD", "CHALLENGE", "SUBJECTIVE")


def load_learning_candidates(session, now: datetime):
    """선정과 현황이 공유하는 현재 지식/학습 입력입니다. 호출자는 읽기 snapshot을 보장합니다."""
    states = {
        LearningUnitKey(vault_id=u.vault_id, concept_id=u.concept_id, objective=u.objective): state
        for u, state in session.execute(
            select(LearningUnit, LearningUnitState).join(
                LearningUnitState, LearningUnitState.unit_id == LearningUnit.id
            )
        )
    }
    exposures = {
        LearningUnitKey(vault_id=vault, concept_id=concept, objective=objective): exposed
        for vault, concept, objective, exposed in session.execute(
            select(
                LearningUnit.vault_id,
                LearningUnit.concept_id,
                LearningUnit.objective,
                func.max(DailySession.published_at),
            )
            .join(QuizSlot, QuizSlot.unit_id == LearningUnit.id)
            .join(QuizGenerationJob, QuizGenerationJob.id == QuizSlot.generation_job_id)
            .join(DailySession, DailySession.id == QuizGenerationJob.session_id)
            .where(DailySession.published_at.is_not(None), QuizSlot.status == "VALIDATED")
            .group_by(LearningUnit.vault_id, LearningUnit.concept_id, LearningUnit.objective)
        )
    }
    rows = session.execute(
        select(KnowledgeScope, KnowledgeConceptVersion)
        .join(
            KnowledgeConcept,
            (KnowledgeConcept.owner_scope_key == KnowledgeScope.scope_key)
            & (KnowledgeConcept.vault_id == KnowledgeScope.vault_id),
        )
        .join(
            KnowledgeConceptVersion,
            (KnowledgeConceptVersion.import_id == KnowledgeConcept.current_import_id)
            & (KnowledgeConceptVersion.vault_id == KnowledgeConcept.vault_id)
            & (KnowledgeConceptVersion.concept_id == KnowledgeConcept.concept_id),
        )
        .where(
            KnowledgeConcept.active,
            KnowledgeConcept.current_import_id == KnowledgeScope.current_import_id,
        )
        .order_by(KnowledgeScope.vault_id, KnowledgeConcept.concept_id)
    ).all()
    candidates, contexts = [], {}
    for scope, version in rows:
        definition = Concept.model_validate(version.data)
        claims = [
            Claim.model_validate(c.data)
            for c in session.scalars(
                select(KnowledgeClaimVersion)
                .join(
                    KnowledgeClaim,
                    (KnowledgeClaim.vault_id == KnowledgeClaimVersion.vault_id)
                    & (KnowledgeClaim.claim_id == KnowledgeClaimVersion.claim_id)
                    & (KnowledgeClaim.current_import_id == KnowledgeClaimVersion.import_id),
                )
                .where(
                    KnowledgeClaim.owner_scope_key == scope.scope_key,
                    KnowledgeClaim.active,
                    KnowledgeClaimVersion.vault_id == scope.vault_id,
                    KnowledgeClaimVersion.import_id == scope.current_import_id,
                    KnowledgeClaimVersion.concept_id == definition.concept_id,
                )
                .order_by(KnowledgeClaimVersion.claim_id)
            )
        ]
        for objective in sorted(definition.learning_objectives):
            unit = LearningUnitKey(
                vault_id=scope.vault_id, concept_id=definition.concept_id, objective=objective
            )
            state = states.get(unit)
            reasons = []
            if not claims:
                reasons.append("NO_CORE_CLAIMS")
            if len(claims) > 8:
                reasons.append("TOO_MANY_CORE_CLAIMS")
            for core in claims:
                gate = claim_eligibility(
                    session, scope_key=scope.scope_key, claim_id=core.claim_id, objective=objective
                )
                reasons.extend(gate["reasons"])
            bucket = (
                "NEW" if state is None else ("DUE" if state.next_review_at <= now else "SUPPLEMENT")
            )
            exposed = exposures.get(unit)
            if bucket == "SUPPLEMENT" and exposed and exposed + timedelta(hours=24) > now:
                reasons.append("RECENT_UNIT_EXPOSURE")
            candidate = SelectionCandidate(
                unit=unit,
                scope_key=scope.scope_key,
                import_id=scope.current_import_id,
                domain=definition.domain,
                importance=definition.importance,
                theta=state.theta if state else 0.0,
                high_confidence_error_count=state.high_confidence_error_count if state else 0,
                effective_answer_count=state.effective_answer_count if state else 0,
                next_review_at=state.next_review_at if state else None,
                last_exposed_at=exposed,
                bucket=bucket,
                reasons=tuple(dict.fromkeys(reasons)),
            )
            candidates.append(candidate)
            contexts[unit] = tuple(
                ClaimContext(vault_id=scope.vault_id, import_id=scope.current_import_id, claim=core)
                for core in claims
            )
    return candidates, contexts


def select_generation_plan(session, now: datetime, *, execution=None) -> GenerationPlan | None:
    """호출자는 일관된 읽기 또는 지식→control 잠금과 최신 projection을 보장합니다."""
    control = session.get(LearningControl, 1, populate_existing=True)
    if control.recovery_required:
        raise QuizStorageError("RECOVERY_REQUIRED")
    if (
        control.projection_rebuild_required
        or control.source_version != control.published_source_version
    ):
        raise QuizStorageError("LEARNING_STATE_PENDING")
    candidates, contexts = load_learning_candidates(session, now)
    offsets = {
        RecipeKey(
            prior_version=r.prior_version,
            format=r.format,
            objective=r.objective,
            reasoning_depth=r.reasoning_depth,
            context_complexity=r.context_complexity,
        ): state.calibration_offset
        for r, state in session.execute(
            select(GenerationRecipe, RecipeState).join(
                RecipeState, RecipeState.recipe_id == GenerationRecipe.id
            )
        )
    }
    remaining = [candidate for candidate in candidates if not candidate.reasons]
    chosen, slots, choices = [], [], []
    for slot_no, role in enumerate(ROLES, 1):
        if not remaining:
            break

        def priority(candidate):
            stable = (candidate.unit.vault_id, candidate.unit.concept_id, candidate.unit.objective)
            diversity = (
                sum(
                    c.unit.concept_id == candidate.unit.concept_id
                    and c.unit.vault_id == candidate.unit.vault_id
                    for c in chosen
                ),
                sum(c.unit.objective == candidate.unit.objective for c in chosen),
                sum(c.domain == candidate.domain for c in chosen),
            )
            return (
                {"DUE": 0, "NEW": 1, "SUPPLEMENT": 2}[candidate.bucket],
                candidate.next_review_at
                if candidate.bucket == "DUE"
                else datetime.min.replace(tzinfo=UTC),
                -candidate.high_confidence_error_count,
                candidate.theta,
                -candidate.importance,
                candidate.last_exposed_at or datetime.min.replace(tzinfo=UTC),
                diversity,
                stable,
            )

        selected = min(remaining, key=priority)
        remaining.remove(selected)
        chosen.append(selected)
        format_ = "SUBJECTIVE" if role == "SUBJECTIVE" else "MCQ"
        target = target_item_difficulty(selected.theta, role, V1_PARAMETERS)
        recipes = [
            RecipeKey(
                prior_version="recipe-prior-v1",
                format=format_,
                objective=selected.unit.objective,
                reasoning_depth=depth,
                context_complexity=context,
            )
            for depth, context in product(range(1, 5), repeat=2)
        ]
        recipe = min(
            recipes,
            key=lambda r: (
                round(
                    abs(
                        estimate_item_difficulty(
                            r, V1_PARAMETERS, calibration_offset=offsets.get(r, 0.0)
                        )
                        - target
                    ),
                    V1_PARAMETERS.rounding_digits,
                ),
                r.reasoning_depth,
                r.context_complexity,
            ),
        )
        offset = offsets.get(recipe, 0.0)
        slots.append(
            GenerationSlot(
                slot_no=slot_no,
                unit=selected.unit,
                recipe=recipe,
                item_estimated_b=estimate_item_difficulty(
                    recipe, V1_PARAMETERS, calibration_offset=offset
                ),
                claims=contexts[selected.unit],
            )
        )
        choices.append(
            SelectionChoice(
                slot_no=slot_no,
                role=role,
                unit=selected.unit,
                recipe=recipe,
                target_b=target,
                calibration_offset=offset,
            )
        )
    if not slots:
        return None
    return GenerationPlan(
        schema_version=1,
        execution_backend="OPENAI" if execution else "SCRIPTED",
        execution=execution,
        selected_at=now,
        prompt_version="quiz-generation-v1",
        parameters=V1_PARAMETERS,
        slots=tuple(slots),
        selection=SelectionAudit(
            policy_version="daily-selection-v1",
            source_version=control.source_version,
            candidates=tuple(candidates),
            choices=tuple(choices),
            recipe_offsets=tuple(
                SelectionRecipeOffset(recipe=recipe, calibration_offset=offset)
                for recipe, offset in sorted(
                    offsets.items(),
                    key=lambda pair: (
                        pair[0].prior_version,
                        pair[0].format,
                        pair[0].objective,
                        pair[0].reasoning_depth,
                        pair[0].context_complexity,
                    ),
                )
            ),
        ),
    )
