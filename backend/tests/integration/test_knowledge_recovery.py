import json
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from hashlib import sha256
from threading import Event
from time import monotonic, sleep
from uuid import UUID, uuid4

import pytest
from knowledge_helpers import SCOPE, assert_error, document, encoded_export, publish
from learning_llm_helpers import generated_item
from llm_budget_helpers import budget_policy, policy_and_count, receipt
from quiz_helpers import generation_plan
from sqlalchemy import MetaData, event, func, select, text
from sqlalchemy.orm import Session
from test_admin_cli import run_terminal

from personal_learning_app.api import knowledge as api
from personal_learning_app.auth import reset_password
from personal_learning_app.import_auth import issue_import_token
from personal_learning_app.knowledge import parse_export
from personal_learning_app.knowledge_eligibility import claim_eligibility
from personal_learning_app.knowledge_imports import (
    KnowledgeImportError,
    fail_import,
    finish_import,
    register_scope,
    start_import,
    update_scope,
)
from personal_learning_app.knowledge_models import (
    KnowledgeImportToken,
    KnowledgeImportTokenScope,
    KnowledgeScope,
)
from personal_learning_app.learning import LearningObservation, replay_learning
from personal_learning_app.learning_event_storage import _record_learning_event
from personal_learning_app.learning_llm import GenerationResult, request_hash, validate_slot_item
from personal_learning_app.learning_models import (
    Base,
    DailySession,
    GenerationRecipe,
    GradingAttempt,
    GradingJob,
    GradingOutcome,
    LearningControl,
    LearningEvent,
    LearningReplayJob,
    LearningUnit,
    LlmInputCount,
    QuizGenerationJob,
    QuizItem,
    QuizItemClaim,
    QuizResponse,
    QuizSlot,
)
from personal_learning_app.learning_projection_storage import replace_learning_projection
from personal_learning_app.llm_budget import record_cost, reserve_call
from personal_learning_app.openai_request import PRICES, OpenAIExecution
from personal_learning_app.quiz import session_window
from personal_learning_app.quiz_generation_execution import GenerationExecutionClaim
from personal_learning_app.quiz_generation_requests import (
    begin_generation_attempt,
    finish_generation_attempt,
    register_generation_request,
)
from personal_learning_app.quiz_grading import GradingPlan
from personal_learning_app.quiz_grading_storage import _new_plan
from personal_learning_app.quiz_item_storage import ensure_generation_slots, store_generated_item
from personal_learning_app.quiz_outcome_storage import _outcome_values
from personal_learning_app.quiz_storage import (
    QuizStorageError,
    get_daily_generation,
    register_today_generation,
)
from personal_learning_app.recovery import prepare_restore

pytestmark = pytest.mark.integration
COMMAND = [sys.executable, "-m", "personal_learning_app.recovery"]
IMPORTS = "/api/v1/knowledge/imports"
CLAIM = "claim:demo:ready-only"
SECRET = "pla_import_" + "R" * 43


def database_state(engine, *, reflect=False):
    with engine.connect() as connection:
        metadata = Base.metadata
        if reflect:
            metadata = MetaData()
            metadata.reflect(connection, only=lambda name, _: name in Base.metadata.tables)
        return {
            name: [
                dict(row)
                for row in connection.execute(select(table).order_by(*table.primary_key)).mappings()
            ]
            for name, table in metadata.tables.items()
        }


def reserve_test_cost(session, request, attempt_id):
    policy, count = policy_and_count(request)
    session.add(
        LlmInputCount(request_id=request.request_id, body_hash=count.body_hash, tokens=count.tokens)
    )
    session.flush()
    assert reserve_call(session, attempt_id, policy, count) is not None


