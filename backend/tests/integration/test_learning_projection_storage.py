import json
import subprocess
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from types import SimpleNamespace
from uuid import uuid4

import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import event, insert, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from test_knowledge_recovery import (
    assert_prepared_preserves_data,
    database_state,
    seed_restore_data,
)
from test_learning_event_storage import wait_for_control

from personal_learning_app.learning import LearningObservation, LearningProjection, replay_learning
from personal_learning_app.learning_models import (
    Base,
    LearningControl,
    LearningEvent,
    LearningUnit,
    LearningUnitState,
    RecipeState,
)
from personal_learning_app.learning_projection_storage import (
    get_learning_unit_state,
    get_recipe_state,
    replace_learning_projection,
)
from personal_learning_app.learning_storage import ensure_generation_recipe, ensure_learning_unit
from personal_learning_app.quiz_storage import QuizStorageError
from personal_learning_app.recovery import prepare_restore

pytestmark = pytest.mark.integration
TABLES = ("learning_unit_states", "recipe_states")


@pytest.fixture
def projected(migrated_engine):
    seed_restore_data(migrated_engine, include_outcomes=True, include_events=True)
    with Session(migrated_engine) as session:
        source = session.scalar(select(LearningEvent))
        observation = LearningObservation.model_validate_json(
            json.dumps(source.data["observation"])
        )
        return SimpleNamespace(
            engine=migrated_engine,
            result=replay_learning([observation]),
            observation=observation,
            unit_id=source.unit_id,
            recipe_id=source.recipe_id,
        )


def store(p, result=None, version=1):
    with Session(p.engine) as session, session.begin():
        replace_learning_projection(
            session, p.result if result is None else result, source_version=version
        )


def test_stores_exact_calculation_without_publishing_or_changing_original_history(projected):
    p = projected
    before = database_state(p.engine)
    store(p)
    after = database_state(p.engine)
    assert {k: v for k, v in after.items() if k not in TABLES} == {
        k: v for k, v in before.items() if k not in TABLES
    }
    unit = p.result.units[0]
    recipe = p.result.recipes[0]
    assert after[TABLES[0]] == [
        dict(
            unit_id=p.unit_id,
            source_version=1,
            algorithm_version="simple-learning-v1",
            **{key: getattr(unit, key) for key in unit.__dataclass_fields__ if key != "unit"},
        )
    ]
    assert after[TABLES[1]] == [
        dict(
            recipe_id=p.recipe_id,
            source_version=1,
            algorithm_version="simple-learning-v1",
            calibration_offset=recipe.calibration_offset,
            effective_answer_count=recipe.effective_answer_count,
        )
    ]
    assert unit.high_confidence_error_count == 1
    store(p)
    assert database_state(p.engine) == after
    p.engine.dispose()
    with Session(p.engine) as session:
        assert get_learning_unit_state(session, p.unit_id).theta == unit.theta
        assert (
            get_recipe_state(session, p.recipe_id).calibration_offset == recipe.calibration_offset
        )


def test_empty_replay_removes_all_old_effects_and_refreshes_loaded_identity_map(projected):
    p = projected
    store(p)
    before = database_state(p.engine)
    with Session(p.engine) as session, session.begin():
        assert get_learning_unit_state(session, p.unit_id) is not None
        assert get_recipe_state(session, p.recipe_id) is not None
        replace_learning_projection(session, LearningProjection((), ()), source_version=1)
        assert get_learning_unit_state(session, p.unit_id) is None
        assert get_recipe_state(session, p.recipe_id) is None
    assert database_state(p.engine) == before | {name: [] for name in TABLES}


def test_replacement_removes_only_no_longer_effective_units_and_recipes(projected):
    p = projected
    other = p.observation.model_copy(
        update=dict(
            response_id=uuid4(),
            receipt_seq=2,
            unit=p.observation.unit.model_copy(update={"objective": "UNDERSTAND"}),
            recipe=p.observation.recipe.model_copy(update={"objective": "UNDERSTAND"}),
        )
    )
    with Session(p.engine) as session, session.begin():
        ensure_learning_unit(session, other.unit)
        ensure_generation_recipe(session, other.recipe)
    store(p, replay_learning([p.observation, other]))
    before = database_state(p.engine)
    assert all(len(before[name]) == 2 for name in TABLES)
    store(p)
    after = database_state(p.engine)
    assert all(len(after[name]) == 1 for name in TABLES)
    assert after[TABLES[0]][0]["unit_id"] == p.unit_id
    assert after[TABLES[1]][0]["recipe_id"] == p.recipe_id
    assert {k: v for k, v in before.items() if k not in TABLES} == {
        k: v for k, v in after.items() if k not in TABLES
    }


