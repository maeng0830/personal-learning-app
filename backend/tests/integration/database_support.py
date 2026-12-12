"""실제 migration 기준 상태를 재사용하되 테스트별 데이터와 구조 경계를 검사합니다."""

import subprocess
from copy import deepcopy

from sqlalchemy import Engine, MetaData, create_engine, select, text
from sqlalchemy.sql.ddl import sort_tables

SCHEMA_SIGNATURE = text("""
WITH relations AS (
    SELECT c.* FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
    WHERE n.nspname='public'
)
SELECT 'relation' AS kind, relname AS name,
       jsonb_build_array(relkind,relowner,relacl,relpersistence,
                         relrowsecurity,relforcerowsecurity,reloptions)::text AS definition
FROM relations
UNION ALL
SELECT 'column', c.relname||'.'||a.attname,
       jsonb_build_array(a.attnum,format_type(a.atttypid,a.atttypmod),a.attnotnull,
                         a.attidentity,a.attgenerated,a.attcollation,
                         pg_get_expr(d.adbin,d.adrelid))::text
FROM relations c JOIN pg_attribute a ON a.attrelid=c.oid
LEFT JOIN pg_attrdef d ON d.adrelid=c.oid AND d.adnum=a.attnum
WHERE a.attnum>0 AND NOT a.attisdropped
UNION ALL
SELECT 'constraint', c.relname||'.'||x.conname, pg_get_constraintdef(x.oid)
FROM relations c JOIN pg_constraint x ON x.conrelid=c.oid
UNION ALL
SELECT 'index', c.relname, pg_get_indexdef(c.oid)
FROM relations c WHERE c.relkind='i'
UNION ALL
SELECT 'trigger', c.relname||'.'||t.tgname,
       jsonb_build_array(pg_get_triggerdef(t.oid),t.tgenabled)::text
FROM relations c JOIN pg_trigger t ON t.tgrelid=c.oid
UNION ALL
SELECT 'function', p.proname||'('||oidvectortypes(p.proargtypes)||')',
       pg_get_functiondef(p.oid)
FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace
WHERE n.nspname='public' AND p.prokind='f'
UNION ALL
SELECT 'sequence', c.relname,
       jsonb_build_array(s.seqtypid,s.seqstart,s.seqincrement,s.seqmax,s.seqmin,
                         s.seqcache,s.seqcycle)::text
FROM relations c JOIN pg_sequence s ON s.seqrelid=c.oid
ORDER BY 1,2,3
""")


class DatabaseIsolationError(RuntimeError):
    pass


def require_idle(engine, connection):
    if engine.pool.checkedout() != 1:
        raise DatabaseIsolationError("Test engine still has a checked-out connection")
    busy = connection.scalar(
        text("""
        SELECT EXISTS (
            SELECT 1 FROM pg_stat_activity
            WHERE datname=current_database() AND pid<>pg_backend_pid()
              AND backend_type='client backend' AND state IS DISTINCT FROM 'idle'
        )
    """)
    )
    if busy:
        raise DatabaseIsolationError("Test database still has an active connection or transaction")


def reset_schema(engine):
    with engine.begin() as connection:
        connection.execute(text("SET LOCAL lock_timeout='2s'"))
        connection.execute(text("SET LOCAL statement_timeout='5s'"))
        require_idle(engine, connection)
        connection.execute(text("DROP SCHEMA public CASCADE"))
        connection.execute(text("CREATE SCHEMA public"))


