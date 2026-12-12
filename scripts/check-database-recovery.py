"""격리 테스트 프로젝트에서 실제 DB 백업·복원과 재생성 후 영속화를 검증합니다."""

import argparse
import contextlib
import http.cookiejar
import importlib.util
import io
import json
import subprocess
import tempfile
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("manage_db", ROOT / "scripts/manage-db.py")
recovery = importlib.util.module_from_spec(spec)
spec.loader.exec_module(recovery)

PASSWORD = "recovery-test-original-password"

# 이 검증은 운영에 없는 가짜 업무 테이블을 넣어 인증 테이블 외의 전체 복원도 확인합니다.
SEED = """
import runpy
import sys
from uuid import UUID
from sqlalchemy import select, text, update
from sqlalchemy.orm import Session
from personal_learning_app.auth import initialize_admin
from personal_learning_app.learning_replay_publication import (
    calculate_learning_replay, publish_learning_replay,
)
from personal_learning_app.learning_replay_storage import claim_learning_replay
from personal_learning_app.learning_models import LearningReplayJob, QuizItem
from personal_learning_app.quiz_outcome_storage import _lock_context, record_invalidated_outcome
from personal_learning_app.settings import Settings
from personal_learning_app.db import Database
settings = Settings()
assert settings.app_env == "test" and settings.postgres_db.startswith("pla_test_")
database = Database(settings)
initialize_admin(database.engine, "recovery-test-original-password")
sys.path[:0] = ["tests", "tests/integration"]
helpers = runpy.run_path("tests/integration/test_knowledge_recovery.py")
helpers["seed_restore_data"](database.engine, include_outcomes=True, include_events=True,
                           include_projection=True, include_costs=True,
                           include_grading_attempts=True)
from test_operational_recovery import seed_correction, history_digest
seed_correction(database.engine)
# 저장만 된 결과를 실제 replay 서비스로 게시한 뒤 백업합니다.
with Session(database.engine) as session, session.begin():
    job_id = session.execute(text(
        "UPDATE learning_replay_jobs SET lease_expires_at=clock_timestamp()-interval '1 second' "
        "RETURNING id"
    )).scalar_one()
    claim = claim_learning_replay(session, job_id)
calculation = calculate_learning_replay(database.engine, claim)
with Session(database.engine) as session, session.begin():
    publish_learning_replay(session, calculation)
# 게시된 값과 완료 이력을 유지한 채 다음 source의 실행 중 작업도 함께 백업합니다.
with Session(database.engine) as session, session.begin():
    _lock_context(session, UUID(int=7005))
    session.execute(update(QuizItem).where(QuizItem.id == UUID(int=7004)).values(
        invalidated_at=text("clock_timestamp()"), invalidation_reason="WITHDRAWN",
    ))
    record_invalidated_outcome(session, UUID(int=7005))
    pending_id = session.scalar(select(LearningReplayJob.id).where(
        LearningReplayJob.status == "QUEUED"))
    assert claim_learning_replay(session, pending_id) is not None
    session.execute(update(LearningReplayJob).where(LearningReplayJob.id == pending_id).values(
        execution_token=UUID(int=8002),
        lease_expires_at=text("clock_timestamp()+interval '2 minutes'"),
        next_run_at=text("clock_timestamp()+interval '10 minutes'"),
    ))
digest = history_digest(database.engine)
with database.engine.begin() as connection:
    connection.execute(text(
        "CREATE TABLE recovery_sentinel "
        "(id bigserial PRIMARY KEY, value jsonb, content bytea, digest text)"
    ))
    connection.execute(
        text("INSERT INTO recovery_sentinel(value, content, digest) "
             "VALUES (CAST(:value AS jsonb), :content, :digest)"),
        {"value": '{"note":"복원 확인"}', "content": bytes.fromhex("00ffab"), "digest": digest},
    )
database.engine.dispose()
"""

