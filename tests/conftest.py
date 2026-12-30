import os
import uuid

import django
import pytest
from botocore.exceptions import ClientError

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tests.settings")
django.setup()

from django.core.management import call_command  # noqa: E402
from django.db import connections  # noqa: E402

from django_sqlite_object_storage.storage import Storage, get_client  # noqa: E402
from tests.settings import BUCKET, CLIENT  # noqa: E402


@pytest.fixture(scope="session")
def s3():
    client = get_client(CLIENT)
    try:
        client.create_bucket(Bucket=BUCKET)
    except ClientError as e:
        if e.response["Error"]["Code"] != "BucketAlreadyOwnedByYou":
            raise
    client.put_bucket_versioning(
        Bucket=BUCKET, VersioningConfiguration={"Status": "Enabled"}
    )
    return client


@pytest.fixture
def storage(s3):
    return Storage(BUCKET, f"{uuid.uuid4().hex}.sqlite3", CLIENT)


@pytest.fixture
def hosts(storage, tmp_path):
    """Two machines with empty disks, pointed at an object that doesn't exist."""
    for alias in connections:
        directory = tmp_path / alias
        directory.mkdir()
        settings = connections[alias].settings_dict
        settings["NAME"] = directory / "db.sqlite3"
        settings["OBJECT_STORAGE"] = {
            "BUCKET": storage.bucket,
            "KEY": storage.key,
            "CLIENT": CLIENT,
        }
    yield connections
    connections.close_all()


@pytest.fixture
def db(hosts):
    """As above, with the tables created and nobody connected."""
    call_command("migrate", run_syncdb=True, verbosity=0)
    hosts.close_all()
    return hosts
