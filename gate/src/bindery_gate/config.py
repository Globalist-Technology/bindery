from functools import lru_cache

from pydantic import BaseModel, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class OdooSettings(BaseModel):
    url: str
    database: str
    login: str
    api_key: SecretStr
    timeout: float = 30.0


class Settings(BaseSettings):
    odoo: OdooSettings
    tokens: dict[str, SecretStr] = {}
    redis_url: str = 'redis://localhost:6379/0'
    database_url: str | None = None
    inbox_retention_days: int = 14
    inbox_max_bytes: int = 1_000_000
    inbox_sweep_seconds: int = 60
    connectors: dict[str, dict[str, str]] = {}
    config_ttl: int = 60
    lock_ttl: int = 300

    model_config = SettingsConfigDict(
        env_prefix='BINDERY_',
        env_nested_delimiter='__',
        env_file='.env',
        extra='ignore',
    )

    def connector_settings(self, backend_code: str) -> dict[str, str]:
        return self.connectors.get(backend_code.lower(), {})


@lru_cache
def get_settings() -> Settings:
    return Settings()
