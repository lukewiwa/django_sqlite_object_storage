"""
What RustFS can't tell us: that the documented IAM policy is enough, and that
separate Lambda instances behave. Run with `make test-aws`.
"""

import json
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import boto3
import pytest
from botocore.config import Config

FUNCTION = "django-sqlite-object-storage-test"
PACKAGE = Path(__file__).parent / "build" / "lambda.zip"


class LambdaError(Exception):
    """str() is the name of the exception raised in the Lambda."""


@pytest.fixture(scope="session")
def client():
    # Don't let boto invoke twice behind our back.
    config = Config(read_timeout=60, retries={"total_max_attempts": 1})
    client = boto3.client("lambda", config=config)
    client.update_function_code(FunctionName=FUNCTION, ZipFile=PACKAGE.read_bytes())
    client.get_waiter("function_updated_v2").wait(FunctionName=FUNCTION)
    return client


@pytest.fixture
def key():
    return f"runs/{uuid.uuid4().hex}/db.sqlite3"


@pytest.fixture
def invoke(client, key):
    def invoke(action, *, key=key, **args):
        event = {"key": key, "action": action, "args": args}
        response = client.invoke(FunctionName=FUNCTION, Payload=json.dumps(event))
        payload = json.load(response["Payload"])
        if "FunctionError" in response:
            print(f"{action:>10}  {payload['errorType']}: {payload['errorMessage']}")
            raise LambdaError(payload["errorType"])
        print(f"{action:>10}  {payload['ms']:>6} ms  on {payload['instance'][:8]}")
        return payload

    return invoke


@pytest.fixture
def db(invoke):
    invoke("migrate")


def test_starts_from_an_empty_bucket(invoke):
    invoke("migrate")
    assert invoke("names")["result"] == []


def test_cant_reach_other_objects(invoke):
    with pytest.raises(LambdaError, match="ObjectStorageError"):
        invoke("names", key=f"elsewhere/{uuid.uuid4().hex}")


def test_overlapping_writes_conflict(db, invoke):
    def write(name):
        try:
            invoke("create", name=name, hold=8)
            return name
        except LambdaError as e:
            return str(e)

    # Holding each transaction open keeps both instances busy and overlapping,
    # even if one has to cold start.
    with ThreadPoolExecutor() as pool:
        results = list(pool.map(write, ["Ann", "Bob"]))
    assert results.count("WriteConflict") == 1
    winner = next(r for r in results if r != "WriteConflict")
    assert invoke("names")["result"] == [winner]


def test_retrying_loses_nothing(db, invoke):
    batches = [[f"{writer}-{n}" for n in range(4)] for writer in range(4)]
    with ThreadPoolExecutor() as pool:
        results = list(pool.map(lambda b: invoke("create_all", names=b), batches))
    print("conflicts:", sum(r["result"] for r in results))
    assert len({r["instance"] for r in results}) > 1
    assert invoke("names")["result"] == sorted(sum(batches, []))


def test_restore(db, invoke):
    invoke("create", name="Ann")
    good = invoke("versions")["result"][0]
    invoke("create", name="Mistake")
    invoke("restore", version_id=good)
    assert invoke("names")["result"] == ["Ann"]
