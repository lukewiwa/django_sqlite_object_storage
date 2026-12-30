"""Django's SQLite backend, with its file kept in an S3 bucket."""

import re
from functools import partial
from itertools import islice
from pathlib import Path

from django.core.exceptions import ImproperlyConfigured
from django.db.backends.sqlite3 import base
from django.db.backends.utils import debug_transaction
from django.db.utils import NotSupportedError

from .creation import DatabaseCreation
from .replica import Replica
from .storage import Storage

KEYWORD = re.compile(r"(?:\s+|--[^\n]*(?:\n|$)|/\*.*?\*/)*(\w+)", re.DOTALL)

# Statements that can't change data, or can't run inside a transaction.
# Anything else is treated as a write, which costs little if it isn't one.
PASSTHROUGH = {
    "SELECT",
    "VALUES",
    "EXPLAIN",
    "PRAGMA",
    "ATTACH",
    "DETACH",
    "VACUUM",
    "ROLLBACK",
}


def keyword(query):
    match = KEYWORD.match(query)
    return match[1].upper() if match else ""


class Cursor(base.SQLiteCursorWrapper):
    """Makes sure every write happens inside a transaction we can upload."""

    def __init__(self, connection, *, db):
        super().__init__(connection)
        self.db = db
        self._rows = None

    def execute(self, query, params=None):
        return self._run(query, partial(super().execute, query, params))

    def executemany(self, query, param_list):
        return self._run(query, partial(super().executemany, query, param_list))

    def executescript(self, script):
        raise NotSupportedError(
            "executescript() commits behind Django's back, so its changes would "
            "never be uploaded. Use execute() for each statement."
        )

    def _run(self, query, call):
        self._rows = None
        replica = self.db.replica
        word = keyword(query)
        try:
            if self.connection.in_transaction:
                if word in {"COMMIT", "END"}:
                    self.db._commit()
                    return self
                return call()
            if word in PASSTHROUGH:
                return call()
            replica.begin(self.connection)
            if word == "BEGIN":
                return call()
            self.connection.execute("BEGIN")
            # Without autocommit, Django ends the transaction, not us.
            return self._autocommit(call) if self.db.autocommit else call()
        finally:
            replica.fresh = False
            if not self.connection.in_transaction:
                replica.release()

    def _autocommit(self, call):
        try:
            result = call()
            if self.description:
                # SQLite can't commit with RETURNING rows still to be read.
                self._rows = iter(super().fetchall())
            self.db._commit()
            return result
        except BaseException:
            self.connection.rollback()
            raise

    # Rows come from self._rows if they've already been read, else from SQLite.

    def __iter__(self):
        return super().__iter__() if self._rows is None else self._rows

    def __next__(self):
        return super().__next__() if self._rows is None else next(self._rows)

    def fetchone(self):
        return super().fetchone() if self._rows is None else next(self._rows, None)

    def fetchmany(self, size=None):
        size = self.arraysize if size is None else size
        if self._rows is None:
            return super().fetchmany(size)
        return list(islice(self._rows, size))

    def fetchall(self):
        return super().fetchall() if self._rows is None else list(self._rows)


class DatabaseWrapper(base.DatabaseWrapper):
    creation_class = DatabaseCreation

    # None means plain local SQLite: in memory, a test database, or switched off.
    replica = None

    def _make_replica(self, conn_params):
        if self.is_in_memory_db():
            return None
        try:
            options = self.settings_dict["OBJECT_STORAGE"]
        except KeyError:
            raise ImproperlyConfigured(
                "Set OBJECT_STORAGE on this database, or set it to None for "
                "plain local SQLite."
            ) from None
        if options is None:
            return None
        if self.settings_dict["CONN_MAX_AGE"] != 0:
            raise ImproperlyConfigured(
                "CONN_MAX_AGE must be 0. The database is refreshed on connect, "
                "so a connection that outlives its request serves old data."
            )
        path = Path(conn_params["database"])
        return Replica(
            path,
            Storage.from_settings(options, default_key=path.name),
            timeout=conn_params.get("timeout", 5),
        )

    def get_new_connection(self, conn_params):
        self.replica = self._make_replica(conn_params)
        if self.replica is None:
            return super().get_new_connection(conn_params)
        self.replica.before_connect()
        conn = super().get_new_connection(conn_params)
        try:
            self.replica.connected(conn)
        except BaseException:
            conn.close()
            raise
        return conn

    def create_cursor(self, name=None):
        if self.replica is None:
            return super().create_cursor(name)
        return self.connection.cursor(factory=partial(Cursor, db=self))

    def _set_autocommit(self, autocommit):
        # Python commits any open transaction when autocommit is switched back
        # on, so get in first.
        if autocommit and self.replica and self.connection.in_transaction:
            self._commit()
        super()._set_autocommit(autocommit)

    def _commit(self):
        if self.replica and self.connection and self.connection.in_transaction:
            with debug_transaction(self, "COMMIT"), self.wrap_database_errors:
                self.replica.commit(self.connection)
        else:
            super()._commit()

    def _rollback(self):
        super()._rollback()
        if self.replica:
            self.replica.release()

    def _close(self):
        try:
            super()._close()
        finally:
            if self.replica:
                self.replica.release()
