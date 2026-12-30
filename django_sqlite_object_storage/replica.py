"""
The local half: a SQLite file that caches the object, and the ETag it matches.

The upload is the commit point. A write transaction runs locally, its result is
uploaded, and only once S3 accepts it does the local COMMIT happen. Anything
that goes wrong before then is an ordinary rollback.
"""

import fcntl
import logging
import os
import sqlite3
import time
from contextlib import closing
from pathlib import Path

from django.db.utils import IntegrityError, OperationalError

from .exceptions import ObjectStorageError
from .storage import NotModified

logger = logging.getLogger(__name__)


def portable(image):
    """
    Clear the WAL flags in the SQLite header (bytes 18 and 19). The image is
    complete without a WAL, and SQLite can't open it in memory with them set.
    """
    return image[:18] + b"\x01\x01" + image[20:]


def load(image):
    """Open a database image in memory."""
    conn = sqlite3.connect(":memory:")
    conn.deserialize(portable(image))
    return conn


class Replica:
    """
    One connection's view of the local file. Every process and thread on the
    machine shares the file, so writers and refreshes take a file lock.
    """

    def __init__(self, path, storage, timeout):
        self.path = Path(path)
        self.storage = storage
        self.timeout = timeout
        self.etag_path = Path(f"{path}.etag")
        self.lock_path = Path(f"{path}.lock")
        self._lock = None
        self._baseline = None
        # True between connecting and the first statement, when there's no
        # point asking S3 again.
        self.fresh = False

    # Local state

    @property
    def etag(self):
        try:
            return self.etag_path.read_text() or None
        except FileNotFoundError:
            return None

    @etag.setter
    def etag(self, value):
        temporary = Path(f"{self.etag_path}.tmp")
        temporary.write_text(value)
        temporary.replace(self.etag_path)

    def forget(self):
        self.etag_path.unlink(missing_ok=True)

    @property
    def locked(self):
        return self._lock is not None

    def acquire(self, *, wait=True):
        deadline = time.monotonic() + self.timeout
        fd = os.open(self.lock_path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                if wait and time.monotonic() < deadline:
                    time.sleep(0.01)
                    continue
                os.close(fd)
                if wait:
                    raise OperationalError("database is locked") from None
                return False
            self._lock = fd
            return True

    def release(self):
        if self._lock is not None:
            os.close(self._lock)
            self._lock = None

    # Lifecycle

    def before_connect(self):
        # SQLite is about to create a missing file. Don't let the old ETag vouch
        # for an empty database, or the next write would replace the real one.
        if not self.path.exists():
            self.forget()

    def connected(self, conn):
        # If another connection is mid-transaction it has just refreshed the
        # file, so read that rather than queue behind it. With no usable copy
        # there's nothing to read, so wait.
        if self.acquire(wait=self.etag is None):
            try:
                self.refresh(conn)
                conn.execute("PRAGMA journal_mode = WAL").fetchone()
            finally:
                self.release()
            self.fresh = True

    def refresh(self, conn):
        """Bring the local file up to date. Needs the lock."""
        etag = self.etag
        try:
            snapshot = self.storage.fetch(unless=etag)
        except NotModified:
            return
        if snapshot is None:
            if etag:
                raise ObjectStorageError(
                    f"{self.storage} has been deleted. Restore it, or delete "
                    f"{self.path} to start again with an empty database."
                )
            return
        logger.info("Downloaded %s %s", self.storage, snapshot.etag)
        self.forget()
        # Copying through SQLite, rather than swapping the file, keeps other
        # open connections working.
        with closing(load(snapshot.image)) as source:
            source.backup(conn)
        self.etag = snapshot.etag

    # Transactions

    def begin(self, conn):
        """Call just before BEGIN. The lock is held until the transaction ends."""
        self.acquire()
        try:
            if not self.fresh:
                self.refresh(conn)
            self._baseline = self._fingerprint(conn)
        except BaseException:
            self.release()
            raise

    def commit(self, conn):
        try:
            if self._fingerprint(conn) == self._baseline:
                conn.commit()
            else:
                self._check_foreign_keys(conn)
                self._publish(conn)
        except BaseException:
            conn.rollback()
            raise
        finally:
            self.release()

    def _publish(self, conn):
        # serialize() includes this transaction's uncommitted changes. The
        # backup API doesn't: it refuses to read from an open transaction.
        image = portable(conn.serialize())
        etag = self.storage.store(image, replacing=self.etag)
        logger.info("Uploaded %s %s", self.storage, etag)
        # It's saved now, whatever happens locally. Until the new ETag is
        # written the old one stands, so a crash here just means a download.
        try:
            conn.commit()
        except sqlite3.Error:
            logger.exception("Local commit failed after upload, downloading again")
            conn.rollback()
            self.forget()
            self.refresh(conn)
        else:
            self.etag = etag

    @staticmethod
    def _fingerprint(conn):
        """Changes whenever the open transaction changes rows or the schema."""
        (schema_version,) = conn.execute("PRAGMA schema_version").fetchone()
        return conn.total_changes, schema_version

    def _check_foreign_keys(self, conn):
        """
        SQLite checks deferred foreign keys at COMMIT, which is after we've
        uploaded. Check them early, ignoring any that were already broken.
        """
        if not conn.execute("PRAGMA foreign_keys").fetchone()[0]:
            return
        broken = set(conn.execute("PRAGMA foreign_key_check"))
        if not broken:
            return
        with closing(sqlite3.connect(self.path, timeout=self.timeout)) as before:
            broken -= set(before.execute("PRAGMA foreign_key_check"))
        if broken:
            table, rowid, parent, _ = min(broken, key=repr)
            raise IntegrityError(
                f"FOREIGN KEY constraint failed: {table} row {rowid} "
                f"references a missing {parent}"
            )
