import subprocess
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier, Event
from time import monotonic, sleep
from uuid import uuid4

import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import delete, insert, inspect, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from test_knowledge_storage import DEFAULT_SCOPE, apply, document_for, register

from personal_learning_app import learning_storage
from personal_learning_app.auth import AdminCredential, initialize_admin
from personal_learning_app.knowledge_imports import update_scope
from personal_learning_app.knowledge_models import KnowledgeConcept, KnowledgeScope
from personal_learning_app.learning import LearningUnitKey, RecipeKey
from personal_learning_app.learning_models import Base, GenerationRecipe, LearningUnit
from personal_learning_app.learning_storage import (
    ensure_generation_recipe,
    ensure_learning_unit,
    get_generation_recipe,
    get_learning_unit,
)

pytestmark = pytest.mark.integration
UNIT = LearningUnitKey(vault_id="vault:demo", concept_id="concept:demo:ready", objective="RECALL")
RECIPE = RecipeKey(
    prior_version="recipe-prior-v1",
    format="MCQ",
    objective="RECALL",
    reasoning_depth=1,
    context_complexity=1,
)


@pytest.fixture
def catalog(migrated_engine):
    register(migrated_engine)
    apply(migrated_engine, document_for())
    return migrated_engine


def identities(engine):
    with engine.connect() as connection:
        return {
            model.__tablename__: list(
                connection.execute(select(model.__table__).order_by(model.id)).mappings()
            )
            for model in (LearningUnit, GenerationRecipe)
        }


def test_upgrade_and_downgrade_preserve_existing_knowledge_and_auth(
    database_engine, migration_command, monkeypatch
):
    subprocess.run(migration_command[:-1] + ["0005_import_tokens"], check=True, capture_output=True)
    initialize_admin(database_engine, "test-only-learning-migration-password")
    register(database_engine)
    # 이전 스키마의 지식 fixture에는 아직 없는 문항/학습 효과 연동을 실행하지 않습니다.
    with monkeypatch.context() as patch:
        patch.setattr(
            "personal_learning_app.quiz_invalidation.invalidate_import_items", lambda *a, **k: None
        )
        original = apply(database_engine, document_for())
    with Session(database_engine) as session:
        password_hash = session.get(AdminCredential, 1).password_hash
    for _ in range(2):
        subprocess.run(migration_command, check=True, capture_output=True)
    with database_engine.connect() as connection:
        assert compare_metadata(MigrationContext.configure(connection), Base.metadata) == []
    assert identities(database_engine) == {"learning_units": [], "generation_recipes": []}
    subprocess.run(
        migration_command[:-2] + ["downgrade", "0005_import_tokens"],
        check=True,
        capture_output=True,
    )
    assert not {"learning_units", "generation_recipes"} & set(
        inspect(database_engine).get_table_names()
    )
    subprocess.run(migration_command, check=True, capture_output=True)
    with Session(database_engine) as session:
        assert session.get(AdminCredential, 1).password_hash == password_hash
        assert session.get(KnowledgeScope, "knowledge").current_import_id == original.import_id
        assert session.get(KnowledgeConcept, (UNIT.vault_id, UNIT.concept_id)).active
    assert identities(database_engine) == {"learning_units": [], "generation_recipes": []}


def test_partial_migration_failure_rolls_back_ddl_and_revision(database_engine, migration_command):
    subprocess.run(migration_command[:-1] + ["0005_import_tokens"], check=True, capture_output=True)
    with database_engine.begin() as connection:
        connection.execute(text("CREATE TABLE generation_recipes (marker integer)"))
        connection.execute(text("INSERT INTO generation_recipes VALUES (7)"))
    failed = subprocess.run(migration_command, capture_output=True)
    assert failed.returncode != 0
    with database_engine.connect() as connection:
        assert "learning_units" not in inspect(connection).get_table_names()
        assert connection.execute(text("SELECT marker FROM generation_recipes")).scalar_one() == 7
        assert (
            connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
            == "0005_import_tokens"
        )
    with database_engine.begin() as connection:
        connection.execute(text("DROP TABLE generation_recipes"))
    subprocess.run(migration_command, check=True, capture_output=True)
    assert identities(database_engine) == {"learning_units": [], "generation_recipes": []}


