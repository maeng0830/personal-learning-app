from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from sqlalchemy import event, insert, select, text, update
from sqlalchemy.orm import Session
from test_knowledge_recovery import database_state, seed_restore_data
from test_knowledge_storage import apply, document_for
from test_learning_event_storage import wait_for_control

from personal_learning_app import (
    quiz_generation_finalization,
    quiz_generation_requests,
    quiz_item_storage,
    quiz_today,
    recovery_jobs,
)
from personal_learning_app.knowledge_models import KnowledgeScope
from personal_learning_app.learning_llm import LearningLlmError
from personal_learning_app.learning_llm_testing import ScriptedLearningLlmClient
from personal_learning_app.learning_models import (
    DailySession,
    GradingAttempt,
    LearningControl,
    LearningReplayJob,
    QuizGenerationJob,
    QuizResponse,
)
from personal_learning_app.learning_replay_publication import (
    calculate_learning_replay,
    publish_learning_replay,
)
from personal_learning_app.learning_replay_storage import (
    _request_learning_replay,
    claim_learning_replay,
)
from personal_learning_app.quiz import session_window
from personal_learning_app.quiz_grading_execution import GradingExecutionClaim, _finish
from personal_learning_app.quiz_storage import QuizStorageError
from personal_learning_app.quiz_today import generate_today, today_view
from personal_learning_app.recovery import prepare_restore
from personal_learning_app.recovery_jobs import plan_recovery, resume_recovery

pytestmark = pytest.mark.integration


@pytest.fixture
def restored(migrated_engine, settings, monkeypatch):
    # 10분 뒤 재시도와 호출 시간이 당일 안에 들어오도록 서울 정오에 복구합니다.
    with migrated_engine.connect() as connection:
        _, deadline = session_window(connection.scalar(select(text("clock_timestamp()"))))
    noon = deadline - timedelta(hours=12)
    for module in (
        quiz_generation_finalization,
        quiz_generation_requests,
        quiz_item_storage,
        quiz_today,
        recovery_jobs,
    ):
        monkeypatch.setattr(module, "_now", lambda _: noon)
    seed_restore_data(
        migrated_engine,
        now=noon,
        include_outcomes=True,
        include_events=True,
        include_generation_requests=True,
        include_grading_attempts=True,
    )
    prepare_restore(migrated_engine)
    value = document_for(revision=43)
    value["concepts"][0]["learning_objectives"].append("UNDERSTAND")
    apply(migrated_engine, value)
    return SimpleNamespace(
        engine=migrated_engine,
        settings=settings,
        client=ScriptedLearningLlmClient(()),
        allowed=True,
    )


def plan(p):
    return plan_recovery(p.engine, p.settings, p.client, p.allowed)


def resume(p, value=None):
    resume_recovery(p.engine, value or plan(p), p.settings, p.client, p.allowed)


def decision(p, kind):
    return next(d for d in plan(p).decisions if d.kind == kind)


def publish_replay(p):
    with Session(p.engine) as session, session.begin():
        job = session.scalar(select(LearningReplayJob).where(LearningReplayJob.status == "QUEUED"))
        # 원래 backoff의 보존은 별도 검사합니다. 게시 검증에서는 예약 이후의 시각을 사용합니다.
        session.execute(
            update(LearningReplayJob)
            .where(LearningReplayJob.id == job.id)
            .values(next_run_at=text("clock_timestamp()"))
        )
        claim = claim_learning_replay(session, job.id)
    calculation = calculate_learning_replay(p.engine, claim)
    with Session(p.engine) as session, session.begin():
        publish_learning_replay(session, calculation)