class DatabasePreparation:
    def __init__(self):
        self.ready = False
        self.failed = False
        self.database_url = None
        self.metadata = None
        self.rows = None
        self.signature = None
        self.sequences = []
        self.tables = ()
        self.seed_tables = ()
        self._template = None
        self._compiled_cache = {}

    def new_engine(self, url, *, fresh):
        if fresh or not self.ready:
            self._template = None
            self._compiled_cache = {}
        if fresh or (self.database_url is not None and self.database_url != url):
            return create_engine(url, hide_parameters=True)

        # 원본 풀은 직접 연결하지 않습니다. 테스트마다 새 풀과 엔진을 만들어
        # 세션 상태와 엔진·풀 이벤트를 분리하고 같은 dialect로 SQL 컴파일만 재사용합니다.
        if self._template is None:
            self._template = create_engine(url, hide_parameters=True)
        return Engine(
            self._template.pool.recreate(),
            self._template.dialect,
            url,
            hide_parameters=True,
            execution_options={"compiled_cache": self._compiled_cache},
        )

    def start(self, engine, command, *, fresh, migrated):
        if self.failed:
            raise DatabaseIsolationError(
                "Database isolation already failed; refusing further tests"
            )
        if self.database_url is not None and self.database_url != engine.url:
            self.failed = True
            self.ready = False
            raise DatabaseIsolationError("Database URL changed within a test session")
        self.database_url = engine.url
        try:
            if fresh or not self.ready:
                self.ready = False
                reset_schema(engine)
                if migrated:
                    subprocess.run(command, check=True, capture_output=True, text=True, timeout=45)
                if not fresh:
                    if not migrated:
                        raise DatabaseIsolationError("Reusable database must be migrated")
                    self.capture(engine)
                    self.ready = True
        except BaseException:
            self.failed = True
            raise

    def capture(self, engine):
        metadata = MetaData(schema="public")
        with engine.connect() as connection:
            metadata.reflect(bind=connection)
            self.tables = tuple(sorted(metadata.tables.values(), key=lambda table: table.key))
            self.signature = tuple(connection.execute(SCHEMA_SIGNATURE))
            self.rows = {
                table.key: [dict(row) for row in connection.execute(select(table)).mappings()]
                for table in self.tables
            }
            self.seed_tables = tuple(
                sort_tables([table for table in self.tables if self.rows[table.key]])
            )
            names = connection.execute(
                text("""
                SELECT n.nspname,c.relname FROM pg_class c
                JOIN pg_namespace n ON n.oid=c.relnamespace
                WHERE n.nspname='public' AND c.relkind='S' ORDER BY c.relname
            """)
            )
            quote = connection.dialect.identifier_preparer.quote
            self.sequences = []
            for schema, name in names:
                qualified = f"{quote(schema)}.{quote(name)}"
                value, called = connection.execute(
                    text(f"SELECT last_value,is_called FROM {qualified}")
                ).one()
                self.sequences.append((qualified, value, called))
        self.metadata = metadata

    def finish(self, engine, *, fresh):
        try:
            if fresh:
                self.ready = False
                reset_schema(engine)
                return
            with engine.begin() as connection:
                connection.execute(text("SET LOCAL lock_timeout='2s'"))
                connection.execute(text("SET LOCAL statement_timeout='5s'"))
                require_idle(engine, connection)
                # 엔진에 등록해도 dialect에 남는 이벤트는 다음 테스트에 전달하지 않습니다.
                events = engine.dialect.dispatch
                handlers = (
                    events.do_connect,
                    events.do_execute,
                    events.do_execute_no_params,
                    events.do_executemany,
                    events.do_setinputsizes,
                    events.handle_error,
                )
                if any(handlers):
                    raise DatabaseIsolationError(
                        "Dialect event still registered; remove it or mark the test fresh_database"
                    )
                if tuple(connection.execute(SCHEMA_SIGNATURE)) != self.signature:
                    raise DatabaseIsolationError(
                        "Schema changed in a reusable test; mark it fresh_database"
                    )
                revision = self.metadata.tables["public.alembic_version"]
                if list(connection.execute(select(revision)).mappings()) != self.rows[revision.key]:
                    raise DatabaseIsolationError(
                        "Migration revision changed; mark the test fresh_database"
                    )
                identifiers = ", ".join(
                    connection.dialect.identifier_preparer.format_table(table)
                    for table in self.tables
                )
                connection.execute(text(f"TRUNCATE {identifiers} RESTART IDENTITY"))
                for table in self.seed_tables:
                    rows = self.rows[table.key]
                    if rows:
                        connection.execute(table.insert(), deepcopy(rows))
                for sequence, value, called in self.sequences:
                    connection.execute(
                        text("SELECT setval(to_regclass(:name), :value, :called)"),
                        dict(name=sequence, value=value, called=called),
                    )
        except BaseException:
            self.ready = False
            self.failed = True
            raise
