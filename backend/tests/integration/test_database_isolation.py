import subprocess

import pytest
from database_support import DatabasePreparation
from sqlalchemy import create_engine, event, inspect, literal, select, text
from test_knowledge_recovery import database_state, seed_restore_data

pytestmark = [pytest.mark.integration, pytest.mark.fresh_database]


@pytest.fixture
def preparation(database_engine, migration_command):
    preparation = DatabasePreparation()
    preparation.start(database_engine, migration_command, fresh=False, migrated=True)
    return preparation


def test_compiled_sql_reuse_keeps_connections_events_and_values_separate(
    database_engine, migration_command
):
    p = DatabasePreparation()
    compiled = []
    events = []

    def record(connection, cursor, statement, parameters, context, many):
        compiled.append(context.compiled)

    def on_checkout(*args):
        events.append("checkout")

    def on_commit(*args):
        events.append("commit")

    first = p.new_engine(database_engine.url, fresh=False)
    try:
        p.start(first, migration_command, fresh=False, migrated=True)
        event.listen(first, "checkout", on_checkout)
        event.listen(first, "commit", on_commit)
        with first.begin() as connection:
            connection.execute(text("CREATE TEMP TABLE test_local (id int)"))
            event.listen(connection, "before_cursor_execute", record)
            assert connection.scalar(select(literal(11))) == 11
        p.finish(first, fresh=False)
        assert "checkout" in events and "commit" in events
    finally:
        first.dispose()

    events.clear()
    second = p.new_engine(database_engine.url, fresh=False)
    try:
        p.start(second, migration_command, fresh=False, migrated=True)
        assert second is not first and second.pool is not first.pool
        assert second.hide_parameters
        with second.begin() as connection:
            assert connection.scalar(text("SELECT to_regclass('pg_temp.test_local')")) is None
            event.listen(connection, "before_cursor_execute", record)
            assert connection.scalar(select(literal(22))) == 22
        assert len(compiled) == 2 and compiled[0] is not None and compiled[0] is compiled[1]
        p.finish(second, fresh=False)
        assert not events
    finally:
        second.dispose()


def test_fresh_engine_breaks_compilation_cache_chain(preparation, database_engine):
    p = preparation
    first = p.new_engine(database_engine.url, fresh=False)
    try:
        first_cache = first.get_execution_options()["compiled_cache"]
        assert not first_cache
        with first.connect() as connection:
            assert connection.scalar(select(literal(11))) == 11
        assert first_cache
    finally:
        first.dispose()

    fresh = p.new_engine(database_engine.url, fresh=True)
    following = p.new_engine(database_engine.url, fresh=False)
    try:
        assert fresh.dialect is not first.dialect
        assert following.dialect is not first.dialect and following.dialect is not fresh.dialect
        following_cache = following.get_execution_options()["compiled_cache"]
        assert following_cache is not first_cache
        assert following_cache == {}
    finally:
        for engine in (fresh, following):
            engine.dispose()


def test_dialect_listener_cannot_affect_following_tests(
    preparation, database_engine, migration_command
):
    def on_execute(*args):
        pass

    event.listen(database_engine, "do_execute", on_execute)
    try:
        with pytest.raises(RuntimeError, match="Dialect event"):
            preparation.finish(database_engine, fresh=False)
    finally:
        event.remove(database_engine, "do_execute", on_execute)
    with pytest.raises(RuntimeError, match="refusing further"):
        preparation.start(database_engine, migration_command, fresh=False, migrated=True)


def test_reuses_real_migration_and_resets_all_history_and_control(
    database_engine, migration_command, monkeypatch
):
    calls = []
    run = subprocess.run

    def count(*args, **kwargs):
        calls.append(args[0])
        return run(*args, **kwargs)

    monkeypatch.setattr("database_support.subprocess.run", count)
    p = DatabasePreparation()
    p.start(database_engine, migration_command, fresh=False, migrated=True)
    before = database_state(database_engine)
    seed_restore_data(database_engine, include_outcomes=True, include_events=True)
    populated = database_state(database_engine)
    assert populated["learning_events"] and populated["learning_replay_jobs"]
    assert populated["learning_control"][0]["source_version"] == 1
    p.finish(database_engine, fresh=False)
    p.start(database_engine, migration_command, fresh=False, migrated=True)
    assert len(calls) == 1
    assert database_state(database_engine) == before
    assert before["learning_control"][0]["next_receipt_seq"] == 1
    assert before["learning_control"][0]["source_version"] == 0
    p.finish(database_engine, fresh=False)


