"""Rebuilding a SQLite table that other tables' foreign keys name.

SQLite can neither drop a constraint nor add AUTOINCREMENT in place: the table is copied to a
new one, dropped, and the copy renamed. Alembic's batch mode copies what it can reflect,
which is not every CHECK or index, so the copy here is made from the CREATE TABLE statement
SQLite itself stores, with the one edit the migration asks for.

FOREIGN KEYS ARE OFF WHILE IT RUNS. The app turns them on for every SQLite connection,
Alembic's included (app/database.py), and a DROP TABLE is then a DELETE of every row, refused
as soon as a child row names one (deferring the check does not help: the rename puts the rows
back and the count of violations stays). SQLite changes the setting only outside a
transaction, so it is changed before this one begins and changed back when the next one does.
What the setting would have refused is compared instead: PRAGMA foreign_key_check before and
after.

ONE TRANSACTION. The copy, the drop, the rename, whatever the migration does next and the
version stamp are committed together, or none is.
"""
from sqlalchemy import event


def _objects(bind, table: str, without: tuple) -> list:
    """SQL of the table's own indexes and triggers, less those SQLite makes for a UNIQUE and
    those named in `without`."""
    return [sql for name, sql in bind.exec_driver_sql(
        "SELECT name, sql FROM sqlite_master WHERE tbl_name = ? AND type IN ('index', "
        "'trigger') AND sql IS NOT NULL ORDER BY rowid", (table,)) if name not in without]


def _dangling(bind) -> set:
    """Child rows that name a parent that is not there: (table, rowid, parent, which key)."""
    return {tuple(r) for r in bind.exec_driver_sql("PRAGMA foreign_key_check")}


def _foreign_keys_off(bind) -> None:
    raw = bind.connection.dbapi_connection
    if not raw.execute("PRAGMA foreign_keys").fetchone()[0]:
        return
    if raw.in_transaction:
        raise RuntimeError(
            "cannot rebuild a table inside an open transaction: SQLite ignores PRAGMA "
            "foreign_keys there. Nothing was changed. Run each migration in its own "
            "transaction, as migrations/env.py does")
    raw.execute("PRAGMA foreign_keys=OFF")
    # The next migration on this connection begins its own transaction.
    event.listen(bind, "begin", lambda conn: conn.connection.dbapi_connection.execute(
        "PRAGMA foreign_keys=ON"), once=True)


def rebuild(bind, table: str, *edits, without: tuple = ()) -> None:
    """Rebuild `table` as its stored CREATE TABLE reads after `edits`: pairs (old, new), each
    `old` found exactly once. Every row, column, constraint, index and trigger is kept but for
    what an edit changes. An AUTOINCREMENT table's sequence starts again at its highest id:
    the caller sets it where a higher one was given. `without` names the indexes that go with a
    column an edit drops. Raises, with nothing changed, when an edit does not apply or a child
    row would lose its parent."""
    _foreign_keys_off(bind)
    if not bind.connection.dbapi_connection.in_transaction:
        bind.exec_driver_sql("BEGIN IMMEDIATE")
    dangling, objects = _dangling(bind), _objects(bind, table, without)
    sql = bind.exec_driver_sql("SELECT sql FROM sqlite_master WHERE type = 'table' AND "
                               "name = ?", (table,)).scalar()
    rebuilt = f"{table}_rebuilt"
    head, body = sql.split("(", 1)
    for old, new in edits:
        if body.count(old) != 1:
            raise RuntimeError(f"cannot rebuild {table}: expected {old.strip()!r} once in its "
                               f"CREATE TABLE and found it {body.count(old)} time(s). Nothing "
                               f"was changed")
        body = body.replace(old, new)
    # Quoted: exec_driver_sql hands the text to SQLite as it is, a '%' or ':' included.
    bind.exec_driver_sql(f'CREATE TABLE "{rebuilt}" ({body}')
    columns = ", ".join(f'"{r[1]}"' for r in bind.exec_driver_sql(
        f'PRAGMA table_info("{rebuilt}")'))
    bind.exec_driver_sql(f'INSERT INTO "{rebuilt}" ({columns}) SELECT {columns} FROM "{table}"')
    bind.exec_driver_sql(f'DROP TABLE "{table}"')
    bind.exec_driver_sql(f'ALTER TABLE "{rebuilt}" RENAME TO "{table}"')
    for statement in objects:
        bind.exec_driver_sql(statement)
    lost = _dangling(bind) - dangling
    if lost:
        raise RuntimeError(f"cannot rebuild {table}: {len(lost)} row(s) that name one of its "
                           f"rows would name none, {sorted(lost)[:5]}. Nothing was changed")