VERIFY = """
import sys
import json
from uuid import UUID
from sqlalchemy import select, text
from sqlalchemy.orm import Session
from personal_learning_app.auth import AuthError, PASSWORD_HASH, session_status
from personal_learning_app.import_auth import require_import_token
from personal_learning_app.knowledge_eligibility import claim_eligibility
from personal_learning_app.learning import LearningUnitKey, RecipeKey
from personal_learning_app.learning_llm import request_hash
from personal_learning_app.learning_storage import get_learning_unit, get_generation_recipe
from personal_learning_app.learning_models import (
    GradingAttempt, GradingJob, GradingOutcome, LearningControl, LearningEvent, LearningReplayJob,
    QuizGenerationJob, QuizItem, QuizResponse, LearningUnitState, RecipeState,
    GenerationRequest, GenerationRequestSlot, GenerationAttempt,
)
from personal_learning_app.quiz_item_storage import get_generation_slots, get_quiz_item
from personal_learning_app.quiz_grading import GradingPlan
from personal_learning_app.quiz_storage import get_daily_generation
from personal_learning_app.settings import Settings
from personal_learning_app.db import Database
settings = Settings()
assert settings.app_env == "test" and settings.postgres_db.startswith("pla_test_")
database = Database(settings)
assert database.readiness_code() is None
sys.path[:0] = ["tests", "tests/integration"]
from test_operational_recovery import history_digest
digest = history_digest(database.engine)
with database.engine.connect() as connection:
    row = connection.execute(text(
        "SELECT value, content, digest FROM recovery_sentinel WHERE id=1"
    )).one()
    assert row.digest == digest
    assert row.value == {"note": "복원 확인"} and row.content == bytes.fromhex("00ffab")
    assert connection.execute(text(
        "SELECT last_value FROM recovery_sentinel_id_seq"
    )).scalar_one() == 1
    assert connection.execute(text("SELECT attempt_count FROM auth_login_limits")).scalar_one() == 5
    credential = connection.execute(text(
        "SELECT password_hash, credential_version FROM admin_credentials"
    )).one()
    assert credential.credential_version == 1
    assert PASSWORD_HASH.verify("recovery-test-original-password", credential.password_hash)
assert session_status(database.engine, TOKEN) == EXPECTED_SESSION
with Session(database.engine) as session, session.begin():
    unit = get_learning_unit(session, LearningUnitKey(vault_id="vault:demo",
        concept_id="concept:demo:ready", objective="RECALL"))
    recipe = get_generation_recipe(session, RecipeKey(prior_version="recipe-prior-v1",
        format="MCQ", objective="RECALL", reasoning_depth=1, context_complexity=1))
    assert unit.id == UUID(int=4001) and recipe.id == UUID(int=4002)
    assert unit.created_at.utcoffset().total_seconds() == 0
    assert recipe.created_at.utcoffset().total_seconds() == 0
    assert session.execute(text("SELECT count(*) FROM learning_units")).scalar_one() == 2
    assert session.execute(text("SELECT count(*) FROM generation_recipes")).scalar_one() == 3
    job = session.get(QuizGenerationJob, UUID(int=5002))
    assert job.status == "RUNNING" and job.execution_token == UUID(int=5003)
    assert job.lease_expires_at is not None and job.next_run_at > job.created_at
    assert job.input_snapshot["execution_backend"] == "OPENAI"
    claim_id = job.input_snapshot["slots"][0]["claims"][0]["claim"]["claim_id"]
    assert claim_id == "claim:demo:ready-only"
    assert job.recovery_epoch is job.recovery_previous_status is job.recovery_approved_at is None
    control = session.get(LearningControl, 1)
    assert not control.recovery_required and control.projection_rebuild_required
    assert control.source_version == (3 if SOURCE_ADVANCED else 2)
    assert control.published_source_version == 1
    unit_state = session.get(LearningUnitState, UUID(int=4001))
    recipe_state = session.get(RecipeState, UUID(int=4002))
    assert unit_state.source_version == recipe_state.source_version == 1
    assert unit_state.effective_answer_count == recipe_state.effective_answer_count == 1
    assert unit_state.high_confidence_error_count == 1
    assert unit_state.theta < 0 and recipe_state.calibration_offset > 0
    assert control.recovery_epoch is None
    daily = session.execute(text("SELECT session_date FROM daily_sessions WHERE id=:id"),
        {"id": UUID(int=5001)}).scalar_one()
    assert get_daily_generation(session, daily).job.id == job.id
    slots = get_generation_slots(session, job.id)
    assert len(slots) == 2 and slots[0].status == "VALIDATED" and slots[1].status == "GENERATING"
    for request_id, attempt_id, slot_no, status in (
        (9001,9002,1,"RESPONDED"), (9003,9004,2,"STARTED"),
    ):
        request = session.get(GenerationRequest, UUID(int=request_id))
        attempt = session.get(GenerationAttempt, UUID(int=attempt_id))
        assert request.job_id == job.id
        assert request.input_snapshot["request_id"] == str(request.id)
        assert request.input_snapshot["slots"] == [job.input_snapshot["slots"][slot_no-1]]
        link = session.scalar(select(GenerationRequestSlot).where(
            GenerationRequestSlot.request_id == request.id))
        assert link.slot_id == slots[slot_no-1].id and link.quality_round == 1
        assert attempt.request_id == request.id and attempt.attempt_no == 1
        assert attempt.status == status
        assert attempt.execution_token == UUID(int=5003) and attempt.recovery_epoch is None
        if status == "RESPONDED":
            assert attempt.finished_at >= attempt.started_at
            assert attempt.result["items"][0]["slot_no"] == 1 and not attempt.result["failures"]
        else:
            assert attempt.finished_at is attempt.result is attempt.error_code is None
    item_id = session.scalar(select(QuizItem.id).where(QuizItem.slot_id == slots[0].id))
    stored = get_quiz_item(session, item_id)
    assert stored.item.data["correct_choice_id"] == "A" and stored.item.version == 1
    assert stored.item.parameters_snapshot == job.input_snapshot["parameters"]
    assert stored.item.estimated_b == job.input_snapshot["slots"][0]["item_estimated_b"]
    assert len(stored.claims) == 1
    assert (stored.item.invalidated_at is not None) == SOURCE_ADVANCED
    if SOURCE_ADVANCED:
        assert stored.item.invalidation_reason == "VERIFICATION_WITHDRAWN"
    response = session.get(QuizResponse, UUID(int=6005))
    assert response.item_id == UUID(int=6004) and response.receipt_seq == 2
    assert response.submission_key == UUID(int=6006) and response.confidence == 4
    assert response.answer == {"format": "SUBJECTIVE", "text": "개발용 가상 학습자 답변입니다."}
    assert response.input_snapshot["item"] == session.get(QuizItem, UUID(int=6004)).data
    assert response.input_snapshot["parameters"] == stored.item.parameters_snapshot
    grading = session.get(GradingJob, UUID(int=6007))
    if SOURCE_ADVANCED:
        assert grading.status == "CANCELLED"
        assert grading.execution_token is grading.lease_expires_at is None
        invalid = session.scalar(select(GradingOutcome).where(
            GradingOutcome.response_id == response.id))
        assert invalid.status == "INVALIDATED" and invalid.score is None
        latest = session.scalar(select(LearningEvent).where(LearningEvent.source_version == 3))
        assert latest.event_type == "EXCLUDED" and latest.response_id == response.id
        assert latest.outcome_id == invalid.id and latest.receipt_seq == response.receipt_seq
        assert latest.data["observation"]["valid"] is False
        assert latest.data["observation"]["score"] is None
    else:
        assert grading.status == "RUNNING" and grading.execution_token == UUID(int=6008)
        assert grading.lease_expires_at is not None
    assert grading.input_snapshot["request"]["response_id"] == str(response.id)
    assert grading.input_snapshot["request"]["answer"] == response.answer["text"]
    assert grading.input_snapshot["request"]["question"] == response.input_snapshot["item"]
    attempt = session.get(GradingAttempt, UUID(int=10001))
    request = GradingPlan.model_validate_json(json.dumps(grading.input_snapshot)).request
    assert attempt.job_id == grading.id and attempt.request_id == request.request_id
    assert attempt.input_hash == request_hash(request) and attempt.attempt_no == 1
    assert attempt.status == "STARTED" and attempt.execution_token == UUID(int=6008)
    assert attempt.recovery_epoch is attempt.finished_at is attempt.result is None
    assert attempt.error_code is attempt.retry_not_before is attempt.retry_after_seconds is None
    assert session.get(LearningControl, 1).next_receipt_seq == 3
    outcome = session.get(GradingOutcome, UUID(int=7007))
    assert outcome.response_id == UUID(int=7005) and outcome.status == "GRADED"
    assert outcome.score == 0 and outcome.max_score == 1 and outcome.reason is None
    assert outcome.grading_version == "mcq-v1"
    assert outcome.feedback == session.get(QuizItem, UUID(int=7004)).data["explanation"]
    assert outcome.data["result"] == {"choice_id": "B", "correct_choice_id": "A"}
    assert session.get(QuizResponse, UUID(int=7005)).receipt_seq == 1
    learning_event = session.scalar(select(LearningEvent).where(LearningEvent.source_version == 1))
    assert learning_event.event_type == "GRADED" and learning_event.source_version == 1
    assert learning_event.outcome_id == outcome.id
    assert learning_event.response_id == outcome.response_id
    assert learning_event.receipt_seq == 1
    assert learning_event.data["observation"]["score"] == 0
    assert learning_event.data["observation"]["valid"] is True
    excluded = session.scalar(select(LearningEvent).where(LearningEvent.source_version == 2))
    assert excluded.event_type == "EXCLUDED" and excluded.response_id == outcome.response_id
    assert excluded.outcome_id == outcome.id and excluded.receipt_seq == 1
    assert excluded.data["observation"]["valid"] is False
    assert excluded.data["observation"]["score"] == outcome.score
    assert session.get(QuizItem, UUID(int=7004)).invalidation_reason == "WITHDRAWN"
    assert session.execute(text("SELECT count(*) FROM learning_events")).scalar_one() == (
        3 if SOURCE_ADVANCED else 2)
    replay = session.scalar(select(LearningReplayJob).where(
        LearningReplayJob.status == "SUCCEEDED"))
    assert replay.status == "SUCCEEDED" and replay.target_source_version == 1
    assert replay.execution_token is replay.lease_expires_at is None
    assert replay.next_run_at > replay.created_at
    assert replay.recovery_epoch is replay.recovery_previous_status is None
    pending = session.scalar(select(LearningReplayJob).where(LearningReplayJob.status == "RUNNING"))
    assert pending.id != replay.id and pending.target_source_version == 2
    assert pending.execution_token == UUID(int=8002) and pending.lease_expires_at is not None
    assert pending.next_run_at > pending.created_at
    assert pending.recovery_epoch is pending.recovery_previous_status is None
    assert session.execute(text("SELECT count(*) FROM learning_replay_jobs")).scalar_one() == 2
    assert stored.claims[0].claim_snapshot == job.input_snapshot["slots"][0]["claims"][0]["claim"]
    try:
        require_import_token(session, "pla_import_" + "R" * 43, "knowledge")
    except AuthError as error:
        assert SOURCE_ADVANCED and error.status == 401
    else:
        assert not SOURCE_ADVANCED
    result = claim_eligibility(session, scope_key="knowledge",
        claim_id="claim:demo:ready-only", objective="RECALL")
    assert result["eligible"] == (not SOURCE_ADVANCED)
    if SOURCE_ADVANCED:
        assert "NOT_VERIFIED" in result["reasons"]
    assert session.execute(text("SELECT count(*) FROM knowledge_imports")).scalar_one() == (
        5 if SOURCE_ADVANCED else 4)
    assert session.execute(text("SELECT count(*) FROM knowledge_import_tokens")).scalar_one() == 2
database.engine.dispose()
"""