@pytest.mark.parametrize("seeded", [False, True])
def test_restores_captured_seed_rows_json_and_sequence_position(
    preparation, database_engine, migration_command, seeded
):
    p = preparation
    with database_engine.begin() as connection:
        connection.execute(
            text("CREATE TABLE technical_seed (id bigserial PRIMARY KEY,payload jsonb)")
        )
        if seeded:
            connection.execute(
                text("INSERT INTO technical_seed(payload) VALUES (CAST(:payload AS jsonb))"),
                dict(payload='{"version":1}'),
            )
    p.capture(database_engine)
    with database_engine.begin() as connection:
        connection.execute(
            text("UPDATE technical_seed SET payload=CAST(:payload AS jsonb)"),
            dict(payload='{"version":2}'),
        )
        assert connection.scalar(
            text("INSERT INTO technical_seed DEFAULT VALUES RETURNING id")
        ) == (2 if seeded else 1)
    p.finish(database_engine, fresh=False)
    p.start(database_engine, migration_command, fresh=False, migrated=True)
    with database_engine.begin() as connection:
        rows = connection.execute(text("SELECT id,payload FROM technical_seed")).all()
        assert rows == ([(1, {"version": 1})] if seeded else [])
        assert connection.scalar(
            text("INSERT INTO technical_seed DEFAULT VALUES RETURNING id")
        ) == (2 if seeded else 1)
    p.finish(database_engine, fresh=False)


@pytest.mark.parametrize("migrated", [False, True])
def test_normal_fresh_normal_transition_rebuilds_without_schema_pollution(
    preparation, database_engine, migration_command, migrated
):
    p = preparation
    p.finish(database_engine, fresh=False)
    p.start(database_engine, migration_command, fresh=True, migrated=migrated)
    assert bool(inspect(database_engine).get_table_names()) == migrated
    with database_engine.begin() as connection:
        connection.execute(text("CREATE TABLE independent_sentinel (id integer)"))
        connection.execute(
            text(
                "CREATE FUNCTION independent_sentinel() RETURNS integer LANGUAGE sql AS 'SELECT 1'"
            )
        )
    p.finish(database_engine, fresh=True)
    assert inspect(database_engine).get_table_names() == []
    p.start(database_engine, migration_command, fresh=False, migrated=True)
    with database_engine.connect() as connection:
        assert (
            connection.scalar(text("SELECT to_regprocedure('public.independent_sentinel()')"))
            is None
        )
        assert connection.scalar(text("SELECT count(*) FROM learning_control")) == 1
    assert "independent_sentinel" not in inspect(database_engine).get_table_names()
    p.finish(database_engine, fresh=False)


@pytest.mark.parametrize("mutation", ["table", "column", "function", "trigger", "revision"])
def test_unmarked_schema_changes_abort_before_data_reset_and_poison_preparation(
    preparation, database_engine, migration_command, mutation
):
    p = preparation
    with database_engine.begin() as connection:
        connection.execute(text("UPDATE learning_control SET next_receipt_seq=19"))
        if mutation == "table":
            connection.execute(text("CREATE TABLE leaked_table (id integer)"))
        elif mutation == "column":
            connection.execute(
                text("ALTER TABLE learning_control ADD COLUMN leaked_column integer")
            )
        elif mutation == "function":
            connection.execute(
                text("CREATE FUNCTION leaked_function() RETURNS integer LANGUAGE sql AS 'SELECT 1'")
            )
        elif mutation == "trigger":
            name = connection.scalar(
                text(
                    "SELECT tgname FROM pg_trigger "
                    "WHERE tgrelid='public.knowledge_claim_versions'::regclass AND NOT tgisinternal"
                )
            )
            quote = connection.dialect.identifier_preparer.quote
            connection.execute(
                text(f"ALTER TABLE knowledge_claim_versions DISABLE TRIGGER {quote(name)}")
            )
        else:
            connection.execute(text("UPDATE alembic_version SET version_num='future_revision'"))
    with pytest.raises(RuntimeError, match="mark.*fresh_database"):
        p.finish(database_engine, fresh=False)
    with database_engine.connect() as connection:
        assert connection.scalar(text("SELECT next_receipt_seq FROM learning_control")) == 19
    assert p.failed and not p.ready
    with pytest.raises(RuntimeError, match="refusing further"):
        p.start(database_engine, migration_command, fresh=False, migrated=True)


