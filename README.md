# Django SQLite Object Storage

Keeps your Django SQLite database in S3. Made for small, read-heavy apps on Lambda, where you want a real database without paying for one.

- **Saved means saved.** The upload to S3 is the commit. If it fails, the transaction rolls back and you get an error.
- **Writers can't clobber each other.** Uploads only succeed over the version they were based on. The loser gets a `WriteConflict` and can retry.
- **Reads are cheap.** Each connection asks S3 if anything's changed and only downloads if it has.

## Is this for you?

Every write uploads the whole database, and only one writer wins at a time. That's fine for tens of megabytes and the odd write. If you've got lots of concurrent writes, or a database too big to upload on each one, use Postgres.

## Usage

Needs Python 3.11+, Django 5.2+, and Linux or macOS.

```python
INSTALLED_APPS = [
    # ...
    "django_sqlite_object_storage",  # for the management command
]

DATABASES = {
    "default": {
        "ENGINE": "django_sqlite_object_storage",
        "NAME": "/tmp/db.sqlite3",
        "OBJECT_STORAGE": {
            "BUCKET": "my-bucket",
        },
    }
}
```

There are no credentials there on purpose. boto3 finds your Lambda or ECS role, or your local AWS profile, by itself.

| `OBJECT_STORAGE` | |
|---|---|
| `BUCKET` | Required |
| `KEY` | Object key. Defaults to the filename in `NAME` |
| `CLIENT` | Extra arguments for `boto3.client("s3", ...)`, such as `region_name`, `endpoint_url` or `config` |
| `PUT` | Extra arguments for each `put_object`, such as `ServerSideEncryption` and `SSEKMSKeyId` |

Set `OBJECT_STORAGE` to `None` for plain local SQLite, which is handy in development. Test databases never touch S3.

### Retrying conflicts

```python
from django.db import transaction
from django_sqlite_object_storage.exceptions import WriteConflict

for attempt in range(3):
    try:
        with transaction.atomic():
            ...
        break
    except WriteConflict:
        if attempt == 2:
            raise
```

Each attempt starts from the latest data. Retry the whole transaction, including any reads it depends on. With `ATOMIC_REQUESTS` the conflict surfaces after your view returns, so you can't catch it there.

## AWS setup

**Turn on bucket versioning.** Every commit then becomes a restore point:

```shell
manage.py object_storage versions
manage.py object_storage restore <version-id>
```

Every commit also stores a full copy, so add a lifecycle rule to expire noncurrent versions.

**IAM policy:**

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Effect": "Allow",
      "Action": ["s3:GetObject", "s3:PutObject"],
      "Resource": "arn:aws:s3:::my-bucket/db.sqlite3"
    },
    {
      "Effect": "Allow",
      "Action": "s3:ListBucket",
      "Resource": "arn:aws:s3:::my-bucket"
    }
  ]
}
```

Don't skip `s3:ListBucket`. Without it S3 says "access denied" instead of "not found", and a new database can't be created. The management command also needs `s3:ListBucketVersions` on the bucket and `s3:GetObjectVersion` on the object. With your own KMS key, add `kms:Decrypt` and `kms:GenerateDataKey`.

**Lambda:** give `/tmp` and memory room for a few copies of the database, since it's held in memory while uploading and downloading. Put the bucket in the same region.

## How it works

1. On connect, a conditional `GET` (`If-None-Match`) refreshes the local file if S3 has a newer version.
2. Before a transaction starts, the same check runs again, unless the connection is brand new.
3. At commit, the database, including the uncommitted changes, goes up in a conditional `PUT` (`If-Match`).
4. Once S3 accepts it, the local commit happens.

Writes outside `atomic()` go through the same steps, one upload each, so wrap related writes together.

If an upload's response gets lost, the backend checks a commit ID in the object's metadata to see whether it landed.

## Gotchas

- **The local file is a cache.** Writes made to it with `dbshell` or `sqlite3` aren't uploaded, and may vanish.
- **`CONN_MAX_AGE` has to stay at 0.** Connecting is what refreshes your reads. Long-running processes should call `close_old_connections()` between jobs.
- **`atomic()` blocks queue up on one machine**, even read-only ones. The wait is `OPTIONS["timeout"]`, 5 seconds by default.
- **An error doesn't always mean it wasn't saved.** If S3 drops out mid-upload and can't be asked afterwards, there's no way to know. The next connection will show whatever S3 has.
- **`executescript()` is refused**, because it commits behind Django's back.
- **Leave room for two copies.** Downloads stream to disk next to the database, so the disk needs twice its size. Each write briefly holds two copies in memory, on top of your app. On a 512 MB Lambda, a 100 MB database works, with each upload taking about 1.3 seconds.

## Upgrading from 0.1

The `SQLITE_OBJECT_STORAGE_*` settings are gone. Bucket name becomes `BUCKET`, and the endpoint and keys go in `CLIENT` as `endpoint_url`, `aws_access_key_id` and `aws_secret_access_key`. The object itself doesn't change.

## Development

```shell
make test      # starts RustFS in Docker and runs the tests against it
make test-all  # the same, on every supported Python and Django
```

There are also a few tests that run on real Lambda and S3. See [aws/README.md](aws/README.md).
