from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from zoj_lsp_auth import normalized_origin


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="LSP_", extra="ignore", hide_input_in_errors=True)

    enabled: bool = False
    env: Literal["development", "production"] = "development"
    monitor_secret: SecretStr | None = None
    issuer_keys: dict[str, SecretStr] = Field(default_factory=dict)
    issuer_origins: dict[str, str] = Field(default_factory=dict)
    manifest_path: Path = Path("/etc/zoj-lsp/qualified-profiles.json")
    state_dir: Path = Path("data/lsp")
    container_runtime: Literal["runsc", "runc"] = "runsc"
    docker_binary: str = "/usr/bin/docker"
    max_sessions: int = Field(default=8, ge=1, le=128)
    max_waiting: int = Field(default=64, ge=0, le=128)
    max_wait_seconds: int = Field(default=300, ge=10, le=900)
    reclaim_idle_seconds: int = Field(default=60, ge=60, le=600)
    max_pending_auth: int = Field(default=16, ge=1, le=128)
    max_account_sessions: int = Field(default=2, ge=1, le=8)
    max_reserved_memory_mb: int = Field(default=8192, ge=512, le=131072)
    combined_memory_mb: int = Field(default=0, ge=0, le=131072)
    warm_engines: dict[str, int] = Field(default_factory=dict)
    warm_profiles: dict[str, int] = Field(default_factory=dict)
    max_warm_memory_mb: int = Field(default=0, ge=0, le=65536)
    warm_parallelism: int = Field(default=2, ge=1, le=8)
    max_replay_entries: int = Field(default=4096, ge=8, le=100000)
    idle_seconds: int = Field(default=120, ge=10, le=600)
    max_session_seconds: int = Field(default=1800, ge=60, le=7200)
    first_message_seconds: int = Field(default=5, ge=1, le=10)
    request_timeout_seconds: int = Field(default=15, ge=1, le=60)
    max_pending_requests: int = Field(default=16, ge=1, le=64)
    messages_per_second: int = Field(default=30, ge=5, le=100)
    bytes_per_second: int = Field(default=4 * 1024**2, ge=1024**2, le=16 * 1024**2)

    @model_validator(mode="after")
    def validate_settings(self):
        if self.combined_memory_mb and self.combined_memory_mb < max(
                self.max_reserved_memory_mb, self.max_warm_memory_mb):
            raise ValueError("Combined memory must cover each individual reserve")
        if self.warm_profiles and self.warm_engines:
            raise ValueError("Choose either warm engines or legacy warm profiles")
        if set(self.issuer_keys) - {"contest", "problems"} or set(self.issuer_origins) - {"contest", "problems"}:
            raise ValueError("Only Contest and Problems can issue LSP tickets")
        keys = [value.get_secret_value() for value in self.issuer_keys.values()]
        if any(len(value.encode()) < 32 for value in keys) or len(set(keys)) != len(keys):
            raise ValueError("Each LSP issuer requires its own secret of at least 32 bytes")
        if self.monitor_secret is not None:
            secret = self.monitor_secret.get_secret_value()
            if len(secret) < 32 or not secret.isascii() or secret in keys:
                raise ValueError("Use a dedicated monitoring secret of at least 32 ASCII characters")
        for value in self.issuer_origins.values():
            if normalized_origin(value) != value:
                raise ValueError("LSP issuer origins must use their exact canonical origin")
            if self.env == "production" and not value.startswith("https://"):
                raise ValueError("Production LSP issuer origins require HTTPS")
        if self.enabled and (not self.issuer_keys or set(self.issuer_keys) != set(self.issuer_origins)):
            raise ValueError("Enable LSP only with matching dedicated issuer keys and origins")
        if self.enabled and self.env == "production" and self.container_runtime != "runsc":
            raise ValueError("Production language servers require the qualified runsc runtime")
        if not self.state_dir.is_absolute() and self.env == "production":
            raise ValueError("Use a persistent absolute LSP state directory in production")
        return self
