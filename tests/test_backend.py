import sqlite3
import threading
from contextlib import closing
from unittest import mock

import pytest
from botocore.exceptions import EndpointConnectionError, ReadTimeoutError
from django.core.exceptions import ImproperlyConfigured
from django.core.management import CommandError, call_command
from django.db import (
    IntegrityError,
    NotSupportedError,
    OperationalError,
    connection,
    connections,
    transaction,
)

from django_sqlite_object_storage.exceptions import ObjectStorageError, WriteConflict
from django_sqlite_object_storage.replica import PortableImage, Replica, load, portable
from django_sqlite_object_storage.storage import NotModified, Storage
from tests.testapp.models import Author, Book


def names(alias="default"):
    """What a new request on that machine would see."""
    connections[alias].close()
    return sorted(Author.objects.using(alias).values_list("name", flat=True))


def stored_names(storage):
    with closing(load(storage.fetch().image)) as conn:
        return sorted(row[0] for row in conn.execute("SELECT name FROM testapp_author"))


def count_calls(method):
    return mock.patch.object(
        Storage, method, autospec=True, side_effect=getattr(Storage, method)
    )


class TestStorage:
    def test_missing_object(self, storage):
        assert storage.fetch() is None

    def test_round_trip(self, storage):
        etag = storage.store(b"one", replacing=None)
        assert storage.fetch().image == b"one"
        with pytest.raises(NotModified):
            storage.fetch(unless=etag)

    def test_create_doesnt_overwrite(self, storage):
        storage.store(b"one", replacing=None)
        with pytest.raises(WriteConflict):
            storage.store(b"two", replacing=None)
        assert storage.fetch().image == b"one"

    def test_replace_needs_current_etag(self, storage):
        first = storage.store(b"one", replacing=None)
        storage.store(b"two", replacing=first)
        with pytest.raises(WriteConflict):
            storage.store(b"three", replacing=first)
        assert storage.fetch().image == b"two"

    def test_replacing_deleted_object_conflicts(self, storage):
        etag = storage.store(b"one", replacing=None)
        storage.client.delete_object(**storage.location)
        with pytest.raises(WriteConflict):
            storage.store(b"two", replacing=etag)

    def test_simultaneous_writers_have_one_winner(self, storage):
        etag = storage.store(b"start", replacing=None)
        barrier = threading.Barrier(8)
        results = []

        def write(n):
            barrier.wait()
            try:
                storage.store(b"writer %d" % n, replacing=etag)
                results.append(n)
            except WriteConflict:
                pass

        threads = [threading.Thread(target=write, args=(n,)) for n in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert len(results) == 1
        assert storage.fetch().image == b"writer %d" % results[0]

    def test_upload_that_landed_without_a_response(self, storage):
        etag = storage.store(b"one", replacing=None)
        put = storage.client.put_object

        def lose_response(**params):
            put(**params)
            raise ReadTimeoutError(endpoint_url="s3")

        def retry_after_lost_response(**params):
            put(**params)
            return put(**params)

        for behaviour in (lose_response, retry_after_lost_response):
            with mock.patch.object(storage.client, "put_object", behaviour):
                etag = storage.store(b"two", replacing=etag)
            with pytest.raises(NotModified):
                storage.fetch(unless=etag)

    def test_put_options_are_passed_through(self, s3, storage):
        options = {"BUCKET": storage.bucket, "KEY": storage.key}
        options["CLIENT"] = storage.client_options
        options["PUT"] = {"CacheControl": "no-store", "Metadata": {"app": "test"}}
        Storage.from_settings(options, "unused").store(b"one", replacing=None)
        head = s3.head_object(**storage.location)
        assert head["CacheControl"] == "no-store"
        assert head["Metadata"]["app"] == "test"

    @pytest.mark.parametrize("options", [{}, {"BUCKET": "b", "BUKCET": "b"}])
    def test_bad_settings(self, options):
        with pytest.raises(ImproperlyConfigured):
            Storage.from_settings(options, "db.sqlite3")


class TestPortableImage:
    def read(self, stream, size):
        chunks = []
        while chunk := stream.read(size):
            chunks.append(chunk)
        return b"".join(chunks)

    @pytest.mark.parametrize("size", [1, 7, 18, 19, 20, 4096])
    def test_reads_the_same_as_portable(self, size):
        image = bytes(range(256)) * 20
        assert self.read(PortableImage(image), size) == portable(image)

    def test_rereads_after_seeking(self):
        image = bytes(range(256)) * 20
        stream = PortableImage(image)
        self.read(stream, 100)
        assert stream.seek(0) == 0
        assert self.read(stream, 100) == portable(image)
        stream.seek(-10, 2)
        assert stream.read() == image[-10:]


class TestSync:
    def test_migrate_from_nothing(self, db, storage):
        assert stored_names(storage) == []
        assert names("other") == []

    def test_write_is_stored_before_the_connection_closes(self, db, storage):
        Author.objects.create(name="Ann")
        assert stored_names(storage) == ["Ann"]
        assert names("other") == ["Ann"]

    def test_large_database_round_trips(self, db, storage):
        # Several of the download's chunks, and a write that's streamed up.
        Author.objects.bulk_create(
            Author(name=f"{i:04}" + "x" * 90) for i in range(30_000)
        )
        image = storage.fetch().image
        assert len(image) > 3 << 20
        assert image[18:20] == b"\x01\x01"  # uploaded without the WAL flags
        assert len(names("other")) == 30_000

    def test_machines_take_turns(self, db):
        Author.objects.create(name="Ann")
        connections["other"].close()
        Author.objects.using("other").create(name="Bob")
        assert names() == ["Ann", "Bob"]

    def test_existing_connection_refreshes_before_writing(self, db, storage):
        assert names() == []
        Author.objects.using("other").create(name="Bob")
        Author.objects.create(name="Ann")
        assert stored_names(storage) == ["Ann", "Bob"]

    def test_reads_dont_upload_or_download_again(self, db):
        names()
        with (
            count_calls("store") as store,
            mock.patch.object(Replica, "forget") as forget,
        ):
            names()
            with transaction.atomic():
                Author.objects.count()
        store.assert_not_called()
        forget.assert_not_called()

    def test_request_that_only_writes_checks_once(self, db):
        with count_calls("download") as download, transaction.atomic():
            Author.objects.create(name="Ann")
        assert download.call_count == 1

    def test_atomic_block_uploads_once(self, db, storage):
        with count_calls("store") as store, transaction.atomic():
            for name in ("Ann", "Bob", "Cat"):
                Author.objects.create(name=name)
        assert store.call_count == 1
        assert stored_names(storage) == ["Ann", "Bob", "Cat"]

    def test_rollback_uploads_nothing(self, db):
        with count_calls("store") as store:
            with pytest.raises(ZeroDivisionError), transaction.atomic():
                Author.objects.create(name="Ann")
                1 / 0
        store.assert_not_called()
        assert names() == []

    def test_savepoints(self, db, storage):
        with transaction.atomic():
            Author.objects.create(name="Ann")
            with pytest.raises(ZeroDivisionError), transaction.atomic():
                Author.objects.create(name="Bob")
                1 / 0
        assert stored_names(storage) == ["Ann"]

    def test_on_commit_runs_after_upload(self, db, storage):
        seen = []
        with transaction.atomic():
            Author.objects.create(name="Ann")
            transaction.on_commit(lambda: seen.extend(stored_names(storage)))
        assert seen == ["Ann"]

    def test_large_transaction_that_spills_the_page_cache(self, db, storage):
        with transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute("PRAGMA cache_size = 5")
            Author.objects.bulk_create(Author(name="x" * 100) for _ in range(20_000))
        with closing(load(storage.fetch().image)) as conn:
            assert conn.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert len(names("other")) == 20_000

    def test_object_is_an_ordinary_database_file(self, db, storage, tmp_path):
        Author.objects.create(name="Ann")
        path = tmp_path / "download.sqlite3"
        path.write_bytes(storage.fetch().image)
        with closing(sqlite3.connect(path)) as conn:
            assert conn.execute("PRAGMA journal_mode").fetchone() == ("delete",)
            assert conn.execute("SELECT name FROM testapp_author").fetchall() == [
                ("Ann",)
            ]


class TestConflicts:
    def test_overlapping_transactions(self, db, storage):
        with pytest.raises(WriteConflict):
            with transaction.atomic():
                Author.objects.create(name="Ann")
                Author.objects.using("other").create(name="Bob")
        assert stored_names(storage) == ["Bob"]
        # The loser kept nothing, and can go again.
        with transaction.atomic():
            Author.objects.create(name="Ann")
        assert names() == names("other") == ["Ann", "Bob"]

    def test_two_machines_creating_the_database(self, hosts):
        def create(alias):
            with connections[alias].cursor() as cursor:
                cursor.execute(f"CREATE TABLE made_by_{alias} (id)")

        with pytest.raises(WriteConflict):
            with transaction.atomic():
                create("default")
                create("other")
        create("default")

    def test_autocommit_write_loses_race(self, db, storage):
        real_store = Storage.store

        def beaten_to_it(self, image, *, replacing):
            with mock.patch.object(Storage, "store", real_store):
                Author.objects.using("other").create(name="Bob")
            return real_store(self, image, replacing=replacing)

        with mock.patch.object(Storage, "store", beaten_to_it):
            with pytest.raises(WriteConflict):
                Author.objects.create(name="Ann")
        assert not connection.replica.locked
        assert names() == stored_names(storage) == ["Bob"]

    def test_retrying_loses_nothing(self, db, storage):
        """Two machines hammering the same object, as real threads."""

        def work(alias):
            try:
                for n in range(10):
                    while True:
                        try:
                            with transaction.atomic(using=alias):
                                Author.objects.using(alias).create(name=f"{alias}{n}")
                            break
                        except WriteConflict:
                            conflicts.append(alias)
            finally:
                connections[alias].close()

        conflicts = []
        threads = [
            threading.Thread(target=work, args=(a,)) for a in ("default", "other")
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        expected = sorted(f"{a}{n}" for a in ("default", "other") for n in range(10))
        assert stored_names(storage) == expected


class TestFailures:
    @pytest.fixture
    def broken_uploads(self, db, storage):
        error = EndpointConnectionError(endpoint_url="s3")
        with mock.patch.object(storage.client, "put_object", side_effect=error):
            yield

    def test_failed_upload_rolls_back(self, db, broken_uploads):
        with pytest.raises(ObjectStorageError), transaction.atomic():
            Author.objects.create(name="Ann")
        assert not Author.objects.exists()
        with pytest.raises(ObjectStorageError):
            Author.objects.create(name="Ann")
        assert not Author.objects.exists()
        assert not connection.replica.locked

    def test_unexpected_error_during_upload_rolls_back(self, db, storage):
        attempts = [KeyboardInterrupt, AssertionError("uploaded it anyway")]
        with mock.patch.object(Storage, "store", side_effect=attempts):
            with pytest.raises(KeyboardInterrupt), transaction.atomic():
                Author.objects.create(name="Ann")
        assert stored_names(storage) == names() == []

    def test_cant_connect_without_the_object_store(self, db, storage):
        error = EndpointConnectionError(endpoint_url="s3")
        with mock.patch.object(storage.client, "get_object", side_effect=error):
            with pytest.raises(ObjectStorageError):
                Author.objects.count()

    def test_crash_between_upload_and_local_commit(self, db, storage):
        """The local file is behind, and its old ETag says so."""
        real_store = Storage.store

        def store_then_die(*args, **kwargs):
            real_store(*args, **kwargs)
            raise SystemExit

        with mock.patch.object(Storage, "store", store_then_die):
            with pytest.raises(SystemExit):
                Author.objects.create(name="Ann")
        assert stored_names(storage) == names() == ["Ann"]

    def test_local_commit_fails_after_upload(self, db, storage):
        """It's in S3, so it counts. Catch up instead of reporting a failure."""

        class FullDisk(sqlite3.Connection):
            def commit(self):
                raise sqlite3.OperationalError("database or disk is full")

        with mock.patch.dict(connection.settings_dict, OPTIONS={"factory": FullDisk}):
            Author.objects.create(name="Ann")
            assert Author.objects.get().name == "Ann"
        assert stored_names(storage) == names() == ["Ann"]

    def test_deleted_local_file_is_downloaded_again(self, db, storage, tmp_path):
        """An empty file must never be mistaken for a current one."""
        Author.objects.create(name="Ann")
        connection.close()
        (tmp_path / "default" / "db.sqlite3").unlink()
        Author.objects.create(name="Bob")
        assert stored_names(storage) == ["Ann", "Bob"]

    def test_deleted_object_isnt_silently_replaced(self, db, storage):
        storage.client.delete_object(**storage.location)
        with pytest.raises(ObjectStorageError, match="has been deleted"):
            Author.objects.count()

    def test_foreign_keys_are_checked_before_upload(self, db):
        with count_calls("store") as store:
            with pytest.raises(IntegrityError), transaction.atomic():
                Book.objects.create(author_id=123)
        store.assert_not_called()
        assert not Book.objects.exists()

    def test_already_broken_foreign_keys_dont_block_writes(self, db, storage):
        with connection.constraint_checks_disabled():
            Book.objects.create(author_id=123)
        Author.objects.create(name="Ann")
        assert stored_names(storage) == ["Ann"]
        with pytest.raises(IntegrityError):
            Book.objects.create(author_id=456)


class TestLocalConcurrency:
    def test_threads_queue_rather_than_conflict(self, db, storage):
        errors = []

        def work(n):
            try:
                Author.objects.create(name=str(n))
            except Exception as e:
                errors.append(e)
            finally:
                connection.close()

        threads = [threading.Thread(target=work, args=(n,)) for n in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert errors == []
        assert stored_names(storage) == [str(n) for n in range(8)]

    def test_reader_isnt_blocked_by_writer(self, db):
        seen = []

        def read():
            seen.append(Author.objects.count())
            connection.close()

        with transaction.atomic():
            Author.objects.create(name="Ann")
            thread = threading.Thread(target=read)
            thread.start()
            thread.join(timeout=3)
        assert seen == [0]

    def test_writer_times_out(self, db):
        errors = []

        def write():
            try:
                Author.objects.create(name="Bob")
            except OperationalError as e:
                errors.append(str(e))
            finally:
                connection.close()

        with mock.patch.dict(connection.settings_dict, OPTIONS={"timeout": 0.1}):
            with transaction.atomic():
                thread = threading.Thread(target=write)
                thread.start()
                thread.join(timeout=5)
        assert errors == ["database is locked"]

    def test_closing_mid_transaction_unlocks(self, db):
        with transaction.atomic():
            Author.objects.create(name="Ann")
            connection.close()
            transaction.set_rollback(True)
        assert names() == []
        Author.objects.create(name="Bob")


class TestRawSQL:
    def test_returning(self, db, storage):
        with connection.cursor() as cursor:
            cursor.execute(
                "INSERT INTO testapp_author (name) VALUES (%s), (%s), (%s), (%s)"
                " RETURNING name",
                ["a", "b", "c", "d"],
            )
            assert cursor.fetchone() == ("a",)
            assert cursor.fetchmany(2) == [("b",), ("c",)]
            assert cursor.fetchall() == [("d",)]
            assert cursor.fetchone() is None
        assert stored_names(storage) == ["a", "b", "c", "d"]

    @pytest.mark.parametrize(
        "prefix",
        ["", "\n  ", "-- SELECT\n", "/* SELECT\n */ ", "WITH x AS (SELECT 1) "],
    )
    def test_writes_are_recognised(self, db, storage, prefix):
        with connection.cursor() as cursor:
            cursor.execute(f"{prefix}INSERT INTO testapp_author (name) VALUES ('Ann')")
        assert stored_names(storage) == ["Ann"]

    def test_with_select(self, db):
        with count_calls("store") as store, connection.cursor() as cursor:
            cursor.execute("WITH x(n) AS (VALUES (1), (2)) SELECT n FROM x")
            assert list(cursor) == [(1,), (2,)]
        store.assert_not_called()

    def test_executemany(self, db, storage):
        with connection.cursor() as cursor:
            cursor.executemany(
                "INSERT INTO testapp_author (name) VALUES (%s)", [["Ann"], ["Bob"]]
            )
        assert stored_names(storage) == ["Ann", "Bob"]

    def test_begin_and_commit(self, db, storage):
        with connection.cursor() as cursor:
            cursor.execute("BEGIN")
            cursor.execute("INSERT INTO testapp_author (name) VALUES ('Ann')")
            assert stored_names(storage) == []
            cursor.execute("COMMIT")
        assert stored_names(storage) == ["Ann"]
        assert not connection.replica.locked

    def test_failed_statement(self, db):
        with connection.cursor() as cursor, pytest.raises(OperationalError):
            cursor.execute("INSERT INTO nope VALUES (1)")
        assert not connection.replica.locked
        Author.objects.create(name="Ann")

    def test_vacuum(self, db):
        with connection.cursor() as cursor:
            cursor.execute("VACUUM")

    def test_executescript_is_refused(self, db):
        with connection.cursor() as cursor, pytest.raises(NotSupportedError):
            cursor.executescript("DELETE FROM testapp_author")

    def test_manual_transactions(self, db, storage):
        transaction.set_autocommit(False)
        try:
            Author.objects.create(name="Ann")
            assert stored_names(storage) == []
            transaction.commit()
            assert stored_names(storage) == ["Ann"]
            Author.objects.create(name="Bob")
            transaction.rollback()
            with transaction.atomic():
                Author.objects.create(name="Cat")
        finally:
            transaction.set_autocommit(True)
        assert stored_names(storage) == ["Ann", "Cat"]


class TestDjango:
    def test_schema_changes(self, db, storage):
        with connection.schema_editor() as editor:
            editor.alter_db_table(Author, "testapp_author", "renamed")
        with closing(load(storage.fetch().image)) as conn:
            assert conn.execute("SELECT * FROM renamed").fetchall() == []

    @pytest.mark.parametrize("on_disk", [False, True])
    def test_test_databases_never_touch_the_object(
        self, db, storage, tmp_path, on_disk
    ):
        before = storage.fetch().etag
        settings = connection.settings_dict
        name = tmp_path / "test.sqlite3" if on_disk else None
        old_name = settings["NAME"]
        with mock.patch.dict(settings["TEST"], NAME=name):
            connection.creation.create_test_db(verbosity=0, autoclobber=True)
            try:
                Author.objects.create(name="Test")
                assert connection.replica is None
            finally:
                connection.creation.destroy_test_db(old_name, verbosity=0)
        assert storage.fetch().etag == before

    def test_switched_off(self, db, tmp_path):
        with mock.patch.dict(
            connection.settings_dict, NAME=tmp_path / "local", OBJECT_STORAGE=None
        ):
            with connection.cursor() as cursor:
                cursor.execute("CREATE TABLE t (id)")
            connection.close()

    def test_persistent_connections_are_refused(self, db):
        with mock.patch.dict(connection.settings_dict, CONN_MAX_AGE=None):
            with pytest.raises(ImproperlyConfigured, match="CONN_MAX_AGE"):
                connection.ensure_connection()

    def test_settings_are_required(self, db):
        with mock.patch.dict(connection.settings_dict):
            del connection.settings_dict["OBJECT_STORAGE"]
            with pytest.raises(ImproperlyConfigured, match="OBJECT_STORAGE"):
                connection.ensure_connection()


class TestRestore:
    def test_restore(self, db, storage, capsys):
        Author.objects.create(name="Ann")
        good = next(storage.versions())["VersionId"]
        Author.objects.all().delete()

        call_command("object_storage", "versions")
        lines = capsys.readouterr().out.splitlines()
        assert "(current)" in lines[0]
        assert lines[1].startswith(good)

        call_command("object_storage", "restore", good)
        assert names() == names("other") == ["Ann"]

    def test_restore_after_delete(self, db, storage):
        Author.objects.create(name="Ann")
        good = next(storage.versions())["VersionId"]
        storage.client.delete_object(**storage.location)
        call_command("object_storage", "restore", good)
        assert names() == ["Ann"]

    def test_corrupt_version_is_refused(self, db, storage):
        etag = storage.store(b"junk" * 1000, replacing=storage.fetch().etag)
        junk = next(storage.versions())["VersionId"]
        with pytest.raises(CommandError, match="isn't a SQLite database"):
            call_command("object_storage", "restore", junk)
        assert storage.fetch().etag == etag
