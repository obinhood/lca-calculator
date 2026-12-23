import os
import sqlite3
from contextlib import contextmanager

from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker, declarative_base


def _normalise_url(url: str) -> str:
    # Heroku/Render-style "postgres://" is not accepted by SQLAlchemy 1.4+/2.0 — it wants
    # the explicit "postgresql://" driver form. Rewrite it so a provider-supplied env var
    # works unchanged.
    if url.startswith("postgres://"):
        return "postgresql://" + url[len("postgres://"):]
    return url


# The database URL is env-driven so the same code runs on SQLite (local/dev/tests) and a
# server database (Postgres) in production without a code change. Default = the local SQLite
# file, so nothing changes for existing dev workflows. alembic reads this same value
# (migrations/env.py imports SQLALCHEMY_DATABASE_URL), so `alembic upgrade` targets whatever
# DATABASE_URL points at.
SQLALCHEMY_DATABASE_URL = _normalise_url(
    os.environ.get("DATABASE_URL", "sqlite:///./carbon_mvp.db"))

_is_sqlite = SQLALCHEMY_DATABASE_URL.startswith("sqlite")

def _make_engine(url: str, **kwargs):
    """The ONE place an engine is built, so that no engine can be built without
    ``hide_parameters``.

    That is not a style choice. SQLAlchemy appends "[parameters: (...)]" to the message
    of any DBAPI error, carrying the values bound to the failing statement. Several
    endpoints accept narrative, person-identifying free text (assurance finding
    descriptions, assuror names, resolution notes), so a failover, pool exhaustion,
    statement timeout, deadlock or serialization failure landing while such a value is
    bound puts that text into an exception message — and from there into every traceback
    written about it, the web server's and the application's alike.

    The statement ("[SQL: ...]") and the exception type survive, so a traceback keeps its
    diagnostic value; only the bound values are withheld. Build engines through this
    function rather than calling create_engine directly: the sqlite and server branches
    below take different arguments, and a second call site is how one of them ends up
    without this.
    """
    return create_engine(url, hide_parameters=True, **kwargs)


if _is_sqlite:
    # check_same_thread=False lets the single-file DB be shared across FastAPI's threadpool.
    engine = _make_engine(
        SQLALCHEMY_DATABASE_URL, connect_args={"check_same_thread": False})
else:
    # Server databases: a real connection pool with pre-ping so a connection dropped by the
    # server (idle timeout, failover) is detected and replaced rather than handed out dead.
    engine = _make_engine(
        SQLALCHEMY_DATABASE_URL,
        pool_pre_ping=True,
        pool_size=int(os.environ.get("DB_POOL_SIZE", "5")),
        max_overflow=int(os.environ.get("DB_MAX_OVERFLOW", "10")),
        pool_recycle=int(os.environ.get("DB_POOL_RECYCLE_SECONDS", "1800")),
    )

SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()


@contextmanager
def savepoint(session):
    """`session.begin_nested()`, nested INSIDE the session's transaction on SQLite too,
    and released whatever happens under it.

    The sqlite3 module's default (legacy) transaction control, which every SQLite engine
    here uses, opens a transaction only before an INSERT, UPDATE, DELETE or REPLACE. A
    SAVEPOINT issued before any of them therefore opens the transaction itself, and
    releasing it COMMITS: what was written under it is committed at once, and a later
    rollback of the session does not undo it. So on SQLite a connection not yet in a
    transaction is put in one first, and the savepoint nests as it does on Postgres.

    IMMEDIATE, as `one_transaction` opens its transaction and for the same reason: a
    savepoint is taken to write, and the write under it reads first (is the point
    registered yet?). Under a deferred BEGIN that read takes a reader's lock, and while
    another connection holds the write lock SQLite refuses the reader's upgrade at once
    ("database is locked") rather than wait; IMMEDIATE waits the busy timeout for the
    lock before anything is read, as every other write does.

    Released: a savepoint rolled back to is not (SQLAlchemy emits ROLLBACK TO and no
    more), so the next one nests inside it, and on PostgreSQL every open level a later
    write runs under takes a transaction id, locked until the commit: an import whose
    first 60 points were refused under their savepoints held 61 locks once it registered
    the rest. So the work runs in a savepoint inside another, and the outer one is
    released even when the inner is rolled back, which ends the inner with it.
    """
    conn = session.connection()
    raw = conn.connection.dbapi_connection
    if isinstance(raw, sqlite3.Connection) and not raw.in_transaction:
        conn.exec_driver_sql("BEGIN IMMEDIATE")
    outer = session.begin_nested()
    try:
        with session.begin_nested() as inner:
            yield inner
    finally:
        outer.commit()


