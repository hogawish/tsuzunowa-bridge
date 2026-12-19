# Modified for Tsuzunowa Bridge: validate the local HTTP origin.
from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from urllib.parse import urlsplit

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


ROOT_DIR = Path(__file__).resolve().parents[2]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=str(ROOT_DIR / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Optional legacy single-account fallback (unused when store is bootstrapped)
    colanode_server_url: str = ""
    colanode_email: str = ""
    colanode_password: str = ""
    colanode_workspace_id: str | None = None

    colanode_data_dir: str = str(ROOT_DIR / "data")
    colanode_assets_dir: str = str(ROOT_DIR / "vendor" / "colanode" / "assets")

    sidecar_url: str = "http://127.0.0.1:3921"
    sidecar_host: str = "127.0.0.1"
    sidecar_port: int = 3921
    sidecar_auto_start: bool = True
    sidecar_dir: str = str(ROOT_DIR / "sidecar")

    # Dedicated scoped transport to one trusted Tsuzunowa server.
    agent_server_url: str = ""
    agent_only: bool = False

    @field_validator("agent_server_url")
    @classmethod
    def validate_agent_server_url(cls, value: str) -> str:
        if not value:
            return ""
        parsed = urlsplit(value)
        if (
            not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
            or (parsed.scheme != "https" and not (
                parsed.scheme == "http" and parsed.hostname in {"localhost", "127.0.0.1", "::1"}
            ))
        ):
            raise ValueError("AGENT_SERVER_URL must be an HTTPS server URL or a loopback HTTP URL")
        return value.rstrip("/")

    bridge_secret: str = ""
    bridge_host: str = "127.0.0.1"
    bridge_port: int = 8786
    bridge_mode: str = "http"
    public_base_url: str = "http://127.0.0.1:8786"

    @field_validator("public_base_url")
    @classmethod
    def validate_public_base_url(cls, value: str) -> str:
        parsed = urlsplit(value)
        if (
            parsed.scheme != "http"
            or parsed.hostname not in {"localhost", "127.0.0.1"}
            or parsed.username is not None
            or parsed.password is not None
            or parsed.path not in {"", "/"}
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError("PUBLIC_BASE_URL must be a local HTTP origin")
        suffix = f":{parsed.port}" if parsed.port is not None else ""
        return f"http://{parsed.hostname}{suffix}"

    @property
    def local_hosts(self) -> list[str]:
        port = urlsplit(self.public_base_url).port
        suffix = f":{port}" if port is not None else ""
        return [f"localhost{suffix}", f"127.0.0.1{suffix}"]

    @property
    def local_origins(self) -> list[str]:
        return [f"http://{host}" for host in self.local_hosts]


@lru_cache
def get_settings() -> Settings:
    return Settings()