@pytest.mark.parametrize("phase", ["truncate", "seed", "commit"])
def test_reset_failure_rolls_back_all_data_and_prevents_following_tests(
    preparation, database_engine, migration_command, phase
):
    p = preparation
    seed_restore_data(database_engine, include_outcomes=True, include_events=True)
    before = database_state(database_engine)

    def fail(connection, cursor, statement, parameters, context, executemany):
        if (phase == "truncate" and statement.startswith("TRUNCATE")) or (
            phase == "seed" and statement.startswith("INSERT INTO public.learning_control")
        ):
            raise RuntimeError("injected reset failure")

    def fail_commit(connection):
        raise RuntimeError("injected reset failure")

    event.listen(database_engine, "before_cursor_execute", fail)
    if phase == "commit":
        event.listen(database_engine, "commit", fail_commit)
    try:
        with pytest.raises(RuntimeError, match="injected reset failure"):
            p.finish(database_engine, fresh=False)
    finally:
        event.remove(database_engine, "before_cursor_execute", fail)
        if phase == "commit":
            event.remove(database_engine, "commit", fail_commit)
    assert database_state(database_engine) == before
    with pytest.raises(RuntimeError, match="refusing further"):
        p.start(database_engine, migration_command, fresh=True, migrated=False)


def test_body_failure_can_be_cleaned_before_next_test(
    preparation, database_engine, migration_command
):
    p = preparation
    before = database_state(database_engine)
    with pytest.raises(RuntimeError, match="body failed"):
        try:
            seed_restore_data(database_engine, include_outcomes=True, include_events=True)
            raise RuntimeError("body failed")
        finally:
            p.finish(database_engine, fresh=False)
    p.start(database_engine, migration_command, fresh=False, migrated=True)
    assert database_state(database_engine) == before
    p.finish(database_engine, fresh=False)


@pytest.mark.parametrize("same_engine", [False, True])
def test_reset_refuses_live_connections_without_terminating_them(
    preparation, database_engine, migration_command, same_engine
):
    other = (
        database_engine if same_engine else create_engine(database_engine.url, hide_parameters=True)
    )
    try:
        with other.connect() as blocker:
            assert blocker.scalar(text("SELECT 7")) == 7
            with pytest.raises(RuntimeError, match="connection"):
                preparation.finish(database_engine, fresh=False)
            assert blocker.scalar(text("SELECT 8")) == 8
    finally:
        if not same_engine:
            other.dispose()
    with pytest.raises(RuntimeError, match="refusing further"):
        preparation.start(database_engine, migration_command, fresh=False, migrated=True)


def test_failed_migration_does_not_allow_another_test(
    database_engine, migration_command, monkeypatch
):
    p = DatabasePreparation()

    def fail(*args, **kwargs):
        raise subprocess.CalledProcessError(9, migration_command)

    monkeypatch.setattr("database_support.subprocess.run", fail)
    with pytest.raises(subprocess.CalledProcessError):
        p.start(database_engine, migration_command, fresh=False, migrated=True)
    assert p.failed and not p.ready
    with pytest.raises(RuntimeError, match="refusing further"):
        p.start(database_engine, migration_command, fresh=True, migrated=False)


def test_database_url_cannot_change_during_reuse(preparation, database_engine, migration_command):
    other = create_engine(database_engine.url.set(database="pla_test_other"), hide_parameters=True)
    try:
        with pytest.raises(RuntimeError, match="Database URL changed"):
            preparation.start(other, migration_command, fresh=False, migrated=True)
        assert preparation.failed and not preparation.ready and not other.pool.checkedout()
    finally:
        other.dispose()
