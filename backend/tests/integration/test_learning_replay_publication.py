import json
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import replace
from datetime import timedelta
from hashlib import sha256
from threading import Event
from time import monotonic, sleep
from types import SimpleNamespace
from uuid import uuid4

import pytest
import test_knowledge_recovery
from quiz_helpers import generation_plan
from sqlalchemy import delete, event, select, text, update
from sqlalchemy.orm import Session
from test_knowledge_recovery import assert_prepared_preserves_data, database_state
from test_knowledge_storage import DEFAULT_SCOPE, apply, document_for, register
from test_learning_event_storage import wait_for_control
from test_learning_replay_execution import claim
from test_learning_replay_execution import ready as ready
from test_learning_replay_storage import exclude

from personal_learning_app import learning_replay_publication
from personal_learning_app.knowledge import Claim
from personal_learning_app.knowledge_models import KnowledgeScope
from personal_learning_app.learning import LearningProjection, replay_learning
from personal_learning_app.learning_models import (
    LearningControl,
    LearningReplayJob,
    QuizItem,
    QuizItemClaim,
)
from personal_learning_app.learning_projection_storage import replace_learning_projection
from personal_learning_app.learning_replay_publication import (
    calculate_learning_replay,
    publish_learning_replay,
)
from personal_learning_app.learning_replay_storage import release_learning_replay
from personal_learning_app.quiz_storage import QuizStorageError
from personal_learning_app.recovery import prepare_restore

pytestmark = pytest.mark.integration


def calculate(p):
    return calculate_learning_replay(p.engine, claim(p))


def publish(p, calculation):
    with Session(p.engine) as session, session.begin():
        publish_learning_replay(session, calculation)


def test_calculation_releases_connection_before_cpu_and_does_not_write(ready, monkeypatch):
    p = ready
    lease = claim(p)
    before = database_state(p.engine)
    called = []

    def compute(observations):
        assert p.engine.pool.checkedout() == 0
        called.append(observations)
        return replay_learning(observations)

    monkeypatch.setattr(learning_replay_publication, "replay_learning", compute)
    result = calculate_learning_replay(p.engine, lease)
    assert called == [result.source.observations]
    assert result.projection == replay_learning(result.source.observations)
    assert database_state(p.engine) == before and p.engine.pool.checkedout() == 0


def test_publication_atomically_finishes_job_and_preserves_history(ready):
    p = ready
    calculation = calculate(p)
    before = database_state(p.engine)
    publish(p, calculation)
    after = database_state(p.engine)
    assert after["learning_control"] == [
        before["learning_control"][0]
        | dict(published_source_version=1, projection_rebuild_required=False)
    ]
    assert after["learning_replay_jobs"] == [
        before["learning_replay_jobs"][0]
        | dict(status="SUCCEEDED", execution_token=None, lease_expires_at=None)
    ]
    unit, recipe = after["learning_unit_states"][0], after["recipe_states"][0]
    assert unit["source_version"] == recipe["source_version"] == 1
    assert unit["theta"] == calculation.projection.units[0].theta
    assert recipe["calibration_offset"] == calculation.projection.recipes[0].calibration_offset
    assert unit["effective_answer_count"] == recipe["effective_answer_count"] == 1
    changed = {"learning_control", "learning_replay_jobs", "learning_unit_states", "recipe_states"}
    assert {k: v for k, v in before.items() if k not in changed} == {
        k: v for k, v in after.items() if k not in changed
    }
    with pytest.raises(QuizStorageError, match="EXECUTION_REPLACED"):
        publish(p, calculation)
    assert database_state(p.engine) == after


def test_exclusion_after_calculation_rejects_stale_result_and_new_claim_removes_effect(ready):
    p = ready
    calculation = calculate(p)
    with Session(p.engine) as session, session.begin():
        replace_learning_projection(session, calculation.projection, source_version=1)
    exclude(p)
    before = database_state(p.engine)
    with pytest.raises(QuizStorageError, match="REPLAY_INPUT_CHANGED"):
        publish(p, calculation)
    assert database_state(p.engine) == before
    with Session(p.engine) as session, session.begin():
        release_learning_replay(session, calculation.source.claim)
    latest = calculate(p)
    assert latest.projection == LearningProjection((), ())
    publish(p, latest)
    after = database_state(p.engine)
    assert after["learning_unit_states"] == after["recipe_states"] == []
    assert after["learning_control"][0]["published_source_version"] == 2
    for name in ("responses", "grading_outcomes", "learning_events"):
        assert after[name] == before[name]