def test_plan_is_read_only_and_resume_preserves_inputs_attempts_and_backoff(restored):
    p = restored
    before = database_state(p.engine)
    value = plan(p)
    assert database_state(p.engine) == before
    assert decision(p, "GENERATION").action == "APPROVE"
    assert decision(p, "GRADING").action == "RESUME"
    resume(p, value)
    after = database_state(p.engine)
    assert not after["learning_control"][0]["recovery_required"]
    assert after["learning_control"][0]["projection_rebuild_required"]
    for table in (
        "responses",
        "grading_attempts",
        "generation_attempts",
        "generation_requests",
        "generation_request_slots",
        "quiz_slots",
        "quiz_items",
        "learning_events",
    ):
        assert after[table] == before[table]
    generation = next(r for r in after["quiz_generation_jobs"] if r["id"] == UUID(int=5002))
    assert generation["status"] == "BLOCKED_BY_RECOVERY" and generation["recovery_approved_at"]
    assert after["grading_jobs"][0]["status"] == "RETRY_WAIT"
    assert after["grading_jobs"][0]["next_run_at"] == before["grading_jobs"][0]["next_run_at"]
    assert (
        generation["next_run_at"]
        == next(r for r in before["quiz_generation_jobs"] if r["id"] == generation["id"])[
            "next_run_at"
        ]
    )
    cancelled = next(r for r in after["learning_replay_jobs"] if r["status"] == "CANCELLED")
    replay = next(r for r in after["learning_replay_jobs"] if r["status"] == "QUEUED")
    assert cancelled["closed_reason"] == "RECOVERY_SUPERSEDED"
    assert replay["recovery_heads"] and replay["target_source_version"] == 1
    assert replay["next_run_at"] == before["learning_replay_jobs"][0]["next_run_at"]
    resume(p)
    assert database_state(p.engine) == after
    assert p.client.calls == ()


def test_generation_retry_crossing_seoul_midnight_is_held(restored):
    with restored.engine.begin() as connection:
        deadline = connection.scalar(
            select(DailySession.deadline_at).where(DailySession.id == UUID(int=5001))
        )
        connection.execute(
            update(QuizGenerationJob)
            .where(QuizGenerationJob.id == UUID(int=5002))
            .values(next_run_at=deadline - timedelta(seconds=1))
        )
    generation = decision(restored, "GENERATION")
    assert generation.action == "WAIT" and generation.reason == "GENERATION_DEADLINE"
    assert decision(restored, "GRADING").action == "RESUME"


def test_today_requires_projection_then_explicit_post_after_approval(restored):
    p = restored
    resume(p)
    with Session(p.engine) as session:
        assert today_view(session, p.settings, p.client, True)["reason"] == "LEARNING_STATE_PENDING"
    publish_replay(p)
    before = database_state(p.engine)
    with Session(p.engine) as session:
        assert today_view(session, p.settings, p.client, True)["generation_action"] == "RESUME"
    assert database_state(p.engine) == before
    with Session(p.engine) as session, session.begin():
        generate_today(session, p.settings, p.client, True)
    after = database_state(p.engine)
    generation = next(r for r in after["quiz_generation_jobs"] if r["id"] == UUID(int=5002))
    assert generation["status"] == "QUEUED"
    assert after["generation_attempts"] == before["generation_attempts"]
    assert p.client.calls == ()


@pytest.mark.parametrize(
    "change", ["epoch", "head", "configuration", "attempt", "source", "outcome", "day"]
)
def test_changed_plan_is_rejected_atomically(restored, monkeypatch, change):
    p = restored
    value = plan(p)
    with p.engine.begin() as connection:
        if change == "epoch":
            connection.execute(update(LearningControl).values(recovery_epoch=uuid4()))
        elif change == "head":
            connection.execute(
                update(KnowledgeScope)
                .where(KnowledgeScope.scope_key == "knowledge")
                .values(requires_new_revision=True)
            )
        elif change == "configuration":
            connection.execute(
                update(KnowledgeScope)
                .where(KnowledgeScope.scope_key == "knowledge")
                .values(configuration_version=2)
            )
        elif change == "attempt":
            started = connection.scalar(select(GradingAttempt.started_at))
            connection.execute(
                update(GradingAttempt).values(
                    status="FAILED",
                    finished_at=started,
                    error_code="TIMEOUT",
                    retry_not_before=started + timedelta(seconds=2),
                )
            )
        elif change == "source":
            connection.execute(update(LearningControl).values(source_version=2))
        elif change == "outcome":
            connection.execute(
                update(QuizResponse).where(QuizResponse.id == UUID(int=6005)).values(confidence=3)
            )
        else:
            now = connection.scalar(select(text("clock_timestamp()")))
            monkeypatch.setattr(recovery_jobs, "_now", lambda _: now + timedelta(days=1))
    before = database_state(p.engine)
    with pytest.raises(QuizStorageError, match="RECOVERY_PLAN_CHANGED"):
        resume(p, value)
    assert database_state(p.engine) == before