ADVANCE_SOURCE = """
import runpy
import sys
from hashlib import sha256
from sqlalchemy import select
from sqlalchemy.orm import Session
from personal_learning_app.db import Database
from personal_learning_app.import_auth import revoke_import_token
from personal_learning_app.knowledge import parse_export
from personal_learning_app.knowledge_imports import start_import, finish_import
from personal_learning_app.knowledge_models import KnowledgeImportToken
from personal_learning_app.settings import Settings
settings = Settings()
assert settings.app_env == "test" and settings.postgres_db.startswith("pla_test_")
database = Database(settings)
sys.path[:0] = ["tests", "tests/integration"]
helpers = runpy.run_path("tests/integration/test_knowledge_recovery.py")
with Session(database.engine) as session:
    identifier = session.scalar(select(KnowledgeImportToken.id).where(
        KnowledgeImportToken.token_hash == sha256(helpers["SECRET"].encode()).digest()))
assert revoke_import_token(database.engine, identifier)
value = helpers["document"](43)
value["concepts"][0]["learning_objectives"].append("UNDERSTAND")
value["claims"][0]["verification"].update(revision=2, status="CONTRADICTED",
    record_id="verification:demo:ready-only:2")
with Session(database.engine) as session, session.begin():
    ticket = start_import(session, "knowledge-r43")
validated = parse_export(*helpers["encoded_export"](value), scope=ticket.scope,
    manifest_id=ticket.manifest_id, now=ticket.started_at)
with Session(database.engine) as session, session.begin():
    assert finish_import(session, ticket, validated).outcome == "APPLIED"
database.engine.dispose()
"""

