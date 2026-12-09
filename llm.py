"""One place that talks to the LLM (OpenRouter, OpenAI-compatible API)."""

import os
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from dotenv import load_dotenv
from openai import OpenAI, OpenAIError

ROOT = Path(__file__).resolve().parent
OPENROUTER_URL = "https://openrouter.ai/api/v1"
# Override in .env with LLM_MODEL=..., e.g. anthropic/claude-opus-5.5 (paid).
# openrouter/free picks a free model per request; many are reasoning models that think first.
DEFAULT_MODEL = "openrouter/free"


class LLMError(Exception):
    """The LLM could not give us an answer (config, network, provider, or empty reply)."""


@dataclass
class LLMReply:
    text: str
    model: str  # the model that actually answered, not the alias we asked for
    tokens_in: int
    tokens_out: int


@lru_cache
def _client():
    load_dotenv(ROOT / ".env")
    api_key = os.environ.get("OPENROUTER_API_KEY")
    if not api_key:
        raise LLMError("OPENROUTER_API_KEY is not set. Add it to .env or export it.")
    return OpenAI(base_url=OPENROUTER_URL, api_key=api_key, timeout=90)


def complete(system, user, max_tokens=4096):
    """Send one system + user message, return the reply text. Raises LLMError on any failure."""
    client = _client()
    model = os.environ.get("LLM_MODEL", DEFAULT_MODEL)
    try:
        response = client.chat.completions.create(
            model=model,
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
