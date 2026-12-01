"""Runtime settings from environment variables (see .env.sample)."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path


def _load_dotenv(path: Path = Path(".env")) -> None:
    """Load KEY=VALUE lines from .env for local runs; real environment variables win."""
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        os.environ.setdefault(key.strip(), value)


_load_dotenv()


def _bool(name: str, default: bool) -> bool:
    v = os.getenv(name)
    return default if v is None else v.strip().lower() in {"1", "true", "yes", "on"}


@dataclass
class Settings:
    # Foundry / model
    foundry_project_endpoint: str = field(default_factory=lambda: os.getenv("FOUNDRY_PROJECT_ENDPOINT", ""))
    openai_endpoint: str = field(default_factory=lambda: os.getenv("AZURE_OPENAI_ENDPOINT", ""))
    model_deployment: str = field(default_factory=lambda: os.getenv("MODEL_DEPLOYMENT", "gpt-4.1-nano"))

    # Content Safety (classifier annotators) and Agent Controls (hosted engine)
    content_safety_endpoint: str = field(default_factory=lambda: os.getenv("CONTENT_SAFETY_ENDPOINT", ""))
    agent_controls_endpoint: str = field(default_factory=lambda: os.getenv("AGENT_CONTROLS_ENDPOINT", ""))
    agent_controls_resource_id: str = field(default_factory=lambda: os.getenv("AGENT_CONTROLS_RESOURCE_ID", ""))
    agent_controls_api_version: str = "2026-09-01-preview"
    arm_api_version: str = "2026-11-15-preview"

    # Storage
    storage_account_url: str = field(default_factory=lambda: os.getenv("STORAGE_ACCOUNT_URL", ""))
    storage_container: str = field(default_factory=lambda: os.getenv("STORAGE_CONTAINER", "agenthooks"))
    data_dir: Path = field(default_factory=lambda: Path(os.getenv("DATA_DIR", ".data")))

    # Security / APIM
    admin_key: str = field(default_factory=lambda: os.getenv("APP_ADMIN_KEY", ""))
    apim_shared_secret: str = field(default_factory=lambda: os.getenv("APIM_SHARED_SECRET", ""))
    apim_gateway_url: str = field(default_factory=lambda: os.getenv("APIM_GATEWAY_URL", ""))
    apim_tenant_keys_raw: str = field(default_factory=lambda: os.getenv("APIM_TENANT_KEYS", ""))

    # Monitoring
    appinsights_connection_string: str = field(
        default_factory=lambda: os.getenv("APPLICATIONINSIGHTS_CONNECTION_STRING", "")
    )
    capture_content: bool = field(default_factory=lambda: _bool("AGENT_HOOKS_CAPTURE_CONTENT", False))

    @property
    def apim_tenant_keys(self) -> dict[str, str]:
        if not self.apim_tenant_keys_raw:
            return {}
        try:
            return json.loads(self.apim_tenant_keys_raw)
        except json.JSONDecodeError:
            return {}


settings = Settings()
