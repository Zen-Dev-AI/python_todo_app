"""Settings, read once from the environment.

Every process (API, workers, beat, CLI) is configured only through environment
variables prefixed with ``TODO_``, so the same image runs anywhere: Compose,
ECS or Kubernetes. A local ``.env`` file is read too, for convenience.
"""

from functools import lru_cache
from pathlib import Path
from typing import Literal, Self

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Application settings. Field names map to ``TODO_<NAME>`` variables."""

    model_config = SettingsConfigDict(
        env_prefix="TODO_",
        env_file=".env",
        extra="ignore",
        frozen=True,
    )

    env: Literal["dev", "test", "prod"] = "dev"
    service_name: str = "todo-api"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    log_json: bool = True

    # Postgres. One URL for the async app and the sync Alembic / CLI code:
    # psycopg 3 supports both.
    database_url: str = "postgresql+psycopg://todo:todo@localhost:5434/todo"
    db_pool_size: int = Field(default=5, ge=1)
    db_max_overflow: int = Field(default=5, ge=0)
    db_pool_timeout_s: float = Field(default=5.0, gt=0)
    db_statement_timeout_ms: int = Field(default=10_000, gt=0)

    # Redis (Celery broker).
    redis_url: str = "redis://localhost:6380/0"
    broker_publish_timeout_s: float = Field(default=2.0, gt=0)
    # Redis gives an unacknowledged message to another worker after this long.
    # Must exceed every task's hard time limit (checked below).
    broker_visibility_timeout_s: int = Field(default=3600, gt=0)

    # Uploads. "local" is a directory every process must share, so one machine;
    # "s3" is a bucket. S3 credentials and region aren't settings: the AWS SDK
    # finds them itself (environment, profile, IAM role).
    storage_backend: Literal["local", "s3"] = "local"
    storage_dir: Path = Path("data/uploads")
    s3_bucket: str | None = None
    # Only for S3-compatible servers, such as the one in compose.s3.yaml.
    s3_endpoint_url: str | None = None
    max_upload_bytes: int = Field(default=20 * 1024 * 1024, gt=0)

    # PDFs only (a DOCX has no fixed pages). Checked by the parse worker before
    # Docling runs; at ~1.6 s/page it keeps a parse well inside its time limit.
    max_document_pages: int = Field(default=50, ge=1)

    # Jobs.
    job_max_attempts: int = Field(default=3, ge=1)
    job_publish_grace_s: int = Field(default=30, ge=0)
    # Parse workers load Docling's models when each process starts, so the
    # parse time limit measures parsing, not model loading.
    worker_preload_parser: bool = False
    # A job "queued" this long without being claimed is published again: its
    # message was probably lost (Redis restarted without persistence).
    job_requeue_after_s: int = Field(default=600, ge=60)
    # Soft: Celery raises SoftTimeLimitExceeded; the job body's own deadline
    # is 5 s earlier (worker/tasks.py). Hard: Celery kills the process.
    parse_soft_time_limit_s: int = Field(default=300, ge=10)
    parse_time_limit_s: int = 360
    sync_soft_time_limit_s: int = Field(default=120, ge=10)
    sync_time_limit_s: int = 150

    # GitHub sync.
    github_api_url: str = "https://api.github.com"
    github_token: SecretStr | None = None
    github_timeout_s: float = Field(default=10.0, gt=0)
    github_sync_timeout_s: float = Field(default=90.0, gt=0)
    sync_interval_minutes: int = Field(default=15, ge=1)

    # OpenTelemetry.
    otel_enabled: bool = False
    otel_endpoint: str = "http://localhost:4318"
    # Share of traces kept, decided at the root span and followed by every
    # service in the trace. Spans cost API CPU (see docs/load-test.md).
    otel_trace_sample_ratio: float = Field(default=1.0, ge=0, le=1)

    @model_validator(mode="after")
    def _check_storage(self) -> Self:
        if self.storage_backend == "s3" and not self.s3_bucket:
            msg = "TODO_STORAGE_BACKEND=s3 needs TODO_S3_BUCKET"
            raise ValueError(msg)
        return self

    @model_validator(mode="after")
    def _check_time_limits(self) -> Self:
        """soft < hard < visibility timeout, for every task.

        A redelivered message only proves its worker died (so a redelivery may
        take over the job) if no live task can hold a message that long.
        """
        for name, soft, hard in (
            ("parse", self.parse_soft_time_limit_s, self.parse_time_limit_s),
            ("sync", self.sync_soft_time_limit_s, self.sync_time_limit_s),
        ):
            if not soft < hard:
                msg = f"{name}: soft time limit {soft}s must be below the hard {hard}s"
                raise ValueError(msg)
            if hard >= self.broker_visibility_timeout_s:
                msg = (
                    f"{name}: time limit {hard}s must be below the broker "
                    f"visibility timeout {self.broker_visibility_timeout_s}s"
                )
                raise ValueError(msg)
        return self


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return the process-wide settings, read from the environment on first use."""
    return Settings()