PREPARE = """
import runpy
import sys
from sqlalchemy.orm import Session
from personal_learning_app.auth import AuthError
from personal_learning_app.import_auth import require_import_token
from personal_learning_app.settings import Settings
from personal_learning_app.db import Database
settings = Settings()
assert settings.app_env == "test" and settings.postgres_db.startswith("pla_test_")
database = Database(settings)
sys.path[:0] = ["tests", "tests/integration"]
helpers = runpy.run_path("tests/integration/test_knowledge_recovery.py")
terminal = runpy.run_path("tests/integration/test_admin_cli.py")["run_terminal"]
before = helpers["database_state"](database.engine)
assert {row["status"] for row in before["learning_replay_jobs"]} == {"SUCCEEDED", "RUNNING"}
command = [sys.executable, "-m", "personal_learning_app.recovery"]
for _ in range(2):
    status, transcript = terminal(["prepare-restore"],
        [("RESTORE를 입력하세요: ", "RESTORE"), ("YYYY-MM) > ", BACKUP_MONTH)], command=command)
    assert status == 0 and "복원 준비 완료" in transcript
    after = helpers["database_state"](database.engine)
    helpers["assert_prepared_preserves_data"](before, after, backup_month=BACKUP_MONTH)
    for original in before["learning_replay_jobs"]:
        restored = next(row for row in after["learning_replay_jobs"] if row["id"] == original["id"])
        if original["status"] == "SUCCEEDED":
            assert restored == original
        else:
            assert restored["status"] == "BLOCKED_BY_RECOVERY"
            assert restored["recovery_previous_status"] == "RUNNING"
            assert restored["target_source_version"] == original["target_source_version"] == 2
            assert restored["next_run_at"] == original["next_run_at"]
            assert restored["execution_token"] is restored["lease_expires_at"] is None
with Session(database.engine) as session, session.begin():
    try:
        require_import_token(session, helpers["SECRET"], "knowledge")
    except AuthError as error:
        assert error.status == 401
    else:
        raise AssertionError("Restored token must be revoked")
database.engine.dispose()
"""

