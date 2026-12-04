from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    database_url: str = "postgresql://flags:flags_dev_password@localhost:5432/flags"
    # "" / "none" / "disabled" = single-instance mode without Redis (one instance only).
    redis_url: str = "redis://localhost:6379/0"
    cache_ttl_seconds: int = 300
    # Fail fast when Redis is unreachable so requests degrade to Postgres quickly.
    redis_socket_timeout_seconds: float = 0.5
    instance_id: str = "api-local"
    bootstrap_admin_key: str | None = None

    # Observability
    log_level: str = "INFO"
    log_format: str = "json"  # "json" or "text"

    # Hardening
    sdk_rate_limit_per_second: float = 500.0  # per SDK key, per instance; 0 disables
    sdk_rate_limit_burst: int = 1000
    max_request_body_bytes: int = 512 * 1024

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")


settings = Settings()
