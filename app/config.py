"""Runtime settings from environment variables (see .env.sample)."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse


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


def _app_hostname() -> str:
    name, suffix = os.getenv("CONTAINER_APP_NAME", ""), os.getenv("CONTAINER_APP_ENV_DNS_SUFFIX", "")
    if name and suffix:
        return f"{name}.{suffix}".lower()
    return (urlparse(os.getenv("DEPLOYED_APP_URL", "")).hostname or "").lower()


@dataclass
class Settings:
    # Foundry / model
    foundry_project_endpoint: str = field(default_factory=lambda: os.getenv("FOUNDRY_PROJECT_ENDPOINT", ""))
    # ARM ID of the Foundry project: the app upserts one MCP tool connection per agent there.
    foundry_project_resource_id: str = field(default_factory=lambda: os.getenv("FOUNDRY_PROJECT_RESOURCE_ID", ""))
    model_deployment: str = field(default_factory=lambda: os.getenv("MODEL_DEPLOYMENT", "gpt-4.1-nano"))

    # Agent Controls (hosted policy evaluation on the Content Safety account)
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
    apim_resource_id: str = field(default_factory=lambda: os.getenv("APIM_RESOURCE_ID", ""))
    apim_api_version: str = "2023-09-01-preview"
    # Write the agent -> policy routing into APIM named values (the deployed app does this; local runs
    # are read-only towards the gateway unless enabled explicitly).
    apim_sync: bool = field(default_factory=lambda: _bool("APIM_SYNC", False))
    # Deployed app: publish/sync anything missing at startup and keep APIM named values reconciled.
    bootstrap_on_startup: bool = field(default_factory=lambda: _bool("BOOTSTRAP_ON_STARTUP", False))
    reconcile_seconds: int = field(default_factory=lambda: int(os.getenv("RECONCILE_SECONDS", "120")))
    # Local runs: read gateway decisions from the deployed app (APIM posts them there).
    deployed_app_url: str = field(default_factory=lambda: os.getenv("DEPLOYED_APP_URL", ""))

    # Monitoring
    appinsights_connection_string: str = field(
        default_factory=lambda: os.getenv("APPLICATIONINSIGHTS_CONNECTION_STRING", "")
    )
    # Application Insights application id, used to read durable Monitoring history (query API).
    appinsights_app_id: str = field(default_factory=lambda: os.getenv("APPLICATIONINSIGHTS_APP_ID", ""))
    # This app's own ingress host (Container Apps injects the name and DNS suffix), so Monitoring can name
    # APIM calls to it exactly instead of guessing from a shared domain suffix.
    app_hostname: str = field(default_factory=lambda: _app_hostname())

    @property
    def apim_tenant_keys(self) -> dict[str, str]:
        if not self.apim_tenant_keys_raw:
            return {}
        try:
            return json.loads(self.apim_tenant_keys_raw)
        except json.JSONDecodeError:
            return {}


settings = Settings()
