"""App settings, read from environment variables and <project root>/.env (env vars win).

Field names match env vars case-insensitively: openrouter_api_key <- OPENROUTER_API_KEY.
"""

import re
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr, ValidationError, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from rca.auth import ApiUser

# src/rca/config.py -> parents[0]=src/rca, [1]=src, [2]=project root
PROJECT_ROOT = Path(__file__).resolve().parents[2]
ENV_FILE = PROJECT_ROOT / ".env"
LOG_FILE = PROJECT_ROOT / "logs" / "app.log"
REPO_CACHE_DIR = PROJECT_ROOT / ".cache" / "repos"
GRAPH_CACHE_DIR = PROJECT_ROOT / ".cache" / "graphs"
OVERLAY_FILE = PROJECT_ROOT / "overlay.yaml"


class DatabaseSettings(BaseSettings):
    """Just the database settings, so Alembic migrations run without the app's other settings."""

    model_config = SettingsConfigDict(env_file=ENV_FILE, extra="ignore")

    # SecretStr because the URL holds the password. Default: deploy/docker-compose.yml's Postgres.
    database_url: SecretStr = SecretStr("postgresql+asyncpg://rca:rca@127.0.0.1:5432/rca")


class Settings(DatabaseSettings):
    env: Literal["dev", "test", "prod"] = "dev"
    openrouter_api_key: SecretStr  # required; SecretStr prints as '**********', never the value
    # openrouter/free picks a free model per request; e.g. anthropic/claude-opus-5.5 is paid.
    llm_model: str = "openrouter/free"
    log_file: Path = LOG_FILE
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    # Job queue (arq). Default: deploy/docker-compose.yml's Redis. SecretStr: may hold a password.
    redis_url: SecretStr = SecretStr("redis://127.0.0.1:6379/0")
    # Where the worker clones registered repos, one folder per repo name.
    repo_cache_dir: Path = REPO_CACHE_DIR
    # The parser's working data (code-review-graph's graph.db), one folder per repo name.
    graph_cache_dir: Path = GRAPH_CACHE_DIR
    parser_bin: str = "code-review-graph"
    # Curated cross-service links that win over detection (see rca.code.links.overlay).
    overlay_file: Path | None = OVERLAY_FILE
    # Semantic code search. fastembed: a local model (downloaded once); hash: no model, lexical
    # only (tests); off: no embeddings.
    embeddings: Literal["fastembed", "hash", "off"] = "fastembed"
    embedding_model: str = "BAAI/bge-small-en-v1.5"
    # MCP server (python -m rca.mcp). It refuses to start without a token.
    mcp_token: SecretStr | None = None
    mcp_host: str = "127.0.0.1"
    mcp_port: int = 8090
    mcp_url: str | None = None  # the agent's code tools use this MCP server; unset: an in-process one
    # Loki (logs). Defaults: deploy/docker-compose.yml's observability profile.
    loki_url: str = "http://127.0.0.1:3100"
    loki_timeout_s: float = Field(default=10.0, gt=0, le=120)
    loki_max_window_minutes: int = Field(default=360, ge=1, le=10_080)  # longest range one query may cover
    loki_max_lines: int = Field(default=5000, ge=1, le=50_000)  # most lines one query may return
    # Prometheus (metrics). Default: deploy/docker-compose.yml's observability profile.
    prometheus_url: str = "http://127.0.0.1:9090"
    prometheus_timeout_s: float = Field(default=10.0, gt=0, le=120)
    prometheus_max_window_minutes: int = Field(default=1440, ge=1, le=43_200)  # longest range one query may cover
    # Kubernetes (read-only ServiceAccount; deploy/k8s/up.sh writes these files for the kind cluster).
    # Inside a cluster, leave them unset: the pod's own ServiceAccount is used.
    k8s_api_url: str | None = None
    k8s_token_file: Path | None = None
    k8s_ca_file: Path | None = None
    k8s_namespace: str = "default"
    k8s_timeout_s: float = Field(default=10.0, gt=0, le=120)
    # GitHub (read-only token: contents and pull requests, read).
    github_token: SecretStr | None = None
    github_api_url: str = "https://api.github.com"
    github_timeout_s: float = Field(default=15.0, gt=0, le=120)
    # The investigation agent (rca.agent): Claude through the Anthropic SDK. Credentials: ANTHROPIC_API_KEY,
    # or the SDK's own lookup (ANTHROPIC_AUTH_TOKEN, an `ant auth login` profile) when unset.
    anthropic_api_key: SecretStr | None = None
    anthropic_base_url: str | None = None
    agent_model: str = "claude-opus-5-5"
    agent_effort: Literal["low", "medium", "high", "xhigh", "max"] = "high"
    agent_max_tokens: int = Field(default=16_000, ge=1024, le=128_000)  # per response
    agent_fallbacks: bool = True  # server-side refusal fallbacks (beta), see rca.agent.runner
    # Budgets per investigation (rca.agent.budget): reaching one ends the run `incomplete`, with a partial report.
    agent_max_seconds: float = Field(default=900, gt=0, le=7200)
    agent_max_tool_calls: int = Field(default=60, ge=1, le=500)
    agent_max_total_tokens: int = Field(default=3_000_000, ge=10_000)  # input (cached too) + output
    agent_max_cost_usd: float = Field(default=5.0, gt=0, le=500)
    # POST /webhooks/alertmanager: Bearer token Alertmanager sends (http_config.authorization);
    # unset: the endpoint is open (fine on localhost only). Firing alerts for one service that start
    # within alert_merge_minutes of an open incident's start join that incident.
    alertmanager_token: SecretStr | None = None
    alert_merge_minutes: int = Field(default=30, ge=0, le=1440)
    # POST /webhooks/github: the webhook's secret (HMAC-SHA256 of the body). Unset: the endpoint refuses all.
    github_webhook_secret: SecretStr | None = None
    # Publishing reviewed reports (rca.publish). GitHub: issues go to publish_github_repo ("owner/name")
    # with a token that may write issues (Issues: read and write), separate from the read-only github_token.
    # Slack: an incoming-webhook URL. Unset: that target is skipped. public_base_url: links back to the UI.
    publish_github_repo: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}$")
    publish_github_token: SecretStr | None = None
    slack_webhook_url: SecretStr | None = None
    public_base_url: str = "http://localhost:8000"
    # Telemetry (rca.telemetry). Traces go to this OTLP/HTTP endpoint (Jaeger in deploy/docker-compose.yml:
    # http://127.0.0.1:4318); unset: no tracing. The worker serves Prometheus metrics on worker_metrics_port.
    otel_exporter_otlp_endpoint: str | None = None
    worker_metrics_port: int | None = Field(default=9101, ge=1, le=65535)
    # API callers (rca.auth): a JSON list of {"name", "role", "token_sha256"}; make entries with
    # `uv run python -m rca.auth new-token NAME ROLE`. Empty: nobody can review.
    api_users: list[ApiUser] = Field(default_factory=list)
    # Sign-in (rca.api.oidc). auth_required: every page and API call needs a user (viewer to read,
    # reviewer to change, admin for repos and runtime records); off: only reviewing needs one.
    # OIDC: the IdP's issuer URL and this app's client; roles come from the groups claim.
    auth_required: bool = False
    oidc_issuer: str | None = None
    oidc_client_id: str | None = None
    oidc_client_secret: SecretStr | None = None
    oidc_scopes: str = "openid email profile groups"
    oidc_groups_claim: str = "groups"
    oidc_admin_groups: list[str] = Field(default_factory=list)
    oidc_reviewer_groups: list[str] = Field(default_factory=list)
    session_secret: SecretStr | None = None  # signs the session cookie; required with OIDC
    session_max_age_s: int = Field(default=8 * 3600, ge=300, le=7 * 86400)
    # Extra redaction rules (regexes) on top of rca.agent.redaction's built-in ones, as a JSON list:
    # REDACT_PATTERNS='["cust-[0-9]{6}"]'. Every match becomes [REDACTED:custom].
    redact_patterns: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _auth_is_usable(self) -> "Settings":
        if self.oidc_issuer and not (self.oidc_client_id and self.session_secret):
            raise ValueError("OIDC_ISSUER needs OIDC_CLIENT_ID and SESSION_SECRET")
        if self.auth_required and not (self.oidc_issuer or self.api_users):
            raise ValueError("AUTH_REQUIRED needs a way to sign in: OIDC_ISSUER or API_USERS")
        return self

    @field_validator("redact_patterns")
    @classmethod
    def _valid_regexes(cls, patterns: list[str]) -> list[str]:
        for p in patterns:
            try:
                re.compile(p)
            except re.error as e:
                raise ValueError(f"redact pattern {p!r} is not a valid regex: {e}") from None
        return patterns
    # Neo4j: the code knowledge graph. Defaults: deploy/docker-compose.yml's service.
    neo4j_url: str = "bolt://127.0.0.1:7687"
    neo4j_user: str = "neo4j"
    neo4j_password: SecretStr = SecretStr("rca-dev-password")


class ConfigError(Exception):
    """A required setting is missing or a value is invalid."""


@lru_cache
def get_settings() -> Settings:
    """The settings from env / .env, read once and reused. Raises ConfigError with what to fix."""
    try:
        return Settings()
    except ValidationError as e:
        problems = "\n".join(
            f"  {'.'.join(map(str, err['loc'])).upper()}: {err['msg']}" for err in e.errors()
        )
        raise ConfigError(
            f"Invalid settings:\n{problems}\nSet them as environment variables or in {ENV_FILE}"
        ) from None
