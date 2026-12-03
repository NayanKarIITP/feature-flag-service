from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    database_url: str = "postgresql://flags:flags_dev_password@localhost:5432/flags"
    redis_url: str = "redis://localhost:6379/0"
    cache_ttl_seconds: int = 300
    # Fail fast when Redis is unreachable so requests degrade to Postgres quickly.
    redis_socket_timeout_seconds: float = 0.5
    instance_id: str = "api-local"
    bootstrap_admin_key: str | None = None

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")


settings = Settings()