def test_other_connection_sees_old_complete_projection_until_commit(projected):
    p = projected
    store(p)
    before = database_state(p.engine)
    seen = []

    def inspect(connection, cursor, statement, parameters, context, executemany):
        if statement.startswith("INSERT INTO recipe_states"):
            with p.engine.connect() as reader:
                for model in (LearningUnitState, RecipeState):
                    assert (
                        list(reader.execute(select(model)).mappings())
                        == before[model.__tablename__]
                    )
                seen.append(True)

    event.listen(p.engine, "before_cursor_execute", inspect)
    try:
        store(p, replay_learning([p.observation.model_copy(update={"score": 1})]))
    finally:
        event.remove(p.engine, "before_cursor_execute", inspect)
    assert seen == [True]
    after = database_state(p.engine)
    assert after[TABLES[0]][0]["correct_count"] == 1
    assert after[TABLES[1]][0]["calibration_offset"] < 0


@pytest.mark.parametrize("phase", ["delete_unit", "delete_recipe", "unit", "recipe", "commit"])
def test_full_replacement_failure_rolls_back_both_tables_and_preserves_history(projected, phase):
    p = projected
    store(p)
    before = database_state(p.engine)
    statements = {
        "delete_unit": "DELETE FROM learning_unit_states",
        "delete_recipe": "DELETE FROM recipe_states",
        "unit": "INSERT INTO learning_unit_states",
        "recipe": "INSERT INTO recipe_states",
    }

    def fail(connection, cursor, statement, parameters, context, executemany):
        if phase in statements and statement.startswith(statements[phase]):
            raise RuntimeError("injected projection failure")

    def fail_commit(connection):
        raise RuntimeError("injected projection failure")

    event.listen(p.engine, "before_cursor_execute", fail)
    if phase == "commit":
        event.listen(p.engine, "commit", fail_commit)
    try:
        with pytest.raises(RuntimeError, match="injected projection failure"):
            store(p)
    finally:
        event.remove(p.engine, "before_cursor_execute", fail)
        if phase == "commit":
            event.remove(p.engine, "commit", fail_commit)
    assert database_state(p.engine) == before


@pytest.mark.parametrize(
    "change", ["stale", "future", "not_pending", "missing_unit", "missing_recipe"]
)
def test_conflicting_version_or_missing_identity_preserves_existing_projection(projected, change):
    p = projected
    store(p)
    if change == "not_pending":
        with p.engine.begin() as connection:
            connection.execute(update(LearningControl).values(projection_rebuild_required=False))
    before = database_state(p.engine)
    value = p.result
    version = 0 if change == "stale" else 2 if change == "future" else 1
    if change == "stale":
        value = LearningProjection((), ())
    elif change == "missing_unit":
        state = value.units[0]
        value = replace(
            value,
            units=(replace(state, unit=state.unit.model_copy(update={"concept_id": "missing"})),),
        )
    elif change == "missing_recipe":
        state = value.recipes[0]
        value = replace(
            value,
            recipes=(
                replace(state, recipe=state.recipe.model_copy(update={"reasoning_depth": 4})),
            ),
        )
    with pytest.raises(QuizStorageError, match="LEARNING_STATE_CONFLICT|LEARNING_IDENTITY_MISSING"):
        store(p, value, version)
    assert database_state(p.engine) == before


def test_version_is_rechecked_after_actual_control_lock_wait(projected):
    p = projected
    store(p)
    with ThreadPoolExecutor(1) as pool:
        with p.engine.begin() as connection:
            connection.execute(update(LearningControl).values(source_version=2))
            future = pool.submit(store, p)
            wait_for_control(p.engine, future)
        with pytest.raises(QuizStorageError, match="LEARNING_STATE_CONFLICT"):
            future.result(timeout=10)
    after = database_state(p.engine)
    assert after[TABLES[0]][0]["source_version"] == 1
    assert after[TABLES[1]][0]["source_version"] == 1
    assert after["learning_control"][0]["source_version"] == 2


def test_lookup_does_not_autoflush_or_initialize_and_pending_changes_are_rejected(projected):
    p = projected
    before = database_state(p.engine)
    with Session(p.engine) as session, session.begin():
        pending = RecipeState(recipe_id=uuid4())
        session.add(pending)
        assert get_recipe_state(session, p.recipe_id) is None
        assert get_learning_unit_state(session, p.unit_id) is None
        assert pending in session.new
        with pytest.raises(QuizStorageError, match="PENDING_QUIZ_CHANGES"):
            replace_learning_projection(session, p.result, source_version=1)
        session.rollback()
    assert database_state(p.engine) == before
    store(p)
    with Session(p.engine) as session, session.begin():
        row = get_recipe_state(session, p.recipe_id)
        row.calibration_offset = 0.9
        with pytest.raises(QuizStorageError, match="PENDING_QUIZ_CHANGES"):
            replace_learning_projection(session, p.result, source_version=1)
        session.rollback()


