"""The S3 half: one object, read and written conditionally on its ETag."""

import logging
import os
import shutil
import threading
import uuid
from dataclasses import dataclass, field

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError
from django.core.exceptions import ImproperlyConfigured

from .exceptions import ObjectStorageError, WriteConflict

logger = logging.getLogger(__name__)

COMMIT_ID = "commit-id"
CHUNK = 1 << 20
DEFAULT_CLIENT_CONFIG = Config(
    connect_timeout=5,
    read_timeout=30,
    retries={"mode": "standard", "max_attempts": 3},
)

_clients = {}
_clients_lock = threading.Lock()


def get_client(options):
    """
    Building a client is slow and using one is thread safe, so share them. The
    pid is in the key because a forked child mustn't reuse its parent's sockets.
    """
    key = (os.getpid(), repr(sorted(options.items())))
    with _clients_lock:
        if key not in _clients:
            config = DEFAULT_CLIENT_CONFIG.merge(options.get("config") or Config())
            _clients[key] = boto3.client("s3", **{**options, "config": config})
        return _clients[key]


@dataclass(frozen=True)
class Snapshot:
    image: bytes | None
    etag: str


@dataclass(frozen=True)
class Storage:
    bucket: str
    key: str
    client_options: dict = field(default_factory=dict)
    put_options: dict = field(default_factory=dict)

    @classmethod
    def from_settings(cls, options, default_key):
        unknown = options.keys() - {"BUCKET", "KEY", "CLIENT", "PUT"}
        if unknown:
            raise ImproperlyConfigured(
                f"Unknown OBJECT_STORAGE settings: {', '.join(sorted(unknown))}"
            )
        if not options.get("BUCKET"):
            raise ImproperlyConfigured("OBJECT_STORAGE needs a BUCKET.")
        return cls(
            bucket=options["BUCKET"],
            key=options.get("KEY") or default_key,
            client_options=options.get("CLIENT") or {},
            put_options=options.get("PUT") or {},
        )

    def __str__(self):
        return f"s3://{self.bucket}/{self.key}"

    @property
    def client(self):
        return get_client(self.client_options)

    @property
    def location(self):
        return {"Bucket": self.bucket, "Key": self.key}

    def fetch(self, *, unless=None, version_id=None):
        """
        Download the database into memory. Returns None if there isn't one, or
        raises NotModified if its ETag still matches `unless`.
        """
        return self._get(lambda body: body.read(), unless=unless, version_id=version_id)

    def download(self, path, *, unless=None):
        """
        Like fetch(), but streams the database into the file at `path` and
        returns a Snapshot with no image, so it never all sits in memory.
        """

        def save(body):
            with open(path, "wb") as f:
                shutil.copyfileobj(body, f, CHUNK)

        return self._get(save, unless=unless)

    def _get(self, read, *, unless=None, version_id=None):
        params = dict(self.location)
        if unless:
            params["IfNoneMatch"] = unless
        if version_id:
            params["VersionId"] = version_id
        try:
            response = self.client.get_object(**params)
            return Snapshot(read(response["Body"]), response["ETag"])
        except ClientError as e:
            status = e.response["ResponseMetadata"]["HTTPStatusCode"]
            if status == 304:
                raise NotModified from e
            if e.response["Error"]["Code"] == "NoSuchKey":
                return None
            raise ObjectStorageError(f"Couldn't download {self}: {e}") from e
        except BotoCoreError as e:
            raise ObjectStorageError(f"Couldn't download {self}: {e}") from e

    def store(self, image, *, replacing):
        """
        Upload the database, but only over the version it was based on.
        `replacing` is that version's ETag, or None if there wasn't one.
        """
        commit_id = uuid.uuid4().hex
        params = {
            "ContentType": "application/vnd.sqlite3",
            **self.put_options,
            **self.location,
            "Body": image,
            "Metadata": {**self.put_options.get("Metadata", {}), COMMIT_ID: commit_id},
        }
        params.update({"IfMatch": replacing} if replacing else {"IfNoneMatch": "*"})
        try:
            return self.client.put_object(**params)["ETag"]
        except (BotoCoreError, ClientError) as e:
            # An upload can land and only its response go missing. boto then
            # retries it and gets a 412 for clashing with itself.
            if etag := self._etag_if_ours(commit_id):
                logger.info("Upload to %s landed despite: %s", self, e)
                return etag
            if isinstance(e, ClientError) and (
                # 404 is If-Match against an object that's been deleted.
                e.response["ResponseMetadata"]["HTTPStatusCode"] in (409, 412)
                or e.response["Error"]["Code"] == "NoSuchKey"
            ):
                raise WriteConflict(
                    f"{self} was changed by someone else during this transaction."
                ) from e
            raise ObjectStorageError(f"Couldn't upload {self}: {e}") from e

    def _etag_if_ours(self, commit_id):
        try:
            head = self.client.head_object(**self.location)
        except (BotoCoreError, ClientError):
            return None
        return head["ETag"] if head["Metadata"].get(COMMIT_ID) == commit_id else None

    def versions(self):
        """Every stored version, newest first. Needs versioning on the bucket."""
        pages = self.client.get_paginator("list_object_versions").paginate(
            Bucket=self.bucket, Prefix=self.key
        )
        try:
            for page in pages:
                for version in page.get("Versions", []):
                    if version["Key"] == self.key:
                        yield version
        except (BotoCoreError, ClientError) as e:
            raise ObjectStorageError(f"Couldn't list versions of {self}: {e}") from e


class NotModified(Exception):
    """The local copy is already current."""