def lock_organisation(session, organisation_id: int) -> None:
    """Take the organisation's write lock, held until the session commits or rolls back.

    For a write decided by a look: insert only if no such row is there yet. Two requests
    in flight at once (on two workers, or on one now that every handler runs in the
    threadpool) can each look before either commits, and both insert. Whichever asks
    second waits here until the first's transaction ends, then looks at what it committed.

    It is a WRITE that changes nothing, because every database locks what an UPDATE
    touches: the organisation's row on PostgreSQL (FOR NO KEY UPDATE, which does not stop
    the key-share locks that inserts referencing the organisation take), the whole
    database on SQLite. So hold it only around the look and the write. `SELECT ... FOR
    UPDATE` would say this more quietly on PostgreSQL and not at all on SQLite, whose
    dialect drops the clause: a lock that silently is not one. `name`, not the key: on
    SQLite an UPDATE that sets a parent key makes every foreign key that references it
    scan its child table.
    """
    session.execute(text("UPDATE organisations SET name = name WHERE id = :id"),
                    {"id": organisation_id})


@contextmanager
def one_transaction(session):
    """A Session for work that must land whole or not at all, though what it calls
    commits along the way.

    `savepoint` cannot hold such work together: in SQLAlchemy 2.0 `Session.commit()`
    commits the OUTERMOST transaction, savepoints or not, and the engine's
    `compute_co2e` commits. The Session yielded here shares `session`'s connection with
    join_transaction_mode="create_savepoint", so each of its commits only releases a
    savepoint and each rollback returns to one, inside ONE transaction of that
    connection. It is committed when the block exits normally and rolled back when the
    block raises.

    On SQLite that transaction is opened explicitly, as `savepoint` does and for the same
    reason (a SAVEPOINT that opens the transaction commits when released), and IMMEDIATE:
    the work reads before it writes, and a reader upgrading its lock while another
    connection commits is refused at once, where IMMEDIATE waits for the writer instead.
    """
    conn = session.connection()
    raw = conn.connection.dbapi_connection
    if isinstance(raw, sqlite3.Connection) and not raw.in_transaction:
        conn.exec_driver_sql("BEGIN IMMEDIATE")
    inner = Session(bind=conn, join_transaction_mode="create_savepoint",
                    autoflush=session.autoflush,
                    expire_on_commit=session.expire_on_commit)
    try:
        yield inner
        inner.commit()
        inner.close()
        session.commit()
    except BaseException:
        inner.close()
        session.rollback()
        raise


@event.listens_for(Engine, "connect")
def _set_sqlite_pragma(dbapi_connection, connection_record):
    """Enforce foreign keys on every SQLite connection.

    SQLite ignores FK constraints unless PRAGMA foreign_keys=ON is set per
    connection, so the FKs declared on the models are otherwise decorative and
    orphan rows can be inserted silently. Fires for any SQLite engine in-process
    (app + tests) so referential integrity is consistent everywhere. The isinstance
    guard makes this a no-op on Postgres (which enforces FKs natively).
    """
    if isinstance(dbapi_connection, sqlite3.Connection):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()