def seed_restore_data(
    engine,
    *,
    include_grading=True,
    include_outcomes=False,
    include_events=False,
    include_projection=False,
    include_generation_requests=False,
    include_grading_attempts=False,
    include_costs=False,
    now=None,
):
    """가짜 지식·여러 동기화 상태·폐기 전후 토큰을 실제 백업 검증에서도 재사용합니다."""
    if include_costs:
        include_generation_requests = True
    for key in ("knowledge", "disabled", "empty", "broken", "reading"):
        mapping = (
            SCOPE
            if key == "knowledge"
            else SCOPE.model_copy(
                update={"scope_key": key, "scope_id": f"scope:{key}", "vault_id": f"vault:{key}"}
            )
        )
        with Session(engine) as session, session.begin():
            register_scope(session, mapping)
        if key in {"knowledge", "disabled"}:
            value = document(empty=key != "knowledge")
            value.update(
                manifest_id=f"{key}-r42", scope_id=mapping.scope_id, vault_id=mapping.vault_id
            )
            if key == "knowledge" and include_generation_requests:
                value["concepts"][0]["learning_objectives"].append("UNDERSTAND")
            with Session(engine) as session, session.begin():
                ticket = start_import(session, value["manifest_id"])
            validated = parse_export(
                *encoded_export(value),
                scope=mapping,
                manifest_id=ticket.manifest_id,
                now=ticket.started_at,
            )
            with Session(engine) as session, session.begin():
                finish_import(session, ticket, validated)
                if key == "disabled":
                    update_scope(session, key, expected_configuration_version=1, enabled=False)
        elif key in {"broken", "reading"}:
            with Session(engine) as session, session.begin():
                ticket = start_import(session, f"{key}-r42")
            if key == "broken":
                with Session(engine) as session, session.begin():
                    fail_import(session, ticket, "HASH_MISMATCH")
    with Session(engine) as session, session.begin():
        active, revoked = uuid4(), uuid4()
        session.add_all(
            [
                KnowledgeImportToken(id=active, token_hash=sha256(SECRET.encode()).digest()),
                KnowledgeImportToken(
                    id=revoked, token_hash=sha256(b"previous-test-token").digest()
                ),
            ]
        )
        session.flush()
        session.get(KnowledgeImportToken, revoked).revoked_at = session.get(
            KnowledgeImportToken, revoked
        ).created_at
        session.add_all(
            [
                KnowledgeImportTokenScope(token_id=active, scope_key="knowledge"),
                KnowledgeImportTokenScope(token_id=revoked, scope_key="disabled"),
            ]
        )
        session.add_all(
            [
                LearningUnit(
                    id=UUID(int=4001),
                    vault_id="vault:demo",
                    concept_id="concept:demo:ready",
                    objective="RECALL",
                ),
                GenerationRecipe(
                    id=UUID(int=4002),
                    prior_version="recipe-prior-v1",
                    format="MCQ",
                    objective="RECALL",
                    reasoning_depth=1,
                    context_complexity=1,
                ),
            ]
        )
        if now is None:
            now = session.scalar(select(func.clock_timestamp()))
        plan = generation_plan(
            now, import_id=session.get(KnowledgeScope, "knowledge").current_import_id
        )
        if include_generation_requests:
            first = plan.slots[0]
            second = first.model_copy(
                update={
                    "slot_no": 2,
                    "unit": first.unit.model_copy(update={"objective": "UNDERSTAND"}),
                    "recipe": first.recipe.model_copy(update={"objective": "UNDERSTAND"}),
                }
            )
            plan = plan.model_copy(update={"slots": (first, second)})
            if include_costs:
                policy = budget_policy("QUIZ_GENERATION")
                execution = OpenAIExecution(
                    policy=policy,
                    price=PRICES[policy.model],
                    schema_version="learning-output-v1",
                    adapter_version="responses-v1",
                )
                plan = plan.model_copy(
                    update={
                        "execution_backend": "OPENAI",
                        "execution": execution,
                        "prompt_version": "quiz-generation-v1",
                    }
                )
        day, end = session_window(now)
        session.add_all(
            [
                DailySession(
                    id=UUID(int=5001),
                    session_date=day,
                    deadline_at=end,
                    generation_status="RUNNING",
                    planned_count=len(plan.slots),
                ),
                QuizGenerationJob(
                    id=UUID(int=5002),
                    session_id=UUID(int=5001),
                    status="RUNNING",
                    input_snapshot=plan.model_dump(mode="json"),
                    execution_token=UUID(int=5003),
                    lease_expires_at=now + timedelta(minutes=2),
                    next_run_at=now + timedelta(minutes=10),
                ),
            ]
        )
        session.flush()
        ensure_generation_slots(session, UUID(int=5002))
        if include_generation_requests:
            owner = GenerationExecutionClaim(UUID(int=5002), UUID(int=5003), None)
            request = register_generation_request(session, owner, UUID(int=9001), (1,))
            begin_generation_attempt(session, owner, request.request_id, UUID(int=9002))
            if include_costs:
                reserve_test_cost(session, request, UUID(int=9002))
                assert record_cost(session, UUID(int=9002), receipt()).amount is not None
            finish_generation_attempt(
                session,
                owner,
                UUID(int=9002),
                GenerationResult(
                    items=(validate_slot_item(request.slots[0], generated_item()),),
                    failures=(),
                    usage=None,
                ),
            )
            second_request = register_generation_request(session, owner, UUID(int=9003), (2,))
            begin_generation_attempt(session, owner, UUID(int=9003), UUID(int=9004))
            if include_costs:
                reserve_test_cost(session, second_request, UUID(int=9004))
        stored = store_generated_item(
            session,
            UUID(int=5002),
            1,
            generated_item(),
            execution_token=UUID(int=5003),
            recovery_epoch=None,
        )
        # 공개·수락이 끝난 전날 이력을 별도로 만들어 복원 시 원본/순번 보존을 검사합니다.
        accepted = now - timedelta(days=1)
        historical_plan = generation_plan(accepted, import_id=plan.slots[0].claims[0].import_id)
        selected = historical_plan.slots[0].model_copy(
            update={
                "recipe": historical_plan.slots[0].recipe.model_copy(
                    update={"format": "SUBJECTIVE"}
                )
            }
        )
        historical_plan = historical_plan.model_copy(update={"slots": (selected,)})
        question = generated_item(subjective=True)
        session.add(
            GenerationRecipe(
                id=UUID(int=4003),
                prior_version="recipe-prior-v1",
                format="SUBJECTIVE",
                objective="RECALL",
                reasoning_depth=1,
                context_complexity=1,
            )
        )
        session.flush()
        historical_day, historical_end = session_window(accepted)
        session.add(
            DailySession(
                id=UUID(int=6001),
                session_date=historical_day,
                deadline_at=historical_end,
                status="IN_PROGRESS",
                generation_status="READY",
                planned_count=1,
                published_at=accepted - timedelta(seconds=1),
            )
        )
        session.flush()
        session.add(
            QuizGenerationJob(
                id=UUID(int=6002),
                session_id=UUID(int=6001),
                status="SUCCEEDED",
                input_snapshot=historical_plan.model_dump(mode="json"),
            )
        )
        session.flush()
        session.add(
            QuizSlot(
                id=UUID(int=6003),
                generation_job_id=UUID(int=6002),
                slot_no=1,
                unit_id=UUID(int=4001),
                recipe_id=UUID(int=4003),
                status="VALIDATED",
                input_snapshot=historical_plan.slots[0].model_dump(mode="json"),
            )
        )
        session.flush()
        session.add(
            QuizItem(
                id=UUID(int=6004),
                slot_id=UUID(int=6003),
                format="SUBJECTIVE",
                version=1,
                estimated_b=stored.item.estimated_b,
                data=question,
                parameters_snapshot=stored.item.parameters_snapshot,
            )
        )
        session.flush()
        session.add_all(
            [
                QuizItemClaim(
                    item_id=UUID(int=6004),
                    vault_id=c.vault_id,
                    claim_id=c.claim_id,
                    import_id=c.import_id,
                    content_hash=c.content_hash,
                    verification_revision=c.verification_revision,
                    claim_snapshot=c.claim_snapshot,
                )
                for c in stored.claims
            ]
        )
        session.add(
            QuizResponse(
                id=UUID(int=6005),
                item_id=UUID(int=6004),
                submission_key=UUID(int=6006),
                question_version=1,
                confidence=4,
                receipt_seq=2 if include_outcomes else 1,
                accepted_at=accepted,
                answer={"format": "SUBJECTIVE", "text": "개발용 가상 학습자 답변입니다."},
                input_snapshot={
                    "schema_version": 1,
                    "slot": historical_plan.slots[0].model_dump(mode="json"),
                    "item": question,
                    "item_estimated_b": stored.item.estimated_b,
                    "parameters": stored.item.parameters_snapshot,
                    "contribution_weight": 1,
                    "claims": [
                        dict(
                            vault_id=c.vault_id,
                            claim_id=c.claim_id,
                            import_id=str(c.import_id),
                            content_hash=c.content_hash,
                            verification_revision=c.verification_revision,
                            claim=c.claim_snapshot,
                        )
                        for c in stored.claims
                    ],
                },
            )
        )
        session.get(LearningControl, 1).next_receipt_seq = 3 if include_outcomes else 2
        session.flush()
        if include_grading:
            response = session.get(QuizResponse, UUID(int=6005))
            session.add(
                GradingJob(
                    id=UUID(int=6007),
                    response_id=response.id,
                    status="RUNNING",
                    execution_token=UUID(int=6008),
                    lease_expires_at=now + timedelta(minutes=2),
                    next_run_at=now + timedelta(minutes=10),
                    input_snapshot=_new_plan(response, "SCRIPTED", "grading-v1").model_dump(
                        mode="json"
                    ),
                )
            )
            session.flush()

            if include_grading_attempts:
                grading = session.get(GradingJob, UUID(int=6007))
                # 위 job에 저장된 요청 ID와 입력을 그대로 사용합니다.
                request = GradingPlan.model_validate_json(
                    json.dumps(grading.input_snapshot)
                ).request
                session.add(
                    GradingAttempt(
                        id=UUID(int=10001),
                        job_id=grading.id,
                        request_id=request.request_id,
                        input_hash=request_hash(request),
                        attempt_no=1,
                        execution_token=grading.execution_token,
                        recovery_epoch=grading.recovery_epoch,
                        started_at=now,
                    )
                )
                session.flush()

        if include_outcomes:
            # 별도 과거 MCQ 결과와 미완료 주관식 작업을 함께 백업합니다.
            accepted = now - timedelta(days=2)
            historical_plan = generation_plan(accepted, import_id=plan.slots[0].claims[0].import_id)
            day, end = session_window(accepted)
            session.add(
                DailySession(
                    id=UUID(int=7001),
                    session_date=day,
                    deadline_at=end,
                    status="COMPLETED",
                    generation_status="READY",
                    planned_count=1,
                    published_at=accepted - timedelta(seconds=1),
                    closed_at=accepted + timedelta(seconds=1),
                    closed_reason="ALL_ANSWERED",
                )
            )
            session.flush()
            session.add(
                QuizGenerationJob(
                    id=UUID(int=7002),
                    session_id=UUID(int=7001),
                    status="SUCCEEDED",
                    input_snapshot=historical_plan.model_dump(mode="json"),
                )
            )
            session.flush()
            session.add(
                QuizSlot(
                    id=UUID(int=7003),
                    generation_job_id=UUID(int=7002),
                    slot_no=1,
                    unit_id=UUID(int=4001),
                    recipe_id=UUID(int=4002),
                    status="VALIDATED",
                    input_snapshot=historical_plan.slots[0].model_dump(mode="json"),
                )
            )
            session.flush()
            session.add(
                QuizItem(
                    id=UUID(int=7004),
                    slot_id=UUID(int=7003),
                    format="MCQ",
                    version=1,
                    estimated_b=stored.item.estimated_b,
                    data=stored.item.data,
                    parameters_snapshot=stored.item.parameters_snapshot,
                )
            )
            session.flush()
            session.add_all(
                [
                    QuizItemClaim(
                        item_id=UUID(int=7004),
                        vault_id=c.vault_id,
                        claim_id=c.claim_id,
                        import_id=c.import_id,
                        content_hash=c.content_hash,
                        verification_revision=c.verification_revision,
                        claim_snapshot=c.claim_snapshot,
                    )
                    for c in stored.claims
                ]
            )
            snapshot = dict(session.get(QuizResponse, UUID(int=6005)).input_snapshot)
            snapshot.update(
                slot=historical_plan.slots[0].model_dump(mode="json"), item=stored.item.data
            )
            session.add(
                QuizResponse(
                    id=UUID(int=7005),
                    item_id=UUID(int=7004),
                    submission_key=UUID(int=7006),
                    question_version=1,
                    confidence=3,
                    receipt_seq=1,
                    accepted_at=accepted,
                    answer={"format": "MCQ", "choice_id": "B"},
                    input_snapshot=snapshot,
                )
            )
            session.flush()
            session.add(
                GradingOutcome(
                    id=UUID(int=7007),
                    response_id=UUID(int=7005),
                    **_outcome_values(
                        "mcq-v1",
                        "GRADED",
                        0,
                        stored.item.data["explanation"],
                        None,
                        {"choice_id": "B", "correct_choice_id": "A"},
                    ),
                )
            )
            session.flush()
            if include_events:
                _record_learning_event(
                    session,
                    session.get(QuizResponse, UUID(int=7005)),
                    session.get(GradingOutcome, UUID(int=7007)),
                    "GRADED",
                )
                replay = session.scalar(select(LearningReplayJob))
                replay.status = "RUNNING"
                replay.target_source_version = 1
                replay.execution_token = UUID(int=8001)
                replay.lease_expires_at = now + timedelta(minutes=2)
                replay.next_run_at = now + timedelta(minutes=10)
                session.flush()
                if include_projection:
                    event = session.scalar(select(LearningEvent))
                    projection = replay_learning(
                        [
                            LearningObservation.model_validate_json(
                                json.dumps(event.data["observation"])
                            )
                        ]
                    )
                    replace_learning_projection(session, projection, source_version=1)