@pytest.mark.parametrize("phase", ["grading", "replay", "commit"])
def test_partial_failure_rolls_back_all_changes(restored, phase):
    p = restored
    before = database_state(p.engine)

    def fail(connection, cursor, statement, parameters, context, executemany):
        if (phase == "grading" and statement.startswith("UPDATE grading_jobs")) or (
            phase == "replay" and statement.startswith("INSERT INTO learning_replay_jobs")
        ):
            raise RuntimeError("injected")

    def fail_commit(connection):
        raise RuntimeError("injected")

    event.listen(p.engine, "before_cursor_execute", fail)
    if phase == "commit":
        event.listen(p.engine, "commit", fail_commit)
    try:
        with pytest.raises(RuntimeError, match="injected"):
            resume(p)
    finally:
        event.remove(p.engine, "before_cursor_execute", fail)
        if phase == "commit":
            event.remove(p.engine, "commit", fail_commit)
    assert database_state(p.engine) == before


def test_missing_full_keeps_jobs_but_allows_global_release(restored):
    p = restored
    prepare_restore(p.engine)
    assert decision(p, "GENERATION").reason == "LATEST_FULL_REQUIRED"
    assert decision(p, "GRADING").reason == "LATEST_FULL_REQUIRED"
    assert decision(p, "REPLAY").reason == "LATEST_FULL_REQUIRED"
    resume(p)
    after = database_state(p.engine)
    assert not after["learning_control"][0]["recovery_required"]
    assert all(r["status"] == "BLOCKED_BY_RECOVERY" for r in after["grading_jobs"])
    # 이후 이벤트 등록도 기존 개별 보류를 자동 해제하지 않습니다.
    with Session(p.engine) as session, session.begin():
        assert _request_learning_replay(session).status == "BLOCKED_BY_RECOVERY"
    resume(p)
    assert database_state(p.engine) == after


def test_past_generation_expires_without_full_or_configuration(restored):
    p = restored
    with p.engine.begin() as connection:
        daily = (
            connection.execute(select(DailySession).where(DailySession.id == UUID(int=5001)))
            .mappings()
            .one()
        )
        # 기존 전날 세션과 겹치지 않도록 더 오래된 날짜로 이동합니다.
        connection.execute(
            update(DailySession)
            .where(DailySession.id == daily["id"])
            .values(
                session_date=daily["session_date"] - timedelta(days=5),
                deadline_at=daily["deadline_at"] - timedelta(days=5),
            )
        )
    p.client = None
    resume(p)
    after = database_state(p.engine)
    assert (
        next(r for r in after["quiz_generation_jobs"] if r["id"] == UUID(int=5002))["status"]
        == "EXPIRED"
    )
    assert (
        next(r for r in after["daily_sessions"] if r["id"] == UUID(int=5001))["closed_reason"]
        == "GENERATION_EXPIRED"
    )


@pytest.mark.parametrize(
    "allowed,reason", [(False, "BUDGET_UNAVAILABLE"), (True, "NOT_CONFIGURED")]
)
def test_call_permission_failure_is_held_not_final_graded(restored, allowed, reason):
    p = restored
    p.allowed = allowed
    if allowed:
        p.client = None
    assert decision(p, "GRADING").reason == reason
    assert decision(p, "GENERATION").reason == reason
    resume(p)
    after = database_state(p.engine)
    assert after["grading_jobs"][0]["status"] == "BLOCKED_BY_RECOVERY"
    assert len(after["grading_outcomes"]) == 1