def test_unflushed_identity_change_cannot_relabel_calculated_results(projected):
    p = projected
    before = database_state(p.engine)
    with Session(p.engine) as session, session.begin():
        session.get(LearningUnit, p.unit_id).objective = "UNDERSTAND"
        with pytest.raises(QuizStorageError, match="PENDING_QUIZ_CHANGES"):
            replace_learning_projection(session, p.result, source_version=1)
        session.rollback()
    assert database_state(p.engine) == before


@pytest.mark.parametrize(
    "model,change",
    [
        (LearningUnitState, {"unit_id": uuid4()}),
        (LearningUnitState, {"source_version": -1}),
        (LearningUnitState, {"algorithm_version": "unsupported"}),
        (LearningUnitState, {"theta": float("nan")}),
        (LearningUnitState, {"theta": float("inf")}),
        (LearningUnitState, {"uncertainty": -0.1}),
        (LearningUnitState, {"effective_answer_count": 0}),
        (LearningUnitState, {"correct_count": 1}),
        (LearningUnitState, {"partial_count": -1}),
        (LearningUnitState, {"high_confidence_error_count": 6}),
        (LearningUnitState, {"interval_days": 31}),
        (LearningUnitState, {"next_review_at": "2026-01-01T00:00:00Z"}),
        (RecipeState, {"recipe_id": uuid4()}),
        (RecipeState, {"source_version": -1}),
        (RecipeState, {"algorithm_version": "unsupported"}),
        (RecipeState, {"calibration_offset": float("nan")}),
        (RecipeState, {"calibration_offset": float("inf")}),
        (RecipeState, {"effective_answer_count": 0}),
    ],
)
def test_database_enforces_identity_version_and_calculation_bounds(projected, model, change):
    p = projected
    store(p)
    before = database_state(p.engine)
    with pytest.raises(IntegrityError), p.engine.begin() as connection:
        connection.execute(update(model).values(**change))
    assert database_state(p.engine) == before


def test_database_primary_key_prevents_duplicate_states(projected):
    p = projected
    store(p)
    before = database_state(p.engine)
    for model in (LearningUnitState, RecipeState):
        with pytest.raises(IntegrityError), p.engine.begin() as connection:
            connection.execute(insert(model).values(**before[model.__tablename__][0]))
    assert database_state(p.engine) == before


def test_restore_preserves_projection_as_untrusted_pending_data(projected):
    p = projected
    store(p)
    before = database_state(p.engine)
    prepare_restore(p.engine)
    after = database_state(p.engine)
    assert_prepared_preserves_data(before, after)
    assert after["learning_control"][0]["projection_rebuild_required"]
    assert after["learning_control"][0]["published_source_version"] == 0


def test_migration_preserves_history_without_seeding_or_marking_published(
    database_engine, migration_command
):
    subprocess.run(migration_command, check=True, capture_output=True)
    seed_restore_data(database_engine, include_outcomes=True, include_events=True)
    subprocess.run(
        migration_command[:-2] + ["downgrade", "0013_learning_replay"],
        check=True,
        capture_output=True,
    )
    before = database_state(database_engine, reflect=True)
    for _ in range(2):
        subprocess.run(migration_command, check=True, capture_output=True)
    expected = dict(before)
    expected["learning_replay_jobs"] = [
        row | dict(recovery_heads=None, closed_reason=None)
        for row in before["learning_replay_jobs"]
    ]
    assert database_state(database_engine) == expected | {
        name: [] for name in Base.metadata.tables.keys() - before.keys()
    }
    with database_engine.connect() as connection:
        assert compare_metadata(MigrationContext.configure(connection), Base.metadata) == []
    subprocess.run(
        migration_command[:-2] + ["downgrade", "0013_learning_replay"],
        check=True,
        capture_output=True,
    )
    assert database_state(database_engine, reflect=True) == before


def test_failed_migration_rolls_back_both_new_tables_and_revision(
    database_engine, migration_command
):
    subprocess.run(
        migration_command[:-1] + ["0013_learning_replay"], check=True, capture_output=True
    )
    with database_engine.begin() as connection:
        connection.execute(text("CREATE TABLE recipe_states (sentinel integer)"))
        connection.execute(text("INSERT INTO recipe_states VALUES (7)"))
    assert subprocess.run(migration_command, capture_output=True).returncode != 0
    with database_engine.connect() as connection:
        assert connection.scalar(text("SELECT to_regclass('public.learning_unit_states')")) is None
        assert (
            connection.scalar(text("SELECT version_num FROM alembic_version"))
            == "0013_learning_replay"
        )
        assert connection.scalar(text("SELECT sentinel FROM recipe_states")) == 7
