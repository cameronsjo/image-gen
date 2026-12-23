"""Application configuration via environment variables."""

from pathlib import Path

from pydantic import Field, IPvAnyNetwork, computed_field
from pydantic_settings import BaseSettings

from image_gen.models import ProviderName


class Settings(BaseSettings):
    """Settings use IMAGEGEN_ except the explicit MCP allowlist aliases."""

    model_config = {"env_prefix": "IMAGEGEN_", "populate_by_name": True}

    # Provider API keys (all optional — at least one must be set for the service to start)
    google_api_key: str | None = Field(default=None, description="Google API key for Gemini")
    openai_api_key: str | None = Field(default=None, description="OpenAI API key")
    openrouter_api_key: str | None = Field(default=None, description="OpenRouter API key")

    port: int = Field(default=8000, description="HTTP server port")
    data_dir: Path = Field(
        default=Path("/app/data"), description="Base directory for image storage"
    )
    db_path: Path | None = Field(
        default=None, description="SQLite database path (defaults to {data_dir}/image-gen.db)"
    )
    gemini_model: str = Field(
        default="gemini-3-pro-image-preview", description="Gemini model identifier"
    )
    openai_model: str = Field(default="gpt-image-2", description="OpenAI image model identifier")
    openrouter_model: str = Field(
        default="openai/gpt-image-2", description="OpenRouter model identifier"
    )

    # Local ComfyUI provider (localhost only — unset in the homelab container so the
    # provider never registers there; see ADR 0004).
    comfyui_url: str | None = Field(
        default=None, description="Base URL of a local ComfyUI server, e.g. http://127.0.0.1:8188"
    )
    comfyui_model: str = Field(
        default="flux1-schnell", description="ComfyUI diffusion model (informational/list_models)"
    )
    comfyui_steps: int = Field(default=4, description="Sampler steps (FLUX.1-schnell is ~4)")
    comfyui_max_image_bytes: int = Field(
        default=64 * 1024 * 1024, gt=0, description="Maximum ComfyUI image response bytes"
    )
    comfyui_workflow: Path | None = Field(
        default=None, description="Override the bundled API-format workflow JSON template"
    )

    # Provider selection
    default_provider: ProviderName = Field(
        default=ProviderName.GEMINI, description="Default image generation provider"
    )
    request_timeout_seconds: float = Field(
        default=120.0, description="Timeout for provider API calls in seconds"
    )

    # Auth
    auth_enabled: bool = Field(default=True, description="Enable authentication")
    trusted_proxies: list[IPvAnyNetwork] = Field(
        default_factory=list,
        description=(
            "Proxy addresses allowed to assert Remote-User on REST requests "
            "(JSON array of IPs/CIDRs; empty trusts no one)"
        ),
    )
    oidc_issuer: str = Field(default="https://auth.sjo.lol", description="OIDC issuer URL")
    oidc_client_id: str = Field(default="image-gen", description="OIDC client identifier")

    # FastMCP keeps localhost/loopback defaults; these extend them for proxies/LAN.
    mcp_allowed_hosts: list[str] = Field(
        default_factory=list,
        validation_alias="MCP_ALLOWED_HOSTS",
        description="Additional MCP Host allowlist (JSON array of hostnames)",
    )
    mcp_allowed_origins: list[str] = Field(
        default_factory=list,
        validation_alias="MCP_ALLOWED_ORIGINS",
        description="Additional MCP Origin allowlist (JSON array of origins)",
    )

    # Quota
    quota_max_tokens: int = Field(default=10, description="Maximum burst tokens for rate limiting")
    quota_refill_rate: float = Field(
        default=0.033, description="Token refill rate per second (~2/min)"
    )

    # Logging
    log_level: str = Field(default="INFO", description="Log level")

    @computed_field  # type: ignore[prop-decorator]
    @property
    def resolved_db_path(self) -> Path:
        """Resolve the database path, falling back to data_dir/image-gen.db."""
        return self.db_path if self.db_path is not None else self.data_dir / "image-gen.db"

    @computed_field  # type: ignore[prop-decorator]
    @property
    def images_dir(self) -> Path:
        """Directory where generated images are stored."""
        return self.data_dir / "images"
