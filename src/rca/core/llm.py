"""One place that talks to the LLM (OpenRouter, OpenAI-compatible API)."""

from dataclasses import dataclass
from functools import lru_cache

from openai import OpenAI, OpenAIError

from rca.config import Settings, get_settings

OPENROUTER_URL = "https://openrouter.ai/api/v1"


class LLMError(Exception):
    """The LLM could not give us an answer (network, provider, or empty reply)."""


@dataclass
class LLMReply:
    text: str
    model: str  # the model that actually answered, not the alias we asked for
    tokens_in: int
    tokens_out: int


@lru_cache
def _client(api_key: str) -> OpenAI:
    return OpenAI(base_url=OPENROUTER_URL, api_key=api_key, timeout=90)


def complete(system: str, user: str, settings: Settings | None = None, max_tokens: int = 4096) -> LLMReply:
    """Send one system + user message, return the reply. Raises LLMError on any failure.

    settings defaults to get_settings() (env / .env); the API passes the app's own settings.
    """
    settings = settings or get_settings()
    client = _client(settings.openrouter_api_key.get_secret_value())
    try:
        response = client.chat.completions.create(
            model=settings.llm_model,
            max_tokens=max_tokens,  # reasoning models spend part of this thinking before they answer
            messages=[
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
        )
    except OpenAIError as e:
        raise LLMError(f"LLM request failed: {e}") from e

    if not response.choices:
        raise LLMError(f"LLM returned no choices (model={response.model!r})")
    choice = response.choices[0]
    if not choice.message.content:
        raise LLMError(
            f"{response.model} returned no text (finish_reason={choice.finish_reason!r}); "
            "'length' means it used the whole budget thinking"
        )
    usage = response.usage
    return LLMReply(
        text=choice.message.content,
        model=response.model,
        tokens_in=usage.prompt_tokens if usage else 0,
        tokens_out=usage.completion_tokens if usage else 0,
    )