def assert_prepared_preserves_data(before, after, *, backup_month=None):
    unfinished = {"QUEUED", "RUNNING", "RETRY_WAIT", "BLOCKED_BY_BUDGET", "BLOCKED_BY_RECOVERY"}
    blocked_sessions = {
        job["session_id"] for job in before["quiz_generation_jobs"] if job["status"] in unfinished
    }
    epoch = after["learning_control"][0]["recovery_epoch"]
    for name, rows in before.items():
        if name == "learning_control":
            assert isinstance(epoch, UUID)
            assert after[name] == [
                {
                    **row,
                    "recovery_epoch": epoch,
                    "recovery_required": True,
                    "projection_rebuild_required": True,
                }
                for row in rows
            ]
            if rows[0]["recovery_required"]:
                assert epoch == rows[0]["recovery_epoch"]
            else:
                assert epoch != rows[0]["recovery_epoch"]
        elif name == "llm_restore_windows" and backup_month is not None:
            assert rows == []
            assert after[name] == [
                {"recovery_epoch": epoch, "start_month": date.fromisoformat(backup_month + "-01")}
            ]
        elif name == "daily_sessions":
            assert after[name] == [
                row
                | (
                    {"generation_status": "BLOCKED_BY_RECOVERY"}
                    if row["id"] in blocked_sessions
                    else {}
                )
                for row in rows
            ]
        elif name in {"quiz_generation_jobs", "grading_jobs", "learning_replay_jobs"}:
            assert after[name] == [
                row
                | (
                    {
                        "status": "BLOCKED_BY_RECOVERY",
                        "recovery_epoch": epoch,
                        "recovery_previous_status": row["recovery_previous_status"]
                        if row["status"] == "BLOCKED_BY_RECOVERY"
                        else row["status"],
                        "execution_token": None,
                        "lease_expires_at": None,
                        **(
                            {"recovery_approved_at": None} if name == "quiz_generation_jobs" else {}
                        ),
                    }
                    if row["status"] in unfinished
                    else {}
                )
                for row in rows
            ]
        elif name == "knowledge_scopes":
            assert after[name] == [
                {
                    **row,
                    "sync_state": "BLOCKED",
                    "requires_new_revision": True,
                    "lease_token": None,
                    "lease_expires_at": None,
                    "lease_manifest_id": None,
                    "lease_previous_state": None,
                    "lease_previous_requires_new_revision": None,
                    "last_error_code": "RESTORE_REQUIRED",
                }
                for row in rows
            ]
        elif name == "knowledge_import_tokens":
            for old, new in zip(rows, after[name], strict=True):
                assert new["revoked_at"] is not None
                assert new == {**old, "revoked_at": new["revoked_at"]}
                if old["revoked_at"] is not None:
                    assert new["revoked_at"] == old["revoked_at"]
                else:
                    assert new["revoked_at"] >= old["created_at"]
        else:
            assert after[name] == rows


