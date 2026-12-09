"""게시된 계산 값과 현재 출제 가능 범위를 구분하는 읽기 전용 현황입니다."""

from sqlalchemy import select

from personal_learning_app.knowledge_models import KnowledgeConcept, KnowledgeConceptVersion
from personal_learning_app.learning import LearningUnitKey
from personal_learning_app.learning_models import LearningControl, LearningUnit, LearningUnitState
from personal_learning_app.quiz_selection import load_learning_candidates

PREVIEW_LIMIT = 10


def learning_summary_view(session, now):
    control = session.get(LearningControl, 1)
    rows = session.execute(select(LearningUnit, LearningUnitState).join(LearningUnitState)).all()
    available = (not rows or control.published_source_version > 0) and all(
        state.source_version == control.published_source_version for _, state in rows
    )
    pending = (
        control.projection_rebuild_required
        or control.source_version != control.published_source_version
    )
    result = dict(
        as_of=now,
        source_version=str(control.source_version),
        published_source_version=str(control.published_source_version),
        pending=pending,
        recovery_required=control.recovery_required,
        projection_available=available,
        preview_limit=PREVIEW_LIMIT,
        counts=None,
        new_units=[],
        due_units=[],
        weakest_units=[],
        misconception_units=[],
    )
    if not available:
        return result
    candidates, _ = load_learning_candidates(session, now)
    catalog = {c.unit: c for c in candidates}
    titles = {
        (v.vault_id, v.concept_id): v.data["title"]
        for v in session.scalars(
            select(KnowledgeConceptVersion).join(
                KnowledgeConcept,
                (KnowledgeConcept.vault_id == KnowledgeConceptVersion.vault_id)
                & (KnowledgeConcept.concept_id == KnowledgeConceptVersion.concept_id)
                & (KnowledgeConcept.current_import_id == KnowledgeConceptVersion.import_id),
            )
        )
    }

    def payload(key, state=None):
        candidate = catalog.get(key)
        reasons = list(candidate.reasons) if candidate else ["OUTSIDE_CURRENT_SCOPE"]
        return dict(
            vault_id=key.vault_id,
            concept_id=key.concept_id,
            objective=key.objective,
            title=titles.get((key.vault_id, key.concept_id), key.concept_id),
            reasons=reasons,
            theta=state.theta if state else None,
            uncertainty=state.uncertainty if state else None,
            effective_answer_count=str(state.effective_answer_count) if state else "0",
            next_review_at=state.next_review_at if state else None,
            high_confidence_error_count=state.high_confidence_error_count if state else 0,
        )

    studied = {
        LearningUnitKey(vault_id=u.vault_id, concept_id=u.concept_id, objective=u.objective): state
        for u, state in rows
    }

    def stable(key):
        return key.vault_id, key.concept_id, key.objective

    new = sorted((c.unit for c in candidates if not c.reasons and c.bucket == "NEW"), key=stable)
    due = sorted(
        (c.unit for c in candidates if not c.reasons and c.bucket == "DUE"),
        key=lambda key: (studied[key].next_review_at, stable(key)),
    )
    weakest = sorted(studied, key=lambda key: (studied[key].theta, stable(key)))
    risks = sorted(
        (key for key, state in studied.items() if state.high_confidence_error_count),
        key=lambda key: (
            -studied[key].high_confidence_error_count,
            studied[key].theta,
            stable(key),
        ),
    )
    result.update(
        counts=dict(
            studied=len(studied),
            new=len(new),
            due=len(due),
            misconception=len(risks),
            blocked_studied=sum(
                key not in catalog or bool(catalog[key].reasons) for key in studied
            ),
        ),
        new_units=[payload(key) for key in new[:PREVIEW_LIMIT]],
        due_units=[payload(key, studied[key]) for key in due[:PREVIEW_LIMIT]],
        weakest_units=[payload(key, studied[key]) for key in weakest[:PREVIEW_LIMIT]],
        misconception_units=[payload(key, studied[key]) for key in risks[:PREVIEW_LIMIT]],
    )
    return result
