"""A tiny Django app for the tests to drive, running inside Lambda."""

import os
import random
import time
import uuid
from pathlib import Path

import django
from django.conf import settings

settings.configure(
    USE_TZ=True,
    INSTALLED_APPS=["django_sqlite_object_storage", "tests.testapp"],
    DEFAULT_AUTO_FIELD="django.db.models.BigAutoField",
    DATABASES={
        "default": {
            "ENGINE": "django_sqlite_object_storage",
            "NAME": "unset",
            "OBJECT_STORAGE": {"BUCKET": os.environ["BUCKET"]},
        }
    },
)
django.setup()

from django.core.management import call_command  # noqa: E402
from django.db import connection, transaction  # noqa: E402

from django_sqlite_object_storage.exceptions import WriteConflict  # noqa: E402
from django_sqlite_object_storage.storage import Storage  # noqa: E402
from tests.testapp.models import Author  # noqa: E402

# Different for every Lambda instance.
INSTANCE = uuid.uuid4().hex


def migrate():
    call_command("migrate", run_syncdb=True, verbosity=0)


def names():
    return sorted(Author.objects.values_list("name", flat=True))


def create(name, hold=0):
    with transaction.atomic():
        Author.objects.create(name=name)
        time.sleep(hold)


def create_all(names):
    """One transaction each, retrying conflicts. Returns how many there were."""
    conflicts = 0
    for name in names:
        while True:
            try:
                create(name)
                break
            except WriteConflict:
                conflicts += 1
                time.sleep(random.uniform(0, 0.5))
    return conflicts


def versions():
    options = connection.settings_dict["OBJECT_STORAGE"]
    return [v["VersionId"] for v in Storage.from_settings(options, "").versions()]


def restore(version_id):
    call_command("object_storage", "restore", version_id)


ACTIONS = {
    f.__name__: f for f in (migrate, names, create, create_all, versions, restore)
}


def handler(event, context):
    path = Path("/tmp", event["key"])
    path.parent.mkdir(parents=True, exist_ok=True)
    connection.settings_dict["NAME"] = path
    connection.settings_dict["OBJECT_STORAGE"]["KEY"] = event["key"]
    started = time.perf_counter()
    try:
        result = ACTIONS[event["action"]](**event.get("args", {}))
    finally:
        connection.close()
    return {
        "result": result,
        "instance": INSTANCE,
        "ms": round((time.perf_counter() - started) * 1000),
    }