def test_registration_is_idempotent_and_lookup_does_not_autoflush_or_initialize(catalog):
    assert identities(catalog) == {"learning_units": [], "generation_recipes": []}
    with Session(catalog) as session:
        session.add(GenerationRecipe(id=uuid4(), prior_version="invalid"))
        assert get_learning_unit(session, UNIT) is None
        assert get_generation_recipe(session, RECIPE) is None
        assert len(session.new) == 1
    with Session(catalog) as session, session.begin():
        unit = ensure_learning_unit(session, UNIT)
        recipe = ensure_generation_recipe(session, RECIPE)
        assert ensure_learning_unit(session, UNIT) is unit
        assert ensure_generation_recipe(session, RECIPE) is recipe
        unit_id, recipe_id = unit.id, recipe.id
        assert unit.created_at.utcoffset() == recipe.created_at.utcoffset() == timedelta(0)
    before = identities(catalog)
    catalog.dispose()
    with Session(catalog) as session, session.begin():
        assert ensure_learning_unit(session, UNIT).id == unit_id
        assert ensure_generation_recipe(session, RECIPE).id == recipe_id
    with Session(catalog) as session:
        assert get_learning_unit(session, UNIT).id == unit_id
        assert get_generation_recipe(session, RECIPE).id == recipe_id
        assert get_learning_unit(session, UNIT.model_copy(update={"objective": "ANALYZE"})) is None
        assert (
            get_generation_recipe(session, RECIPE.model_copy(update={"reasoning_depth": 4})) is None
        )
    assert identities(catalog) == before


def test_objectives_and_vaults_have_distinct_unit_ids(catalog):
    other = DEFAULT_SCOPE.model_copy(update={"scope_key": "other", "vault_id": "vault:other"})
    register(catalog, other)
    apply(catalog, document_for(other))
    keys = [
        UNIT,
        UNIT.model_copy(update={"objective": "UNDERSTAND"}),
        UNIT.model_copy(update={"vault_id": "vault:other"}),
    ]
    with Session(catalog) as session, session.begin():
        records = [ensure_learning_unit(session, key) for key in keys]
        assert len({row.id for row in records}) == 3
        assert [get_learning_unit(session, key).id for key in keys] == [row.id for row in records]


def test_each_recipe_dimension_is_part_of_identity(migrated_engine):
    keys = [RECIPE] + [
        RECIPE.model_copy(update=change)
        for change in (
            {"format": "SUBJECTIVE"},
            {"objective": "UNDERSTAND"},
            {"reasoning_depth": 2},
            {"context_complexity": 2},
        )
    ]
    with Session(migrated_engine) as session, session.begin():
        records = [ensure_generation_recipe(session, key) for key in keys]
        assert len({row.id for row in records}) == len(keys)
        assert [get_generation_recipe(session, key).id for key in keys] == [
            row.id for row in records
        ]


@pytest.mark.parametrize(
    "changes",
    [
        {"prior_version": "recipe-prior-future"},
        {"format": "OTHER"},
        {"objective": "OTHER"},
        {"reasoning_depth": 0},
        {"reasoning_depth": 5},
        {"context_complexity": 0},
        {"context_complexity": 5},
        {"objective": None},
    ],
)
def test_database_rejects_invalid_recipe_fields(migrated_engine, changes):
    with pytest.raises(IntegrityError), migrated_engine.begin() as connection:
        connection.execute(
            insert(GenerationRecipe).values(id=uuid4(), **(RECIPE.model_dump() | changes))
        )
    assert identities(migrated_engine) == {"learning_units": [], "generation_recipes": []}


@pytest.mark.parametrize("objective", ["OTHER", None])
def test_database_rejects_invalid_unit_objective(catalog, objective):
    with pytest.raises(IntegrityError), catalog.begin() as connection:
        connection.execute(
            insert(LearningUnit).values(
                id=uuid4(), **(UNIT.model_dump() | {"objective": objective})
            )
        )


@pytest.mark.parametrize(
    "changes",
    [{"vault_id": "vault:missing"}, {"vault_id": "vault:other"}, {"concept_id": "concept:missing"}],
)
def test_unit_foreign_key_requires_the_concept_in_the_same_vault(catalog, changes):
    register(
        catalog, DEFAULT_SCOPE.model_copy(update={"scope_key": "other", "vault_id": "vault:other"})
    )
    with pytest.raises(IntegrityError), Session(catalog) as session, session.begin():
        ensure_learning_unit(session, UNIT.model_copy(update=changes))
    assert identities(catalog)["learning_units"] == []


@pytest.mark.parametrize("kind", ["unit", "recipe"])
def test_database_rejects_duplicate_natural_key(catalog, kind):
    with Session(catalog) as session, session.begin():
        ensure_learning_unit(session, UNIT)
        ensure_generation_recipe(session, RECIPE)
    before = identities(catalog)
    model, key = (LearningUnit, UNIT) if kind == "unit" else (GenerationRecipe, RECIPE)
    with pytest.raises(IntegrityError), catalog.begin() as connection:
        connection.execute(insert(model).values(id=uuid4(), **key.model_dump()))
    assert identities(catalog) == before


@pytest.mark.parametrize("kind", ["unit", "recipe"])
def test_unrelated_primary_key_conflict_is_not_silently_ignored(catalog, monkeypatch, kind):
    with Session(catalog) as session, session.begin():
        row = (
            ensure_learning_unit(session, UNIT)
            if kind == "unit"
            else ensure_generation_recipe(session, RECIPE)
        )
        identifier = row.id
    before = identities(catalog)
    monkeypatch.setattr(learning_storage, "uuid4", lambda: identifier)
    with pytest.raises(IntegrityError), Session(catalog) as session, session.begin():
        if kind == "unit":
            ensure_learning_unit(session, UNIT.model_copy(update={"objective": "UNDERSTAND"}))
        else:
            ensure_generation_recipe(session, RECIPE.model_copy(update={"reasoning_depth": 2}))
    assert identities(catalog) == before


