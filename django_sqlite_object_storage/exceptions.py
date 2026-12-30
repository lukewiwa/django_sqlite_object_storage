from django.db.utils import OperationalError


class ObjectStorageError(OperationalError):
    """The object store refused a request or couldn't be reached."""


class WriteConflict(ObjectStorageError):
    """
    Someone else wrote to the database first. The transaction has been rolled
    back, so it's safe to run the whole thing again.
    """