def test_preparation_is_atomic_repeatable_and_preserves_every_other_field(
    signed_in, migrated_engine
):
    seed_restore_data(migrated_engine)
    before = database_state(migrated_engine)
    assert prepare_restore(migrated_engine) == {
        "revoked_tokens": 1,
        "blocked_scopes": 5,
        "blocked_generation_jobs": 1,
        "blocked_grading_jobs": 1,
        "blocked_replay_jobs": 0,
    }
    after = database_state(migrated_engine)
    assert_prepared_preserves_data(before, after)
    assert prepare_restore(migrated_engine) == {
        "revoked_tokens": 0,
        "blocked_scopes": 5,
        "blocked_generation_jobs": 0,
        "blocked_grading_jobs": 0,
        "blocked_replay_jobs": 0,
    }
    assert database_state(migrated_engine) == after


def test_empty_database_without_admin_can_be_prepared(migrated_engine):
    before = database_state(migrated_engine)
    assert prepare_restore(migrated_engine) == {
        "revoked_tokens": 0,
        "blocked_scopes": 0,
        "blocked_generation_jobs": 0,
        "blocked_grading_jobs": 0,
        "blocked_replay_jobs": 0,
    }
    assert_prepared_preserves_data(before, database_state(migrated_engine))


def test_restore_preserves_terminal_jobs_inputs_backoff_and_original_blocked_status(
    migrated_engine,
):
    statuses = (
        "QUEUED",
        "RUNNING",
        "RETRY_WAIT",
        "BLOCKED_BY_BUDGET",
        "BLOCKED_BY_RECOVERY",
        "SUCCEEDED",
        "FAILED",
        "CANCELLED",
        "EXPIRED",
    )
    with Session(migrated_engine) as session, session.begin():
        now = session.scalar(select(func.clock_timestamp()))
        snapshot = generation_plan(now).model_dump(mode="json")
        epoch = uuid4()
        for index, status in enumerate(statuses):
            day, end = session_window(now - timedelta(days=index))
            daily_id = uuid4()
            daily = DailySession(id=daily_id, session_date=day, deadline_at=end, planned_count=1)
            job = QuizGenerationJob(
                id=uuid4(),
                session_id=daily_id,
                status=status,
                input_snapshot=snapshot,
                next_run_at=now + timedelta(hours=index + 1),
                recovery_epoch=epoch,
                recovery_approved_at=now,
            )
            if status == "SUCCEEDED":
                daily.status = daily.generation_status = "READY"
                daily.published_at = now
            elif status in {"FAILED", "CANCELLED", "EXPIRED"}:
                daily.status = "FAILED"
                daily.generation_status = "FAILED"
                daily.closed_at, daily.closed_reason = now, "TEST_FINAL"
            else:
                daily.generation_status = status
            if status == "RUNNING":
                job.execution_token, job.lease_expires_at = uuid4(), now + timedelta(minutes=2)
            elif status == "BLOCKED_BY_RECOVERY":
                job.recovery_previous_status = "RETRY_WAIT"
            session.add_all([daily, job])
    before = database_state(migrated_engine)
    assert prepare_restore(migrated_engine)["blocked_generation_jobs"] == 4
    after = database_state(migrated_engine)
    assert_prepared_preserves_data(before, after)
    assert prepare_restore(migrated_engine)["blocked_generation_jobs"] == 0
    assert database_state(migrated_engine) == after
    with Session(migrated_engine) as session, session.begin():
        assert session.get(LearningControl, 1).recovery_required
        value = get_daily_generation(session, session_window(now)[0])
        assert value.job.status == "BLOCKED_BY_RECOVERY"
        assert value.job.input_snapshot == snapshot
        with pytest.raises(QuizStorageError, match="RECOVERY_REQUIRED"):
            register_today_generation(session, None)