def test_exhausted_grading_is_final_null_without_fourth_call(restored):
    p = restored
    with p.engine.begin() as connection:
        first = dict(connection.execute(select(GradingAttempt)).mappings().one())
        connection.execute(
            update(GradingAttempt).values(
                status="FAILED",
                finished_at=first["started_at"],
                error_code="TIMEOUT",
                retry_not_before=first["started_at"] + timedelta(seconds=2),
            )
        )
        for number in (2, 3):
            attempt = first | dict(id=uuid4(), attempt_no=number)
            if number == 2:
                attempt.update(
                    status="FAILED",
                    finished_at=first["started_at"],
                    error_code="TIMEOUT",
                    retry_not_before=first["started_at"] + timedelta(seconds=4),
                )
            connection.execute(insert(GradingAttempt).values(**attempt))
    p.client = None
    assert decision(p, "GRADING").action == "FAIL"
    resume(p)
    after = database_state(p.engine)
    outcome = next(r for r in after["grading_outcomes"] if r["response_id"] == UUID(int=6005))
    assert outcome["status"] == "FAILED" and outcome["score"] is None
    assert outcome["reason"] == "ATTEMPTS_EXHAUSTED"
    assert len(after["grading_attempts"]) == 3
    assert max(row["attempt_no"] for row in after["grading_attempts"]) == 3
    assert len(after["learning_events"]) == 1


def test_new_full_after_published_replay_registers_one_new_target(restored):
    p = restored
    resume(p)
    publish_replay(p)
    before = database_state(p.engine)
    resume(p)
    assert database_state(p.engine) == before
    value = document_for(revision=44)
    value["concepts"][0]["learning_objectives"].append("UNDERSTAND")
    apply(p.engine, value)
    assert decision(p, "REPLAY").action == "REBUILD"
    resume(p)
    after = database_state(p.engine)
    assert len(after["learning_replay_jobs"]) == len(before["learning_replay_jobs"]) + 1
    resume(p)
    assert database_state(p.engine) == after


def test_without_recovery_history_is_noop(migrated_engine, settings):
    before = database_state(migrated_engine)
    value = plan_recovery(migrated_engine, settings)
    assert value.epoch is None and not value.decisions
    resume_recovery(migrated_engine, value, settings)
    assert database_state(migrated_engine) == before


def test_forged_plan_cannot_approve_a_held_job(restored):
    p = restored
    p.client = None
    value = plan(p)
    forged = replace(
        value,
        decisions=tuple(
            replace(d, action="APPROVE") if d.kind == "GENERATION" else d for d in value.decisions
        ),
    )
    before = database_state(p.engine)
    with pytest.raises(QuizStorageError, match="RECOVERY_PLAN_CHANGED"):
        resume(p, forged)
    assert database_state(p.engine) == before


def test_original_budget_block_is_approved_without_becoming_runnable(restored):
    p = restored
    p.allowed = False
    with p.engine.begin() as connection:
        connection.execute(
            update(QuizGenerationJob)
            .where(QuizGenerationJob.id == UUID(int=5002))
            .values(recovery_previous_status="BLOCKED_BY_BUDGET")
        )
    resume(p)
    after = database_state(p.engine)
    row = next(r for r in after["quiz_generation_jobs"] if r["id"] == UUID(int=5002))
    assert row["status"] == "BLOCKED_BY_BUDGET" and row["recovery_approved_at"]
    assert row["recovery_previous_status"] is None
    resume(p)
    assert database_state(p.engine) == after


def test_unreproducible_generation_is_held_while_grading_resumes(restored):
    p = restored
    with p.engine.begin() as connection:
        row = (
            connection.execute(
                select(QuizGenerationJob).where(QuizGenerationJob.id == UUID(int=5002))
            )
            .mappings()
            .one()
        )
        snapshot = row["input_snapshot"]
        snapshot["parameters"]["algorithm_version"] = "missing-version"
        connection.execute(
            update(QuizGenerationJob)
            .where(QuizGenerationJob.id == row["id"])
            .values(input_snapshot=snapshot)
        )
    assert decision(p, "GENERATION").reason == "GENERATION_PLAN_INVALID"
    assert decision(p, "GRADING").action == "RESUME"
    resume(p)
    after = database_state(p.engine)
    assert after["grading_jobs"][0]["status"] == "RETRY_WAIT"
    assert (
        next(r for r in after["quiz_generation_jobs"] if r["id"] == UUID(int=5002))[
            "recovery_approved_at"
        ]
        is None
    )


