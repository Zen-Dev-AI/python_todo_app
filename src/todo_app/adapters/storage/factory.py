"""Picks the storage backend from the settings, for the API and the workers."""

from todo_app.adapters.storage.local import LocalFileStorage
from todo_app.adapters.storage.s3 import S3FileStorage
from todo_app.config import Settings


def build_storage(settings: Settings) -> LocalFileStorage | S3FileStorage:
    if settings.storage_backend == "local":
        return LocalFileStorage(settings.storage_dir)
    assert settings.s3_bucket, "checked by Settings"
    return S3FileStorage(
        settings.s3_bucket, endpoint_url=settings.s3_endpoint_url or None
    )