@pytest.mark.parametrize("phase", ["scopes", "jobs", "commit"])
def test_failure_rolls_back_tokens_and_all_scopes(signed_in, migrated_engine, phase):
    seed_restore_data(migrated_engine)
    before = database_state(migrated_engine)

    def fail_statement(connection, cursor, statement, parameters, context, many):
        table = "quiz_generation_jobs" if phase == "jobs" else "knowledge_scopes"
        if statement.startswith(f"UPDATE {table}"):
            raise RuntimeError("injected restore failure")

    def fail_commit(connection):
        raise RuntimeError("injected commit failure")

    name, listener = (
        ("commit", fail_commit) if phase == "commit" else ("before_cursor_execute", fail_statement)
    )
    event.listen(migrated_engine, name, listener)
    try:
        with pytest.raises(RuntimeError, match="injected"):
            prepare_restore(migrated_engine)
    finally:
        event.remove(migrated_engine, name, listener)
    assert database_state(migrated_engine) == before


def test_previous_import_ticket_cannot_restore_ready_or_report_late_failure(
    signed_in, migrated_engine
):
    seed_restore_data(migrated_engine)
    with Session(migrated_engine) as session, session.begin():
        ticket = start_import(session, "knowledge-r43")
    validated = parse_export(
        *encoded_export(document(43)),
        scope=SCOPE,
        manifest_id=ticket.manifest_id,
        now=ticket.started_at,
    )
    prepare_restore(migrated_engine)
    before = database_state(migrated_engine)
    with Session(migrated_engine) as session, session.begin():
        with pytest.raises(KnowledgeImportError, match="IMPORT_REPLACED"):
            finish_import(session, ticket, validated)
        assert not fail_import(session, ticket, "EXPORT_INVALID")
    assert database_state(migrated_engine) == before