@pytest.mark.parametrize("failure", ["application", "database"])
def test_caller_rollback_preserves_atomicity(catalog, failure):
    with pytest.raises(RuntimeError if failure == "application" else IntegrityError):
        with Session(catalog) as session, session.begin():
            ensure_learning_unit(session, UNIT)
            ensure_generation_recipe(session, RECIPE)
            if failure == "application":
                raise RuntimeError("test-only rollback")
            ensure_learning_unit(session, UNIT.model_copy(update={"concept_id": "concept:missing"}))
    assert identities(catalog) == {"learning_units": [], "generation_recipes": []}


def test_concurrent_registration_converges_on_one_unit_and_recipe(catalog):
    barrier = Barrier(2)

    def register_both():
        with Session(catalog) as session, session.begin():
            barrier.wait(timeout=5)
            unit = ensure_learning_unit(session, UNIT)
            recipe = ensure_generation_recipe(session, RECIPE)
            return unit.id, unit.created_at, recipe.id, recipe.created_at

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(lambda _: register_both(), range(2)))
    assert results[0] == results[1]
    assert all(len(rows) == 1 for rows in identities(catalog).values())


def test_waiting_registration_recovers_when_first_writer_rolls_back(catalog):
    entered = Event()
    with Session(catalog) as first:
        first.begin()
        abandoned = ensure_learning_unit(first, UNIT).id
        ensure_generation_recipe(first, RECIPE)

        def register_after():
            with Session(catalog) as session, session.begin():
                entered.set()
                return ensure_learning_unit(session, UNIT).id, ensure_generation_recipe(
                    session, RECIPE
                ).id

        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(register_after)
            try:
                assert entered.wait(timeout=5)
                deadline = monotonic() + 5
                waiting = False
                while monotonic() < deadline:
                    with catalog.connect() as connection:
                        waiting = connection.execute(
                            text(
                                "SELECT EXISTS (SELECT 1 FROM pg_stat_activity "
                                "WHERE datname=current_database() AND pid<>pg_backend_pid() "
                                "AND wait_event_type='Lock' "
                                "AND query LIKE '%INSERT INTO learning_units%')"
                            )
                        ).scalar_one()
                    if waiting:
                        break
                    assert not future.done()
                    sleep(0.02)
                assert waiting
            finally:
                first.rollback()
            unit_id, recipe_id = future.result(timeout=5)
    assert unit_id != abandoned
    with Session(catalog) as session:
        assert get_learning_unit(session, UNIT).id == unit_id
        assert get_generation_recipe(session, RECIPE).id == recipe_id


def test_import_deactivation_and_scope_transfer_keep_learning_identity(catalog):
    with Session(catalog) as session, session.begin():
        ensure_learning_unit(session, UNIT)
        ensure_generation_recipe(session, RECIPE)
    before = identities(catalog)
    value = document_for(revision=43)
    value["concepts"][0]["title"] = "가상 개념 제목 변경"
    apply(catalog, value)
    with Session(catalog) as session, session.begin():
        update_scope(session, "knowledge", expected_configuration_version=1, enabled=False)
    assert identities(catalog) == before
    with Session(catalog) as session, session.begin():
        update_scope(session, "knowledge", expected_configuration_version=2, enabled=True)
    apply(catalog, document_for(revision=44, empty=True))
    with Session(catalog) as session:
        assert not session.get(KnowledgeConcept, (UNIT.vault_id, UNIT.concept_id)).active
        assert get_learning_unit(session, UNIT).id == before["learning_units"][0]["id"]
    other = DEFAULT_SCOPE.model_copy(update={"scope_key": "other", "scope_id": "scope:demo:other"})
    register(catalog, other)
    apply(catalog, document_for(other))
    with Session(catalog) as session, session.begin():
        assert (
            session.get(KnowledgeConcept, (UNIT.vault_id, UNIT.concept_id)).owner_scope_key
            == "other"
        )
        ensure_learning_unit(session, UNIT)
        ensure_generation_recipe(session, RECIPE)
    assert identities(catalog) == before


def test_foreign_key_prevents_deleting_concept_with_learning_history(migrated_engine):
    with migrated_engine.begin() as connection:
        connection.execute(text("INSERT INTO knowledge_vaults VALUES ('vault:demo')"))
        connection.execute(
            insert(KnowledgeConcept).values(
                vault_id=UNIT.vault_id, concept_id=UNIT.concept_id, active=False
            )
        )
    with Session(migrated_engine) as session, session.begin():
        ensure_learning_unit(session, UNIT)
    with pytest.raises(IntegrityError), migrated_engine.begin() as connection:
        connection.execute(delete(KnowledgeConcept))
    assert len(identities(migrated_engine)["learning_units"]) == 1
