"""Celery worker and beat entry point.

    celery -A todo_app.entrypoints.worker worker -Q parse --concurrency 2
    celery -A todo_app.entrypoints.worker worker -Q sync --concurrency 4
    celery -A todo_app.entrypoints.worker beat

Celery finds the ``app`` attribute of this module.
"""

from todo_app.entrypoints.worker.tasks import app

__all__ = ["app"]