def test_old_tokens_and_noop_stay_blocked_until_fresh_full(signed_in, migrated_engine, tmp_path):
    client = signed_in
    assert client.post("/api/v1/knowledge/scopes", json=SCOPE.model_dump()).status_code == 201
    path = tmp_path / "before.token"
    issue_import_token(migrated_engine, ["knowledge"], path)
    for revision in (41, 42):
        publish(client, document(revision))
        assert (
            client.post(IMPORTS, json={"manifest_id": f"knowledge-r{revision}"}).status_code == 201
        )
    prepare_restore(migrated_engine)
    reset_password(migrated_engine, "restored-administrator-password")
    response = client.post(
        "/api/v1/auth/login", json={"password": "restored-administrator-password"}
    )
    assert response.status_code == 200
    client.headers["X-CSRF-Token"] = response.json()["csrf_token"]
    for version, enabled in ((1, False), (2, True)):
        assert (
            client.patch(
                "/api/v1/knowledge/scopes/knowledge",
                json={"expected_configuration_version": version, "enabled": enabled},
            ).status_code
            == 200
        )
    with Session(migrated_engine) as session:
        result = claim_eligibility(
            session, scope_key="knowledge", claim_id=CLAIM, objective="RECALL"
        )
        assert not result["eligible"] and "SYNC_NOT_READY" in result["reasons"]
    client.cookies.clear()
    client.headers.pop("Origin")
    client.headers.pop("X-CSRF-Token")
    client.headers["Authorization"] = "Bearer " + path.read_text().strip()
    assert_error(client.post(IMPORTS, json={"manifest_id": "knowledge-r42"}), 401, "AUTH_REQUIRED")
    replacement = tmp_path / "after.token"
    issue_import_token(migrated_engine, ["knowledge"], replacement)
    client.headers["Authorization"] = "Bearer " + replacement.read_text().strip()
    for revision in (41, 42):
        response = client.post(IMPORTS, json={"manifest_id": f"knowledge-r{revision}"})
        assert response.status_code == 200 and response.json()["outcome"] == "NOOP"
        assert (
            response.json()["sync_state"] == "BLOCKED" and response.json()["requires_new_revision"]
        )
    publish(client, document(40))
    assert_error(client.post(IMPORTS, json={"manifest_id": "knowledge-r40"}), 409, "STALE_REVISION")
    manifest, _ = publish(client, document(43))
    manifest.write_bytes(manifest.read_bytes() + b" ")
    assert_error(client.post(IMPORTS, json={"manifest_id": "knowledge-r43"}), 422, "HASH_MISMATCH")
    with Session(migrated_engine) as session:
        assert session.get(KnowledgeScope, "knowledge").sync_state == "BLOCKED"
    publish(client, document(43))
    response = client.post(IMPORTS, json={"manifest_id": "knowledge-r43"})
    assert response.status_code == 201 and response.json()["sync_state"] == "READY"
    assert not response.json()["requires_new_revision"]
    with Session(migrated_engine) as session:
        result = claim_eligibility(
            session, scope_key="knowledge", claim_id=CLAIM, objective="RECALL"
        )
        assert result["eligible"]