RESYNC = """
import runpy
import sys
import tempfile
from uuid import UUID
from pathlib import Path
from sqlalchemy import select
from sqlalchemy.orm import Session
from personal_learning_app.db import Database
from personal_learning_app.import_auth import issue_import_token, require_import_token
from personal_learning_app.knowledge import parse_export
from personal_learning_app.knowledge_eligibility import claim_eligibility
from personal_learning_app.knowledge_imports import start_import, finish_import
from personal_learning_app.knowledge_models import KnowledgeScope
from personal_learning_app.learning_models import GradingJob, LearningControl, QuizGenerationJob
from personal_learning_app.quiz_storage import QuizStorageError, register_today_generation
from personal_learning_app.settings import Settings
settings = Settings()
assert settings.app_env == "test" and settings.postgres_db.startswith("pla_test_")
database = Database(settings)
sys.path[:0] = ["tests", "tests/integration"]
helpers = runpy.run_path("tests/integration/test_knowledge_recovery.py")
with Session(database.engine) as session:
    epoch = session.get(LearningControl, 1).recovery_epoch
    job = session.get(QuizGenerationJob, UUID(int=5002))
    snapshot, backoff = job.input_snapshot, job.next_run_at
    grading = session.get(GradingJob, UUID(int=6007))
    assert grading.status == "BLOCKED_BY_RECOVERY" and grading.recovery_previous_status == "RUNNING"
    assert grading.execution_token is grading.lease_expires_at is None
    assert grading.recovery_epoch == epoch
artifacts_before = helpers["database_state"](database.engine)
with tempfile.TemporaryDirectory() as directory:
    path = Path(directory) / "replacement.token"
    issue_import_token(database.engine, ["knowledge"], path)
    token = path.read_text().strip()
    for revision in (42, 44):
        with Session(database.engine) as session, session.begin():
            require_import_token(session, token, "knowledge")
            ticket = start_import(session, f"knowledge-r{revision}")
        value = helpers["document"](revision)
        value["concepts"][0]["learning_objectives"].append("UNDERSTAND")
        if revision == 44:
            value["claims"][0]["verification"].update(revision=2, status="CONTRADICTED",
                record_id="verification:demo:ready-only:2")
        validated = parse_export(*helpers["encoded_export"](value),
            scope=ticket.scope, manifest_id=ticket.manifest_id, now=ticket.started_at)
        with Session(database.engine) as session, session.begin():
            require_import_token(session, token, "knowledge")
            result = finish_import(session, ticket, validated)
            assert result.outcome == ("NOOP" if revision == 42 else "APPLIED")
            assert result.sync_state == ("BLOCKED" if revision == 42 else "READY")
            scope = session.get(KnowledgeScope, "knowledge")
            assert scope.requires_new_revision == (revision == 42)
    with Session(database.engine) as session:
        result = claim_eligibility(session, scope_key="knowledge",
            claim_id=helpers["CLAIM"], objective="RECALL")
        assert not result["eligible"] and "NOT_VERIFIED" in result["reasons"]
        assert all(row.sync_state == "BLOCKED" and row.requires_new_revision
            for row in session.scalars(select(KnowledgeScope)
                .where(KnowledgeScope.scope_key != "knowledge")))
        control = session.get(LearningControl, 1)
        assert control.recovery_required and control.projection_rebuild_required
        assert control.recovery_epoch == epoch
        assert control.source_version == 3 and control.published_source_version == 1
        grading = session.get(GradingJob, UUID(int=6007))
        assert grading.status == "CANCELLED" and grading.recovery_previous_status is None
        assert grading.execution_token is grading.lease_expires_at is None
        assert grading.recovery_epoch == epoch
        job = session.get(QuizGenerationJob, UUID(int=5002))
        assert job.status == "BLOCKED_BY_RECOVERY" and job.recovery_previous_status == "RUNNING"
        assert job.execution_token is job.lease_expires_at is job.recovery_approved_at is None
        assert job.input_snapshot == snapshot and job.next_run_at == backoff
    with Session(database.engine) as session, session.begin():
        try:
            register_today_generation(session, None)
        except QuizStorageError as error:
            assert error.code == "RECOVERY_REQUIRED"
        else:
            raise AssertionError("FULL import must not resume generation")
    artifacts_after = helpers["database_state"](database.engine)
    for name in ("quiz_slots", "quiz_item_claims", "responses", "grading_attempts"):
        assert artifacts_after[name] == artifacts_before[name]
    for original in artifacts_before["quiz_items"]:
        current = next(row for row in artifacts_after["quiz_items"] if row["id"] == original["id"])
        if original["invalidated_at"] is not None:
            assert current == original
        else:
            assert current["invalidated_at"] is not None
            assert current["invalidation_reason"] == "VERIFICATION_WITHDRAWN"
            assert current == original | {"invalidated_at": current["invalidated_at"],
                "invalidation_reason": current["invalidation_reason"]}
    for original in artifacts_before["grading_jobs"]:
        current = next(
            row for row in artifacts_after["grading_jobs"] if row["id"] == original["id"])
        assert current == original | {"status": "CANCELLED", "recovery_previous_status": None}
    for name in ("grading_outcomes", "learning_events"):
        assert all(row in artifacts_after[name] for row in artifacts_before[name])
    outcomes = [row for row in artifacts_after["grading_outcomes"]
        if row not in artifacts_before["grading_outcomes"]]
    assert len(outcomes) == 1 and outcomes[0]["response_id"] == UUID(int=6005)
    assert outcomes[0]["status"] == "INVALIDATED" and outcomes[0]["score"] is None
    events = [row for row in artifacts_after["learning_events"]
        if row not in artifacts_before["learning_events"]]
    assert len(events) == 1 and events[0]["response_id"] == UUID(int=6005)
    assert events[0]["event_type"] == "EXCLUDED" and events[0]["source_version"] == 3
    assert events[0]["outcome_id"] == outcomes[0]["id"]
    assert artifacts_after["learning_replay_jobs"] == artifacts_before["learning_replay_jobs"]
    assert artifacts_after["learning_unit_states"] == artifacts_before["learning_unit_states"]
    assert artifacts_after["recipe_states"] == artifacts_before["recipe_states"]
    for name in ("generation_requests", "generation_request_slots", "generation_attempts"):
        assert artifacts_after[name] == artifacts_before[name]
database.engine.dispose()
"""