@pytest.mark.parametrize("change", ["algorithm", "parameters", "weight", "difficulty", "recipe"])
def test_unreproducible_pending_learning_input_is_held_without_attempt_or_outcome(restored, change):
    p = restored
    with p.engine.begin() as connection:
        snapshot = connection.scalar(
            select(QuizResponse.input_snapshot).where(QuizResponse.id == UUID(int=6005))
        )
        if change == "algorithm":
            snapshot["parameters"]["algorithm_version"] = "missing-version"
        elif change == "parameters":
            del snapshot["parameters"]
        elif change == "weight":
            del snapshot["contribution_weight"]
        elif change == "difficulty":
            del snapshot["item_estimated_b"]
        else:
            snapshot["slot"]["recipe"]["prior_version"] = "missing-prior"
        connection.execute(
            update(QuizResponse)
            .where(QuizResponse.id == UUID(int=6005))
            .values(input_snapshot=snapshot)
        )
    before = database_state(p.engine)
    result = decision(p, "GRADING")
    assert (result.action, result.reason) == ("WAIT", "REQUIRES_REVIEW")
    assert database_state(p.engine) == before
    resume(p)
    after = database_state(p.engine)
    assert after["grading_jobs"][0]["status"] == "BLOCKED_BY_RECOVERY"
    for table in ("responses", "grading_attempts", "grading_outcomes", "learning_events"):
        assert after[table] == before[table]
    assert p.client.calls == ()


def test_existing_retry_after_is_never_shortened(restored):
    p = restored
    with p.engine.begin() as connection:
        row = connection.execute(select(GradingAttempt)).mappings().one()
        due = row["started_at"] + timedelta(hours=2)
        connection.execute(
            update(GradingAttempt).values(
                status="FAILED",
                finished_at=row["started_at"],
                error_code="RATE_LIMITED",
                retry_not_before=due,
                retry_after_seconds=7200,
            )
        )
    resume(p)
    after = database_state(p.engine)
    assert after["grading_jobs"][0]["next_run_at"] == due
    assert after["grading_attempts"][0]["retry_after_seconds"] == 7200


def test_expired_evidence_does_not_cancel_already_accepted_grading(restored):
    p = restored
    value = document_for(revision=44)
    value["concepts"][0]["learning_objectives"].append("UNDERSTAND")
    with p.engine.connect() as connection:
        now = connection.scalar(select(text("clock_timestamp()")))
    value["claims"][0]["verification"].update(
        revision=2,
        record_id="verification:demo:ready-only:2",
        valid_until=(now - timedelta(days=1)).isoformat().replace("+00:00", "Z"),
    )
    apply(p.engine, value)
    assert decision(p, "GENERATION").action == "WAIT"
    assert decision(p, "GRADING").action == "RESUME"
    resume(p)
    assert database_state(p.engine)["grading_jobs"][0]["status"] == "RETRY_WAIT"


def test_withdrawal_preserves_final_invalidated_outcome_and_only_post_closes_generation(restored):
    p = restored
    value = document_for(revision=44)
    value["concepts"][0]["learning_objectives"].append("UNDERSTAND")
    value["claims"][0]["verification"].update(
        revision=2, status="CONTRADICTED", record_id="verification:demo:ready-only:2"
    )
    apply(p.engine, value)
    before = database_state(p.engine)
    assert before["grading_jobs"][0]["status"] == "CANCELLED"
    resume(p)
    assert database_state(p.engine)["grading_outcomes"] == before["grading_outcomes"]
    publish_replay(p)
    with Session(p.engine) as session:
        assert today_view(session, p.settings, p.client, True)["generation_action"] == "RESUME"
    with Session(p.engine) as session, session.begin():
        generate_today(session, p.settings, p.client, True)
    after = database_state(p.engine)
    daily = next(r for r in after["daily_sessions"] if r["id"] == UUID(int=5001))
    assert daily["generation_status"] == "EMPTY" and daily["published_at"] is None
    assert after["generation_attempts"] == before["generation_attempts"]
    assert p.client.calls == ()