@pytest.mark.parametrize("bearer", [False, True])
def test_file_phase_result_cannot_cross_restore_boundary(
    signed_in, migrated_engine, tmp_path, monkeypatch, bearer
):
    client = signed_in
    assert client.post("/api/v1/knowledge/scopes", json=SCOPE.model_dump()).status_code == 201
    if bearer:
        path = tmp_path / "inflight.token"
        issue_import_token(migrated_engine, ["knowledge"], path)
        client.cookies.clear()
        client.headers.pop("Origin")
        client.headers["Authorization"] = "Bearer " + path.read_text().strip()
    publish(client, document())
    original = api.load_export

    def prepare_during_read(*args, **kwargs):
        validated = original(*args, **kwargs)
        assert client.app.state.database.engine.pool.checkedout() == 0
        prepare_restore(migrated_engine)
        return validated

    monkeypatch.setattr(api, "load_export", prepare_during_read)
    assert_error(
        client.post(IMPORTS, json={"manifest_id": "knowledge-r42"}),
        401 if bearer else 409,
        "AUTH_REQUIRED" if bearer else "IMPORT_REPLACED",
    )
    with Session(migrated_engine) as session:
        scope = session.get(KnowledgeScope, "knowledge")
        assert scope.sync_state == "BLOCKED" and scope.requires_new_revision
        assert scope.current_import_id is None and scope.lease_token is None


