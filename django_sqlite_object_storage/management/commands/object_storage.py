import sqlite3
from contextlib import closing
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError
from django.db import DEFAULT_DB_ALIAS, connections

from django_sqlite_object_storage.replica import load
from django_sqlite_object_storage.storage import Storage


class Command(BaseCommand):
    help = "List and restore old versions of the database. Needs bucket versioning."
    requires_system_checks = []

    def add_arguments(self, parser):
        parser.add_argument("--database", default=DEFAULT_DB_ALIAS)
        commands = parser.add_subparsers(dest="action", required=True)
        commands.add_parser("versions", help="List stored versions, newest first.")
        restore = commands.add_parser("restore", help="Make an old version current.")
        restore.add_argument("version_id")

    def handle(self, *, database, action, **options):
        # Talks to S3 directly, so it still works if the current version is
        # broken or deleted.
        settings = connections[database].settings_dict
        if not settings.get("OBJECT_STORAGE"):
            raise CommandError(f"Database '{database}' isn't in object storage.")
        storage = Storage.from_settings(
            settings["OBJECT_STORAGE"], default_key=Path(settings["NAME"]).name
        )
        if action == "versions":
            self.versions(storage)
        else:
            self.restore(storage, options["version_id"])

    def versions(self, storage):
        for version in storage.versions():
            self.stdout.write(
                f"{version['VersionId']}  {version['LastModified']:%Y-%m-%d %H:%M:%S}  "
                f"{version['Size']:>12,} bytes"
                f"{'  (current)' if version['IsLatest'] else ''}"
            )

    def restore(self, storage, version_id):
        current = storage.fetch()
        old = storage.fetch(version_id=version_id)
        if old is None:
            raise CommandError(f"{storage} has no version {version_id}.")
        try:
            with closing(load(old.image)) as conn:
                (result,) = conn.execute("PRAGMA quick_check").fetchone()
        except sqlite3.DatabaseError as e:
            raise CommandError(f"Version {version_id} isn't a SQLite database.") from e
        if result != "ok":
            raise CommandError(f"Version {version_id} is corrupt: {result}")
        storage.store(old.image, replacing=current and current.etag)
        self.stdout.write(self.style.SUCCESS(f"Restored {storage} to {version_id}."))