RESET = """
import runpy
from sqlalchemy import text
from personal_learning_app.auth import PASSWORD_HASH, session_status
from personal_learning_app.settings import Settings
from personal_learning_app.db import Database
settings = Settings()
assert settings.app_env == "test" and settings.postgres_db.startswith("pla_test_")
helpers = runpy.run_path("tests/integration/test_admin_cli.py")
replacement = "recovery-test-replacement-password"
status, transcript = helpers["run_terminal"](
    ["reset-password"],
    [("RESET을 입력하세요: ", "RESET")] + helpers["password_answers"](replacement),
)
assert status == 0 and "모든 세션을 무효화" in transcript
assert replacement not in transcript
database = Database(settings)
with database.engine.connect() as connection:
    assert connection.execute(text("SELECT count(*) FROM admin_sessions")).scalar_one() == 0
    credential = connection.execute(text(
        "SELECT password_hash, credential_version FROM admin_credentials"
    )).one()
    assert credential.credential_version == 2
    assert PASSWORD_HASH.verify(replacement, credential.password_hash)
    assert connection.execute(text("SELECT attempt_count FROM auth_login_limits")).scalar_one() == 5
    value = connection.execute(text("SELECT value FROM recovery_sentinel WHERE id=1")).scalar_one()
    assert value == {"note": "복원 확인"}
assert not session_status(database.engine, TOKEN)["authenticated"]
database.engine.dispose()
"""


RESUME = """
import runpy
import subprocess
import sys
from uuid import UUID
from sqlalchemy import text
from personal_learning_app.db import Database
from personal_learning_app.settings import Settings
settings = Settings()
assert settings.app_env == "test" and settings.postgres_db.startswith("pla_test_")
database = Database(settings)
sys.path[:0] = ["tests", "tests/integration"]
helpers = runpy.run_path("tests/integration/test_knowledge_recovery.py")
terminal = runpy.run_path("tests/integration/test_admin_cli.py")["run_terminal"]
command = [sys.executable, "-m", "personal_learning_app.recovery"]
before = helpers["database_state"](database.engine)
result = subprocess.run(command + ["resume-jobs", "--dry-run"], capture_output=True, text=True)
assert result.returncode == 0 and "복구 epoch:" in result.stdout
costs = subprocess.run(command + ["reconcile-costs", "--dry-run"], capture_output=True, text=True)
assert costs.returncode == 0 and "복원 비용 확인 필요 True" in costs.stdout
assert str(before["learning_control"][0]["recovery_epoch"]) in costs.stdout
assert str(UUID(int=9004)) in costs.stdout
assert helpers["database_state"](database.engine) == before
status, transcript = terminal(
    ["resume-jobs"], [("RESUME를 입력하세요: ", "RESUME")], command=command)
assert status == 0 and "복구 계획 적용 완료" in transcript
after = helpers["database_state"](database.engine)
assert not after["learning_control"][0]["recovery_required"]
assert after["learning_control"][0]["projection_rebuild_required"]
for name in ("responses", "grading_outcomes", "grading_attempts", "generation_requests",
             "generation_request_slots", "generation_attempts", "learning_events",
             "learning_unit_states", "recipe_states"):
    assert after[name] == before[name]
generation = next(row for row in after["quiz_generation_jobs"] if row["id"] == UUID(int=5002))
if generation["status"] == "EXPIRED":
    # 덤프와 재개 사이에 학습일이 바뀌면 기존 작업을 승인하지 않고 마감합니다.
    daily = next(row for row in after["daily_sessions"] if row["id"] == generation["session_id"])
    with database.engine.connect() as connection:
        assert daily["deadline_at"] <= connection.scalar(text("SELECT clock_timestamp()"))
    assert daily["closed_reason"] == "GENERATION_EXPIRED"
    assert generation["recovery_approved_at"] is None
else:
    assert generation["recovery_approved_at"] is not None
assert len(after["learning_replay_jobs"]) == len(before["learning_replay_jobs"]) + 1
status, _ = terminal(["resume-jobs"], [("RESUME를 입력하세요: ", "RESUME")], command=command)
assert status == 0 and helpers["database_state"](database.engine) == after
# 저장된 예약 시각 이후를 모사하되 원장의 backoff 자체는 변경하지 않습니다.
from sqlalchemy import select
from sqlalchemy.orm import Session
from personal_learning_app import (
    learning_replay_input, learning_replay_publication, learning_replay_storage,
)
from personal_learning_app.learning_models import LearningReplayJob
from personal_learning_app.learning_replay_publication import (
    calculate_learning_replay, publish_learning_replay,
)
from personal_learning_app.learning_replay_storage import claim_learning_replay
with Session(database.engine) as session:
    job = session.scalar(select(LearningReplayJob).where(LearningReplayJob.status == "QUEUED"))
    due = job.next_run_at
for module in (learning_replay_input, learning_replay_publication, learning_replay_storage):
    module._now = lambda session: due
with Session(database.engine) as session, session.begin():
    claim = claim_learning_replay(session, job.id)
assert claim is not None
calculation = calculate_learning_replay(database.engine, claim)
with Session(database.engine) as session, session.begin():
    publish_learning_replay(session, calculation)
verified = helpers["database_state"](database.engine)
assert not verified["learning_control"][0]["projection_rebuild_required"]
assert verified["learning_control"][0]["published_source_version"] == 3
assert not verified["learning_unit_states"] and not verified["recipe_states"]
for name in ("responses", "grading_outcomes", "grading_attempts", "generation_requests",
             "generation_request_slots", "generation_attempts", "learning_events", "quiz_items"):
    assert verified[name] == after[name]
published_job = next(row for row in verified["learning_replay_jobs"] if row["id"] == job.id)
assert published_job["status"] == "SUCCEEDED"
from test_operational_recovery import history_digest, verify_cost_recovery
verify_cost_recovery(database.engine)
with database.engine.connect() as connection:
    saved = connection.scalar(text("SELECT digest FROM recovery_sentinel WHERE id=1"))
assert saved == history_digest(database.engine)
database.engine.dispose()
"""