def test_preparation_waits_for_final_import_then_blocks_its_result(
    signed_in, migrated_engine, monkeypatch
):
    client = signed_in
    assert client.post("/api/v1/knowledge/scopes", json=SCOPE.model_dump()).status_code == 201
    publish(client, document())
    original = api.finish_import
    entered, release = Event(), Event()

    def pause(*args, **kwargs):
        result = original(*args, **kwargs)
        entered.set()
        assert release.wait(5)
        return result

    monkeypatch.setattr(api, "finish_import", pause)
    with ThreadPoolExecutor(max_workers=2) as executor:
        importing = executor.submit(client.post, IMPORTS, json={"manifest_id": "knowledge-r42"})
        try:
            assert entered.wait(5)
            preparing = executor.submit(prepare_restore, migrated_engine)
            deadline = monotonic() + 3
            with migrated_engine.connect().execution_options(
                isolation_level="AUTOCOMMIT"
            ) as connection:
                while monotonic() < deadline:
                    if connection.scalar(
                        text(
                            "SELECT count(*) FROM pg_stat_activity "
                            "WHERE datname=current_database() AND wait_event_type='Lock' "
                            "AND query LIKE '%admin_credentials%FOR UPDATE%'"
                        )
                    ):
                        break
                    sleep(0.02)
                else:
                    pytest.fail("Restore preparation did not wait for the administrator lock")
            assert not preparing.done()
        finally:
            release.set()
        response = importing.result(timeout=5)
        assert response.status_code == 201
        assert preparing.result(timeout=5)["blocked_scopes"] == 1
    with Session(migrated_engine) as session:
        scope = session.get(KnowledgeScope, "knowledge")
        assert scope.sync_state == "BLOCKED" and scope.requires_new_revision
        assert scope.current_import_id == UUID(response.json()["import_id"])


def test_real_tty_preparation_and_cancel(signed_in, migrated_engine):
    seed_restore_data(migrated_engine)
    before = database_state(migrated_engine)
    code, transcript = run_terminal(
        ["prepare-restore"], [("RESTORE를 입력하세요: ", "cancel")], command=COMMAND
    )
    assert code == 1 and "취소" in transcript
    assert database_state(migrated_engine) == before
    code, transcript = run_terminal(
        ["prepare-restore"],
        [("RESTORE를 입력하세요: ", "RESTORE"), ("YYYY-MM) > ", "2026-01")],
        command=COMMAND,
    )
    assert code == 0 and "복원 준비 완료" in transcript and SECRET not in transcript
    assert_prepared_preserves_data(before, database_state(migrated_engine), backup_month="2026-01")


def test_real_cli_rejects_piped_confirmation_without_modifying_db(signed_in, migrated_engine):
    seed_restore_data(migrated_engine)
    before = database_state(migrated_engine)
    result = subprocess.run(
        COMMAND + ["prepare-restore"], input="RESTORE\n", capture_output=True, text=True, timeout=10
    )
    assert result.returncode == 1 and "TTY" in result.stderr
    assert database_state(migrated_engine) == before


def test_missing_schema_fails_before_restore_confirmation(database_engine):
    code, transcript = run_terminal(["prepare-restore"], [], command=COMMAND)
    assert code == 1 and "alembic upgrade head" in transcript
    assert "RESTORE를 입력하세요" not in transcript
