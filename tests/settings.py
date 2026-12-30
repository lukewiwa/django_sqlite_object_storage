import os

SECRET_KEY = "test"
USE_TZ = True
INSTALLED_APPS = ["django_sqlite_object_storage", "tests.testapp"]
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

BUCKET = "django-sqlite-object-storage-tests"
CLIENT = {
    "endpoint_url": os.getenv("S3_ENDPOINT_URL", "http://localhost:9000"),
    "aws_access_key_id": os.getenv("S3_ACCESS_KEY_ID", "rustfsadmin"),
    "aws_secret_access_key": os.getenv("S3_SECRET_ACCESS_KEY", "rustfsadmin"),
    "region_name": "us-east-1",
}


def host():
    # NAME and KEY are filled in for each test.
    return {
        "ENGINE": "django_sqlite_object_storage",
        "NAME": "unset",
        "OBJECT_STORAGE": {"BUCKET": BUCKET, "CLIENT": CLIENT},
    }


# "default" and "other" stand in for two machines sharing one object.
DATABASES = {"default": host(), "other": host()}
