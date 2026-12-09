"""Settings: fail fast on a missing key, never print the secret."""
import pytest

from rca.api.factory import create_app
from rca.config import ConfigError, Settings, get_settings


@pytest.fixture
def no_env_config(monkeypatch):
    """Simulate a machine with no .env and no settings in the environment."""
    monkeypatch.setitem(Settings.model_config, "env_file", None)
    for name in ("OPENROUTER_API_KEY", "LLM_MODEL", "ENV", "LOG_FILE"):
        monkeypatch.delenv(name, raising=False)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def test_missing_key_stops_app_startup(no_env_config):
    with pytest.raises(ConfigError, match="OPENROUTER_API_KEY: Field required"):
        create_app()


def test_secret_is_masked(no_env_config, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-not-a-real-key")
    settings = get_settings()

    assert "sk-or-not-a-real-key" not in repr(settings)
    assert settings.openrouter_api_key.get_secret_value() == "sk-or-not-a-real-key"
