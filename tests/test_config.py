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


def test_the_readme_documents_every_setting():
    """The README's configuration reference must list each setting; a new one without docs fails here."""
    import re

    from rca.config import PROJECT_ROOT, Settings

    readme = (PROJECT_ROOT / "README.md").read_text()
    reference = readme.split("## Configuration reference", 1)[1].split("\n## ", 1)[0]
    documented = set(re.findall(r"`([A-Z][A-Z0-9_]+)`", reference))
    missing = {name.upper() for name in Settings.model_fields} - documented
    assert not missing, f"add to the README's configuration reference: {sorted(missing)}"