def test_old_execution_cannot_finish_after_resume(restored):
    p = restored
    resume(p)
    before = database_state(p.engine)
    old = GradingExecutionClaim(UUID(int=6007), UUID(int=6008), None)
    with pytest.raises(QuizStorageError, match="EXECUTION_REPLACED"):
        _finish(p.engine, old, UUID(int=10001), LearningLlmError("TIMEOUT"))
    assert database_state(p.engine) == before


def test_concurrent_application_waits_then_rejects_stale_plan(restored):
    p = restored
    value = plan(p)
    with ThreadPoolExecutor(1) as pool:
        with p.engine.connect() as connection, connection.begin():
            connection.execute(text("SELECT id FROM learning_control FOR UPDATE"))
            future = pool.submit(resume, p, value)
            wait_for_control(p.engine, future)
            # 대기 중 갱신을 commit해 오래된 계획이 적용되지 않는지 확인합니다.
            connection.execute(update(LearningControl).values(recovery_epoch=uuid4()))
        with pytest.raises(QuizStorageError, match="RECOVERY_PLAN_CHANGED"):
            future.result(timeout=10)
    after = database_state(p.engine)
    assert after["learning_control"][0]["recovery_required"]
    assert after["grading_jobs"][0]["status"] == "BLOCKED_BY_RECOVERY"


def test_empty_recovery_still_registers_one_revalidation(migrated_engine, settings):
    prepare_restore(migrated_engine)
    value = plan_recovery(migrated_engine, settings)
    resume_recovery(migrated_engine, value, settings)
    after = database_state(migrated_engine)
    assert len(after["learning_replay_jobs"]) == 1
    assert after["learning_replay_jobs"][0]["target_source_version"] == 0
    assert not after["learning_control"][0]["recovery_required"]
    assert after["learning_control"][0]["projection_rebuild_required"]
    resume_recovery(migrated_engine, plan_recovery(migrated_engine, settings), settings)
    assert database_state(migrated_engine) == after


def test_final_failed_replay_is_not_a_general_retry(restored):
    p = restored
    resume(p)
    with p.engine.begin() as connection:
        connection.execute(
            update(LearningReplayJob)
            .where(LearningReplayJob.status == "QUEUED")
            .values(status="FAILED")
        )
    before = database_state(p.engine)
    assert decision(p, "REPLAY").action == "KEEP"
    resume(p)
    assert database_state(p.engine) == before


def test_missing_replay_input_is_recorded_as_held_need(migrated_engine, settings):
    prepare_restore(migrated_engine)
    with migrated_engine.begin() as connection:
        connection.execute(update(LearningControl).values(source_version=1))
    value = plan_recovery(migrated_engine, settings)
    assert value.decisions[0].action == "WAIT"
    assert value.decisions[0].reason == "LEARNING_EVENT_MISSING"
    resume_recovery(migrated_engine, value, settings)
    after = database_state(migrated_engine)
    assert len(after["learning_replay_jobs"]) == 1
    assert after["learning_replay_jobs"][0]["status"] == "BLOCKED_BY_RECOVERY"
    resume_recovery(migrated_engine, plan_recovery(migrated_engine, settings), settings)
    assert database_state(migrated_engine) == after


def test_superseded_replay_with_same_created_time_cannot_hide_published_target(
    restored, monkeypatch
):
    p = restored
    monkeypatch.setattr(recovery_jobs, "uuid4", lambda: UUID(int=1))
    resume(p)
    publish_replay(p)
    with p.engine.begin() as connection:
        created = connection.scalar(
            select(LearningReplayJob.created_at).where(LearningReplayJob.id == UUID(int=1))
        )
        connection.execute(
            update(LearningReplayJob)
            .where(LearningReplayJob.closed_reason == "RECOVERY_SUPERSEDED")
            .values(created_at=created)
        )
        # 생성 시각과 UUID만 정렬하면 취소된 작업이 먼저 선택되는 조건입니다.
        assert (
            connection.scalar(
                select(LearningReplayJob.status)
                .order_by(LearningReplayJob.created_at.desc(), LearningReplayJob.id.desc())
                .limit(1)
            )
            == "CANCELLED"
        )
    before = database_state(p.engine)
    assert decision(p, "REPLAY").action == "KEEP"
    resume(p)
    assert database_state(p.engine) == before
