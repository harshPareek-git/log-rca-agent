"""RCA-4: send 20 log lines around the incident to Claude (via OpenRouter) and print a summary.

Needs OPENROUTER_API_KEY in the environment or in <repo>/.env.
Run: uv run python scripts/first_llm_call.py
"""

import os
import sys
from pathlib import Path

from dotenv import load_dotenv
from openai import OpenAI

ROOT = Path(__file__).resolve().parent.parent
LOG_FILE = ROOT / "logs" / "app.log"
# Override in .env with LLM_MODEL=... e.g. anthropic/claude-opus-5.5 (paid) or openrouter/free.
# openrouter/free picks a free model per request; many are reasoning models that "think" first.
DEFAULT_MODEL = "openrouter/free"

SYSTEM_PROMPT = (
    "You are an SRE reviewing application logs. Summarize what happened in 3-5 short bullet points (under 150 words total): "
    "what failed, when it started, which services were affected, and the most likely cause. "
    "Use only what is in the logs; say so if something is unclear."
)


def pick_lines(lines, n=20, before=5):
    """n lines starting a few lines before the first ERROR (or the start of the file if none)."""
    first_error = next((i for i, line in enumerate(lines) if " ERROR " in line), before)
    start = max(0, first_error - before)
    return lines[start:start + n]


def main():
    load_dotenv(ROOT / ".env")
    api_key = os.environ.get("OPENROUTER_API_KEY")
    if not api_key:
        sys.exit("OPENROUTER_API_KEY is not set. Add it to .env or export it.")

    model = os.environ.get("LLM_MODEL", DEFAULT_MODEL)
    excerpt = "\n".join(pick_lines(LOG_FILE.read_text().splitlines()))
    client = OpenAI(base_url="https://openrouter.ai/api/v1", api_key=api_key)
    response = client.chat.completions.create(
        model=model,
        max_tokens=4096,  # reasoning models spend part of this on thinking before they answer
        messages=[
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": f"<logs>\n{excerpt}\n</logs>"},
        ],
    )

    choice = response.choices[0]
    usage = response.usage
    print(f"[{response.model}: {usage.prompt_tokens} tokens in, {usage.completion_tokens} out]\n", file=sys.stderr)
    if not choice.message.content:
        sys.exit(f"No answer text (finish_reason={choice.finish_reason!r}). "
                 "If it is 'length', the model used the whole budget thinking: raise max_tokens or use another model.")
    print(choice.message.content)


if __name__ == "__main__":
    main()
