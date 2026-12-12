"""Command-line entry point: ``todo <command>``.

One-off and scheduled jobs live here, so any scheduler can run them: Compose
(``docker compose run``), a Kubernetes CronJob, or EventBridge on ECS.
"""

import os
from datetime import timedelta
from pathlib import Path

import typer

from todo_app.config import get_settings
from todo_app.logs import configure_logging

app = typer.Typer(no_args_is_help=True, help="todo-app operations.")
# Where alembic.ini and migrations/ live: the image's working directory.
ROOT = Path(os.environ.get("TODO_APP_ROOT", Path.cwd()))


@app.callback()
def _setup() -> None:
    settings = get_settings()
    configure_logging(level=settings.log_level, json=settings.log_json)


@app.command()
def migrate(revision: str = "head") -> None:
    """Apply database migrations (Alembic) up to REVISION."""
    from alembic import command  # noqa: PLC0415
    from alembic.config import Config  # noqa: PLC0415

    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(ROOT / "migrations"))
    command.upgrade(config, revision)


@app.command("enqueue-due-syncs")
def enqueue_due_syncs() -> None:
    """Create sync jobs for sources that are due (the scheduler's job)."""
    from todo_app.entrypoints.worker.runtime import runtime, shutdown  # noqa: PLC0415
    from todo_app.services import sources  # noqa: PLC0415

    settings = get_settings()
    rt = runtime()
    try:
        count = rt.run(
            sources.enqueue_due_syncs(
                rt.resources.uow_factory,
                rt.resources.publisher,
                interval=timedelta(minutes=settings.sync_interval_minutes),
                max_attempts=settings.job_max_attempts,
                grace=timedelta(seconds=settings.job_publish_grace_s),
            )
        )
    finally:
        shutdown()
    typer.echo(f"enqueued {count} syncs")


@app.command()
def sweep() -> None:
    """Re-publish lost jobs and release jobs whose worker died."""
    from todo_app.entrypoints.worker.runtime import runtime, shutdown  # noqa: PLC0415
    from todo_app.services import jobs  # noqa: PLC0415

    rt = runtime()
    try:
        result = rt.run(
            jobs.sweep(
                rt.resources.uow_factory,
                rt.resources.publisher,
                requeue_after=timedelta(seconds=rt.settings.job_requeue_after_s),
            )
        )
    finally:
        shutdown()
    typer.echo(f"released {result.released}, published {result.published}")


if __name__ == "__main__":
    app()
