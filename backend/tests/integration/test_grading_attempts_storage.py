import subprocess
from uuid import UUID, uuid4

import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import delete, insert, select, text, update
from sqlalchemy.exc import IntegrityError
from test_knowledge_recovery import (
    assert_prepared_preserves_data,
    database_state,
    seed_restore_data,
)

from personal_learning_app.learning_models import Base, GradingAttempt
from personal_learning_app.recovery import prepare_restore

pytestmark = pytest.mark.integration


@pytest.fixture
def seeded(migrated_engine):
    seed_restore_data(migrated_engine, include_grading_attempts=True)
    return migrated_engine


@pytest.mark.parametrize(
    "values",
    [
        {"attempt_no": 4},
        {"attempt_no": 0},
        {"input_hash": "broken"},
        {"job_id": uuid4()},
        {"result": {}},
        {"finished_at": text("clock_timestamp()")},
        {"retry_after_seconds": 2},
        {"status": "UNKNOWN"},
        {"started_at": text("'infinity'::timestamptz")},
        {
            "status": "FAILED",
            "error_code": "INVALID_OUTPUT",
            "finished_at": text("clock_timestamp()"),
            "retry_not_before": text("clock_timestamp()+interval '5 seconds'"),
        },
    ],
)
def test_attempt_constraints_reject_invalid_call_records(seeded, values):
    engine = seeded
    before = database_state(engine)
    original = before["grading_attempts"][0]
    with pytest.raises(IntegrityError):
        with engine.begin() as connection:
            connection.execute(
                insert(GradingAttempt).values(
                    **(
                        original
                        | {
                            "id": uuid4(),
                            "attempt_no": 2,
                        }
                        | values
                    )
                )
            )
    assert database_state(engine) == before


def test_attempt_number_unique_and_history_cannot_be_deleted_or_rewritten(seeded):
    engine = seeded
    before = database_state(engine)
    original = before["grading_attempts"][0]
    for statement in (
        insert(GradingAttempt).values(**(original | {"id": uuid4()})),
        update(GradingAttempt).values(request_id=uuid4()),
        delete(GradingAttempt),
    ):
        with pytest.raises(IntegrityError):
            with engine.begin() as connection:
                connection.execute(statement)
    assert database_state(engine) == before


def test_restore_preserves_started_attempt_and_original_owner(seeded):
    before = database_state(seeded)
    result = prepare_restore(seeded)
    assert result["blocked_grading_jobs"] == 1
    after = database_state(seeded)
    assert_prepared_preserves_data(before, after)
    assert after["grading_attempts"] == before["grading_attempts"]
    assert after["grading_attempts"][0]["execution_token"] == UUID(int=6008)
    assert after["grading_jobs"][0]["execution_token"] is None


@pytest.mark.fresh_database
def test_migration_preserves_legacy_jobs_and_matches_metadata(database_engine, migration_command):
    subprocess.run(migration_command, check=True, capture_output=True)
    seed_restore_data(
        database_engine,
        include_outcomes=True,
        include_events=True,
        include_projection=True,
        include_generation_requests=True,
    )
    subprocess.run(
        migration_command[:-2] + ["downgrade", "0015_generation_requests"],
        check=True,
        capture_output=True,
    )
    before = database_state(database_engine, reflect=True)
    subprocess.run(migration_command, check=True, capture_output=True)
    after = database_state(database_engine)
    assert not after["grading_attempts"]
    expected = dict(before)
    expected["learning_replay_jobs"] = [
        row | dict(recovery_heads=None, closed_reason=None)
        for row in before["learning_replay_jobs"]
    ]
    assert all(after[name] == rows for name, rows in expected.items())
    with database_engine.connect() as connection:
        assert compare_metadata(MigrationContext.configure(connection), Base.metadata) == []
    subprocess.run(
        migration_command[:-2] + ["downgrade", "0015_generation_requests"],
        check=True,
        capture_output=True,
    )
    subprocess.run(migration_command, check=True, capture_output=True)
    assert database_state(database_engine) == after


@pytest.mark.fresh_database
def test_failed_migration_preserves_revision_and_rolls_back_trigger(
    database_engine, migration_command
):
    subprocess.run(
        migration_command[:-1] + ["0015_generation_requests"], check=True, capture_output=True
    )
    with database_engine.begin() as connection:
        connection.execute(text("CREATE TABLE grading_attempts (marker integer)"))
    result = subprocess.run(migration_command, capture_output=True)
    assert result.returncode != 0
    with database_engine.connect() as connection:
        assert (
            connection.scalar(text("SELECT version_num FROM alembic_version"))
            == "0015_generation_requests"
        )
        assert connection.scalar(text("SELECT to_regprocedure('guard_grading_attempt()')")) is None
        assert connection.scalar(select(text("count(*)")).select_from(text("grading_jobs"))) == 0