@pytest.mark.parametrize("refresh", [False, True])
def test_new_full_rejects_old_heads_but_allows_same_content_reverification(ready, refresh):
    p = ready
    old = calculate(p)
    document = document_for(revision=43)
    if refresh:
        document["claims"][0]["verification"].update(
            revision=2, record_id="verification:demo:ready-only:2"
        )
    apply(p.engine, document)
    before = database_state(p.engine)
    with pytest.raises(QuizStorageError, match="REPLAY_INPUT_CHANGED"):
        publish(p, old)
    assert database_state(p.engine) == before
    with Session(p.engine) as session, session.begin():
        release_learning_replay(session, old.source.claim)
    latest = calculate(p)
    publish(p, latest)
    after = database_state(p.engine)
    assert after["learning_unit_states"][0]["effective_answer_count"] == 1
    assert after["responses"] == before["responses"]
    assert after["learning_events"] == before["learning_events"]


@pytest.mark.parametrize("change", ["hash", "removed", "revoked", "block", "study"])
def test_current_knowledge_change_excludes_permanent_facts_and_holds_uncertain_context(
    ready, change
):
    p = ready
    document = document_for(revision=43, empty=change == "removed")
    if change != "removed":
        core = document["claims"][0]
        if change == "hash":
            core["statement"] += " 변경된 내용입니다."
            digest = sha256(
                json.dumps(
                    {k: core[k] for k in ("concept_id", "statement", "qualifiers")},
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode()
            ).hexdigest()
            core["claim_content_hash"] = core["study"]["claim_content_hash"] = digest
            core["verification"]["claim_content_hash"] = digest
        if change in {"hash", "revoked"}:
            core["verification"].update(revision=2, record_id="verification:demo:ready-only:2")
        if change == "revoked":
            core["verification"]["status"] = "CONTRADICTED"
        if change == "block":
            core["blocking_issue_refs"] = ["issue:demo:blocked"]
        if change == "study":
            core["study"]["quiz_eligible"] = False
    original = database_state(p.engine)
    apply(p.engine, document)
    calculation = calculate(p)
    before = database_state(p.engine)
    assert before["responses"] == original["responses"]
    assert all(row in before["grading_outcomes"] for row in original["grading_outcomes"])
    if change == "study":
        with pytest.raises(QuizStorageError, match="REPLAY_KNOWLEDGE_PENDING"):
            publish(p, calculation)
        assert database_state(p.engine) == before
    else:
        assert calculation.projection == LearningProjection((), ())
        publish(p, calculation)
        with Session(p.engine) as session:
            # fixture에는 채점 응답과 미채점 응답이 하나씩 있어 두 제외 이벤트가 생깁니다.
            assert session.get(LearningControl, 1).published_source_version == 3


def test_disabled_blocked_scope_and_simple_evidence_expiry_preserve_past_effect(ready):
    p = ready
    document = document_for(revision=43)
    document["claims"][0]["verification"].update(
        revision=2,
        record_id="verification:demo:ready-only:2",
        valid_until=(p.now - timedelta(seconds=1)).isoformat(),
    )
    apply(p.engine, document)
    calculation = calculate(p)
    with p.engine.begin() as connection:
        connection.execute(
            update(KnowledgeScope)
            .where(KnowledgeScope.scope_key == "knowledge")
            .values(enabled=False, sync_state="BLOCKED", requires_new_revision=True)
        )
    publish(p, calculation)
    after = database_state(p.engine)
    assert after["learning_control"][0]["published_source_version"] == 1
    assert after["learning_unit_states"][0]["effective_answer_count"] == 1
    assert not next(s for s in after["knowledge_scopes"] if s["scope_key"] == "knowledge")[
        "enabled"
    ]


@pytest.mark.parametrize("change", ["missing", "hash", "snapshot", "invalidated"])
def test_missing_or_changed_fixed_core_proof_is_not_silently_used(ready, change):
    p = ready
    calculation = calculate(p)
    with Session(p.engine) as session, session.begin():
        if change == "missing":
            session.execute(delete(QuizItemClaim).where(QuizItemClaim.item_id == p.item_id))
        elif change == "invalidated":
            session.execute(
                update(QuizItem)
                .where(QuizItem.id == p.item_id)
                .values(invalidated_at=p.now, invalidation_reason="WITHDRAWN")
            )
        else:
            core = session.scalar(select(QuizItemClaim).where(QuizItemClaim.item_id == p.item_id))
            if change == "hash":
                core.content_hash = "0" * 64
            else:
                core.claim_snapshot = dict(core.claim_snapshot, statement="손상된 근거입니다.")
    before = database_state(p.engine)
    with pytest.raises(QuizStorageError, match="REPLAY_KNOWLEDGE_PENDING"):
        publish(p, calculation)
    assert database_state(p.engine) == before


@pytest.mark.parametrize("change", ["expired", "token", "target", "epoch", "restore", "final"])
def test_publication_refuses_expired_replaced_or_recovery_execution(ready, change):
    p = ready
    calculation = calculate(p)
    if change == "restore":
        prepare_restore(p.engine)
    else:
        values = {
            "expired": dict(lease_expires_at=p.now - timedelta(seconds=1)),
            "token": dict(execution_token=uuid4()),
            "target": dict(target_source_version=2),
            "epoch": dict(recovery_epoch=uuid4()),
            "final": dict(status="FAILED", execution_token=None, lease_expires_at=None),
        }[change]
        with p.engine.begin() as connection:
            connection.execute(update(LearningReplayJob).values(**values))
    before = database_state(p.engine)
    with pytest.raises(
        QuizStorageError, match="EXECUTION_REPLACED|REPLAY_STATE_CONFLICT|RECOVERY_REQUIRED"
    ):
        publish(p, calculation)
    assert database_state(p.engine) == before


@pytest.mark.parametrize(
    "phase",
    [
        "delete_unit",
        "delete_recipe",
        "insert_unit",
        "insert_recipe",
        "control",
        "job",
        "commit",
        "lease",
    ],
)
def test_write_commit_and_late_lease_failure_roll_back_entire_publication(
    ready, monkeypatch, phase
):
    p = ready
    calculation = calculate(p)
    with Session(p.engine) as session, session.begin():
        replace_learning_projection(session, calculation.projection, source_version=1)
    before = database_state(p.engine)
    statements = {
        "delete_unit": "DELETE FROM learning_unit_states",
        "delete_recipe": "DELETE FROM recipe_states",
        "insert_unit": "INSERT INTO learning_unit_states",
        "insert_recipe": "INSERT INTO recipe_states",
        "control": "UPDATE learning_control",
        "job": "UPDATE learning_replay_jobs",
    }

    def fail(connection, cursor, statement, parameters, context, executemany):
        if statement.startswith(statements.get(phase, "never")):
            raise RuntimeError("injected publication failure")

    def fail_commit(connection):
        raise RuntimeError("injected publication failure")

    if phase == "lease":
        monkeypatch.setattr(
            learning_replay_publication, "_now", lambda _: p.now + timedelta(minutes=3)
        )
    event.listen(p.engine, "before_cursor_execute", fail)
    if phase == "commit":
        event.listen(p.engine, "commit", fail_commit)
    try:
        with pytest.raises((RuntimeError, QuizStorageError)):
            publish(p, calculation)
    finally:
        event.remove(p.engine, "before_cursor_execute", fail)
        if phase == "commit":
            event.remove(p.engine, "commit", fail_commit)
    assert database_state(p.engine) == before


def test_projection_must_match_full_calculation_and_caller_changes_are_not_flushed(ready):
    p = ready
    calculation = calculate(p)
    before = database_state(p.engine)
    with pytest.raises(QuizStorageError, match="LEARNING_PROJECTION_INVALID"):
        publish(p, replace(calculation, projection=LearningProjection((), ())))
    with Session(p.engine) as session, session.begin():
        session.get(LearningControl, 1).next_receipt_seq = 999
        with pytest.raises(QuizStorageError, match="PENDING_QUIZ_CHANGES"):
            publish_learning_replay(session, calculation)
        session.rollback()
    assert database_state(p.engine) == before


def test_source_commit_while_publication_waits_prevents_stale_effect(ready):
    p = ready
    calculation = calculate(p)
    with ThreadPoolExecutor(1) as pool:
        with Session(p.engine) as session, session.begin():
            session.execute(select(LearningControl).with_for_update()).all()
            future = pool.submit(publish, p, calculation)
            wait_for_control(p.engine, future)
            # 같은 연결의 원본 쓰기가 게시보다 먼저 commit되도록 합니다.
            from personal_learning_app.quiz_outcome_storage import record_invalidated_outcome

            session.execute(
                update(QuizItem)
                .where(QuizItem.id == p.item_id)
                .values(invalidated_at=p.now, invalidation_reason="WITHDRAWN")
            )
            record_invalidated_outcome(session, p.response_id)
        with pytest.raises(QuizStorageError, match="REPLAY_INPUT_CHANGED"):
            future.result(timeout=10)
    after = database_state(p.engine)
    assert after["learning_unit_states"] == after["recipe_states"] == []
    assert after["learning_control"][0]["source_version"] == 2
    assert after["learning_control"][0]["published_source_version"] == 0


@pytest.mark.parametrize("competitor", ["import", "registration", "publication"])
def test_publication_serializes_with_import_registration_or_another_publisher(ready, competitor):
    p = ready
    calculation = calculate(p)
    paused, resume = Event(), Event()

    def pause(connection, cursor, statement, parameters, context, executemany):
        if statement.startswith("UPDATE learning_control SET published_source_version"):
            paused.set()
            assert resume.wait(10)

    event.listen(p.engine, "before_cursor_execute", pause)
    try:
        with ThreadPoolExecutor(2) as pool:
            first = pool.submit(publish, p, calculation)
            try:
                assert paused.wait(10)
                if competitor == "registration":
                    mapping = DEFAULT_SCOPE.model_copy(
                        update=dict(scope_key="new", vault_id="vault:new", scope_id="scope:new")
                    )
                    future = pool.submit(register, p.engine, mapping)
                elif competitor == "import":
                    future = pool.submit(apply, p.engine, document_for(revision=43))
                else:
                    future = pool.submit(publish, p, calculation)
                deadline = monotonic() + 5
                while monotonic() < deadline:
                    with p.engine.connect() as connection:
                        waiting = connection.scalar(
                            text(
                                "SELECT count(*) FROM pg_stat_activity "
                                "WHERE datname=current_database() "
                                "AND wait_event_type='Lock' AND pid <> pg_backend_pid()"
                            )
                        )
                    if waiting:
                        break
                    assert not future.done()
                    sleep(0.01)
                assert waiting and not future.done()
            finally:
                resume.set()
            first.result(timeout=10)
            if competitor == "publication":
                with pytest.raises(QuizStorageError, match="EXECUTION_REPLACED"):
                    future.result(timeout=10)
            else:
                future.result(timeout=10)
    finally:
        resume.set()
        event.remove(p.engine, "before_cursor_execute", pause)
    after = database_state(p.engine)
    assert after["learning_control"][0]["published_source_version"] == 1
    assert after["learning_replay_jobs"][0]["status"] == "SUCCEEDED"


def test_every_fixed_core_claim_is_checked_even_when_first_claim_is_still_valid(
    migrated_engine, monkeypatch
):
    original_document = test_knowledge_recovery.document

    def document(*args, **kwargs):
        value = original_document(*args, **kwargs)
        if value["claims"]:
            second = deepcopy(value["claims"][0])
            second["claim_id"] = "claim:demo:second"
            second["verification"]["record_id"] = "verification:demo:second:1"
            for index, evidence in enumerate(second["verification"]["evidence"]):
                evidence["evidence_id"] = f"evidence:demo:second:{index}"
            value["claims"].append(second)
        return value

    claims = tuple(Claim.model_validate(c) for c in document()["claims"])
    monkeypatch.setattr(test_knowledge_recovery, "document", document)
    monkeypatch.setattr(
        test_knowledge_recovery,
        "generation_plan",
        lambda *args, **kwargs: generation_plan(*args, claims=claims, **kwargs),
    )
    test_knowledge_recovery.seed_restore_data(
        migrated_engine, include_outcomes=True, include_events=True
    )
    with migrated_engine.begin() as connection:
        job_id = connection.scalar(select(LearningReplayJob.id))
        connection.execute(
            update(LearningReplayJob).values(
                lease_expires_at=text("clock_timestamp()-interval '1 second'"),
                next_run_at=text("clock_timestamp()"),
            )
        )
    p = SimpleNamespace(engine=migrated_engine, replay_id=job_id)
    good = calculate(p)
    # 두 근거가 정상인 경우부터 확인해 잘못된 fixture로 인한 보류와 구분합니다.
    with Session(p.engine) as session, session.begin():
        publish_learning_replay(session, good)
        session.rollback()
    changed = document(43)
    changed["claims"][1]["verification"].update(
        revision=2, record_id="verification:demo:second:2", status="CONTRADICTED"
    )
    apply(p.engine, changed)
    with Session(p.engine) as session, session.begin():
        release_learning_replay(session, good.source.claim)
    calculation = calculate(p)
    before = database_state(p.engine)
    assert calculation.projection == LearningProjection((), ())
    publish(p, calculation)
    after = database_state(p.engine)
    assert after["responses"] == before["responses"]
    assert after["grading_outcomes"] == before["grading_outcomes"]
    assert after["learning_control"][0]["published_source_version"] == 3


def test_restore_preserves_published_values_and_final_job_but_requires_rebuild(ready):
    p = ready
    publish(p, calculate(p))
    before = database_state(p.engine)
    prepare_restore(p.engine)
    after = database_state(p.engine)
    assert_prepared_preserves_data(before, after)
    assert after["learning_control"][0]["published_source_version"] == 1
    assert after["learning_control"][0]["projection_rebuild_required"]
    assert after["learning_replay_jobs"] == before["learning_replay_jobs"]