def python_probe(command: list[str], source: str, *, running: bool) -> None:
    arguments = ["exec", "-T", "app"] if running else ["run", "--rm", "--no-deps", "-T", "app"]
    with tempfile.TemporaryFile() as stream:
        stream.write(source.encode())
        stream.seek(0)
        recovery.run(command + arguments + ["python", "-"], stdin=stream)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", required=True)
    args = parser.parse_args()
    if not args.project.startswith("pla-test-runtime-"):
        parser.error("check-runtime.sh가 만든 격리 프로젝트만 검증할 수 있습니다.")
    env_file = ROOT / ".env.test"
    command = recovery.compose(env_file, args.project) + ["-f", str(ROOT / "compose.test.yaml")]
    config = json.loads(
        recovery.run(command + ["config", "--format", "json"], stdout=subprocess.PIPE).stdout
    )
    app = config["services"]["app"]
    assert app["environment"]["APP_ENV"] == "test"
    assert app["environment"]["POSTGRES_DB"].startswith("pla_test_")
    assert not config["services"]["db"].get("ports")
    assert app["ports"][0]["host_ip"] == "127.0.0.1"
    origin = app["environment"]["APP_ORIGIN"]
    assert origin == "http://localhost:18081"
    opener = urllib.request.build_opener(
        urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar())
    )

    def request(path, body=None):
        headers = {"Origin": origin, "Content-Type": "application/json"}
        data = None if body is None else json.dumps(body).encode()
        try:
            with opener.open(
                urllib.request.Request(origin + path, data=data, headers=headers), timeout=10
            ) as response:
                return response.status, json.load(response)
        except urllib.error.HTTPError as error:
            return error.code, json.load(error)

    restored = []
    archive = None

    def isolated_restore(path):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            try:
                return recovery.restore(env_file, path)
            finally:
                if output.getvalue():
                    project = output.getvalue().splitlines()[0].split()[-1]
                    assert project.startswith("pla-restore-")
                    restored.append(project)

    try:
        python_probe(command, SEED, running=True)
        status, session = request("/api/v1/auth/login", {"password": PASSWORD})
        assert status == 200 and session["authenticated"]
        jar = next(
            handler.cookiejar
            for handler in opener.handlers
            if isinstance(handler, urllib.request.HTTPCookieProcessor)
        )
        token = next(cookie.value for cookie in jar if cookie.name == "pla_session")
        for _ in range(4):
            assert request("/api/v1/auth/login", {"password": "incorrect-test-password"})[0] == 401
        assert request("/api/v1/auth/login", {"password": PASSWORD})[0] == 429
        prefix = (
            "TOKEN = "
            + repr(token)
            + "\nEXPECTED_SESSION = "
            + repr(session)
            + "\nSOURCE_ADVANCED = False\n"
        )
        original_ids = recovery.run(command + ["ps", "--quiet"], stdout=subprocess.PIPE).stdout
        recovery.run(
            command
            + ["up", "-d", "--force-recreate", "--wait", "--wait-timeout", "60", "db", "app"]
        )
        assert (
            recovery.run(command + ["ps", "--quiet"], stdout=subprocess.PIPE).stdout != original_ids
        )
        assert request("/api/v1/auth/session") == (200, session)
        assert request("/api/v1/auth/login", {"password": PASSWORD})[0] == 429
        python_probe(command, prefix + VERIFY, running=True)
        print(
            "PASS: container recreation preserves data, session expiry and login limit", flush=True
        )

        recovery.run(command + ["stop", "app"])
        assert not recovery.run(command + ["ps", "--quiet", "app"], stdout=subprocess.PIPE).stdout
        archive = recovery.backup(env_file, args.project)
        recovery.run(command + ["up", "-d", "--wait", "--wait-timeout", "60", "app"])
        assert request("/api/v1/auth/session") == (200, session)
        print("PASS: app stop, pre-update backup and restart preserve login", flush=True)
        python_probe(command, ADVANCE_SOURCE, running=True)
        source_prefix = prefix + "SOURCE_ADVANCED = True\n"
        python_probe(command, source_prefix + VERIFY, running=True)
        project = isolated_restore(archive)
        target = recovery.compose(env_file, project) + ["-f", str(ROOT / "compose.test.yaml")]
        assert not recovery.run(target + ["ps", "--quiet", "app"], stdout=subprocess.PIPE).stdout
        recovery.run(target + ["build", "app"])
        recovery.run(target + ["run", "--rm", "--no-deps", "app", "alembic", "upgrade", "head"])
        python_probe(target, prefix + VERIFY, running=False)
        # 백업 파일명은 UTC, 복구 대조 시작 월은 서울 기준입니다.
        stamp = datetime.strptime(archive.name.split("-")[0], "%Y%m%dT%H%M%SZ")
        month = (stamp + timedelta(hours=9)).strftime("%Y-%m")
        python_probe(target, f"BACKUP_MONTH = {month!r}\n" + PREPARE, running=False)
        python_probe(target, prefix + RESET, running=False)
        python_probe(target, RESYNC, running=False)
        assert request("/api/v1/auth/session") == (200, session)
        python_probe(command, source_prefix + VERIFY, running=True)
        python_probe(target, RESUME, running=False)
        python_probe(command, source_prefix + VERIFY, running=True)
        print(
            "PASS: recovery dry-run is read-only; TTY resume preserves history and attempts; "
            "repeated resume creates no duplicate replay; restored projection is rebuilt; "
            "correction history and study approvals preserved; unsettled costs remain blocked "
            "until separate TTY reconciliation; knowledge and tokens restored in isolation; "
            "TTY preparation blocks scopes, "
            "revokes restored tokens and preserves history; "
            "TTY reset revokes restored sessions; only fresh FULL resumes a scope "
            "and withdrawn Claim remains ineligible",
            flush=True,
        )

        # 헤더는 맞지만 중간이 잘린 백업도 복원 성공으로 처리하지 않습니다.
        with tempfile.NamedTemporaryFile(
            dir=recovery.BACKUP_DIR, prefix=".corrupt-test-"
        ) as corrupt:
            content = archive.read_bytes()
            corrupt.write(content[:-32])
            corrupt.flush()
            try:
                isolated_restore(Path(corrupt.name))
            except subprocess.CalledProcessError:
                failed_project = restored[-1]
            else:
                raise AssertionError("Truncated archive must not restore successfully")
            failed = recovery.compose(env_file, failed_project)
            assert not recovery.run(failed + ["ps", "--quiet"], stdout=subprocess.PIPE).stdout
            recovery.run(failed + ["up", "-d", "--wait", "--wait-timeout", "60", "db"])
            with tempfile.TemporaryFile() as sql:
                sql.write(
                    b"SELECT count(*) FROM information_schema.tables WHERE table_schema='public';\n"
                )
                sql.seek(0)
                result = recovery.run(
                    failed
                    + [
                        "exec",
                        "-T",
                        "db",
                        "sh",
                        "-ec",
                        'exec psql -X --no-password -U "$APP_DB_USER" -d "$POSTGRES_DB" '
                        "-v ON_ERROR_STOP=1 -At",
                    ],
                    stdin=sql,
                    stdout=subprocess.PIPE,
                )
            assert result.stdout.strip() == b"0", "Failed restore must roll back all tables"
        assert request("/api/v1/auth/session") == (200, session)
        print("PASS: truncated restore rolls back; source DB remains accessible", flush=True)
    finally:
        try:
            errors = []
            for project in restored:
                try:
                    recovery.run(
                        recovery.compose(env_file, project)
                        + ["down", "--volumes", "--remove-orphans"]
                    )
                except (OSError, subprocess.SubprocessError) as error:
                    errors.append(error)
            if errors:
                raise RuntimeError("격리 복원 테스트 리소스 정리에 실패했습니다.") from errors[0]
        finally:
            if archive is not None:
                archive.unlink()


if __name__ == "__main__":
    main()
